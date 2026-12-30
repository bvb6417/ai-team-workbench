//! CLI transports for Codex (app-server), Antigravity (ACP + legacy stream-json fallback),
//! Claude Code (stream-json + AskUserQuestion + permissions), DeepSeek Harness (dsh + local
//! Cordis HTTP bridge), and Custom CLI. Model processes never touch SQLite or the window.
use crate::{host::Event, storage::*, timeline};
use anyhow::{Context, Result, bail, ensure};
use base64::{Engine as _, engine::general_purpose::STANDARD};
use crossbeam_channel::{Receiver, Sender, tick};
use serde_json::{Value as V, json};
use std::{
    collections::HashMap,
    env, fs,
    io::{BufRead, BufReader, Read, Write},
    net::TcpListener,
    path::{Path, PathBuf},
    process::{Command, Stdio},
    sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
    },
    thread,
    time::{Duration, Instant},
};

const DSH_BRIDGE_MJS: &str = r#"import http from "node:http";
export const name = "aiteam-question-bridge";
export const inject = ["userQuestions"];
function postJsonNoProxy(urlStr, token, bodyObj, signal) {
  return new Promise((resolve, reject) => {
    const parsed = new URL(urlStr);
    const payload = Buffer.from(JSON.stringify(bodyObj), "utf8");
    const headers = { "Content-Type": "application/json; charset=utf-8", "Content-Length": String(payload.length) };
    if (token) headers["X-Bridge-Token"] = token;
    const req = http.request({ hostname: parsed.hostname || "127.0.0.1", port: Number(parsed.port || 80), path: parsed.pathname + (parsed.search || ""), method: "POST", headers }, (res) => {
      const chunks = [];
      res.on("data", (c) => chunks.push(c));
      res.on("end", () => {
        cleanup();
        const raw = Buffer.concat(chunks).toString("utf8");
        if (!res.statusCode || res.statusCode < 200 || res.statusCode >= 300) {
          const e = new Error("Bridge HTTP " + (res.statusCode || 0)); e.code = "PROVIDER_ERROR"; reject(e); return;
        }
        try { resolve(raw ? JSON.parse(raw) : {}); } catch (e) { e.code = "PROVIDER_ERROR"; reject(e); }
      });
    });
    req.setTimeout(0);
    const onAbort = () => { cleanup(); try { req.destroy(); } catch {} const e = new Error("Question aborted"); e.code = "ASK_ABORTED"; reject(e); };
    const cleanup = () => { if (signal) { try { signal.removeEventListener("abort", onAbort); } catch {} } };
    if (signal) { if (signal.aborted) { onAbort(); return; } signal.addEventListener("abort", onAbort, { once: true }); }
    req.on("error", (err) => { cleanup(); err.code = signal && signal.aborted ? "ASK_ABORTED" : "PROVIDER_ERROR"; reject(err); });
    req.write(payload); req.end();
  });
}
export function apply(ctx, config = {}) {
  const hookUrl = String(config?.hookUrl || process.env.AITEAM_DSH_HOOK_URL || "").trim();
  const hookToken = String(config?.hookToken || process.env.AITEAM_DSH_HOOK_TOKEN || "").trim();
  if (!hookUrl) return;
  ctx.on("user-questions/request", async (request, next) => {
    const questions = Array.isArray(request?.questions) ? request.questions : [];
    if (!questions.length) return next();
    const clean = questions.map((q, idx) => ({
      id: String(q?.id || ("q_" + idx)),
      question: String(q?.question || q?.header || ""),
      ...(q?.header !== undefined ? { header: q.header } : {}),
      ...(q?.detail !== undefined ? { detail: q.detail } : {}),
      ...(Array.isArray(q?.options) ? { options: q.options } : {}),
      ...(q?.multiSelect !== undefined ? { multiSelect: Boolean(q.multiSelect) } : {}),
      ...(q?.intent !== undefined ? { intent: q.intent } : {}),
    }));
    const data = await postJsonNoProxy(hookUrl, hookToken, { questions: clean }, request?.signal);
    if (data && data.cancelled) {
      if (clean.some((q) => q?.intent?.kind === "approval")) {
        const err = new Error("用户取消了本次确认"); err.code = "ASK_CANCELLED"; throw err;
      }
      return { answers: clean.map((q) => ({ id: q.id, selected: [] })) };
    }
    return { answers: Array.isArray(data?.answers) ? data.answers : clean.map((q) => ({ id: q.id, selected: [] })) };
  });
}
"#;

pub struct Turn {
    pub home: PathBuf,
    pub employee: V,
    pub project: V,
    pub cfg: V,
    pub prompt: String,
    pub fallback_prompt: String,
    pub files: Vec<String>,
    pub session: String,
    pub mid: String,
}

pub enum Control {
    Stop,
    Steer(String, Vec<String>),
    Answer(V),
}

pub fn cmd(path: impl AsRef<std::ffi::OsStr>) -> Command {
    let mut c = Command::new(path);
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        c.creation_flags(0x08000000);
    }
    c
}

pub fn home() -> PathBuf {
    env::var_os("USERPROFILE")
        .or_else(|| env::var_os("HOME"))
        .map(PathBuf::from)
        .unwrap_or_default()
}

fn which_on_path(name: &str) -> Option<PathBuf> {
    let exts: Vec<&str> = if cfg!(windows) {
        vec!["", ".exe", ".cmd", ".bat", ".ps1"]
    } else {
        vec![""]
    };
    for dir in env::split_paths(&env::var_os("PATH").unwrap_or_default()) {
        for ext in &exts {
            let p = dir.join(format!("{name}{ext}"));
            if p.is_file() {
                return Some(p);
            }
        }
    }
    None
}

pub fn resolve_effective_proxy(cfg: &V, _engine: &str) -> String {
    st(cfg, "proxy_url").trim().to_owned()
}

pub fn find(engine: &str, cfg: &V) -> Result<PathBuf> {
    let explicit = st(&cfg["engines"][engine], "executable").trim();
    if !explicit.is_empty() {
        let p = PathBuf::from(explicit);
        if p.is_absolute() && p.is_file() {
            return Ok(p);
        }
        if !explicit.contains(['\\', '/'])
            && let Some(found) = which_on_path(explicit)
        {
            return Ok(found);
        }
        bail!("配置的 CLI 路径无效：{explicit}");
    }
    let bare = match engine {
        "antigravity" => "agy",
        "deepseek" => "dsh",
        "claude" => "claude",
        "codex" => "codex",
        _ => bail!("请为自定义员工指定 CLI"),
    };
    let h = home();
    let mut dirs = vec![
        h.join("AppData/Local/agy/bin"),
        h.join("AppData/Roaming/Antigravity/bin"),
        h.join(".gemini/antigravity/bin"),
        h.join("AppData/Local/Programs/antigravity/bin"),
        h.join("AppData/Local/Programs/OpenAI/Codex/bin"),
        h.join(".local/bin"),
        h.join(".agy/bin"),
        h.join(".cargo/bin"),
        h.join(".bun/bin"),
        h.join("AppData/Local/pnpm"),
        h.join("AppData/Roaming/npm"),
        PathBuf::from("/usr/local/bin"),
        PathBuf::from("/opt/homebrew/bin"),
    ];
    if engine == "claude"
        && let Ok(list) = fs::read_dir(h.join("AppData/Local/Microsoft/WinGet/Packages"))
    {
        dirs.splice(
            0..0,
            list.flatten()
                .filter(|p| {
                    p.file_name()
                        .to_string_lossy()
                        .starts_with("Anthropic.ClaudeCode_")
                })
                .map(|p| p.path()),
        );
    }
    if engine == "codex"
        && let Ok(list) = fs::read_dir(h.join("AppData/Local/Microsoft/WinGet/Packages"))
    {
        dirs.splice(
            0..0,
            list.flatten()
                .filter(|p| p.file_name().to_string_lossy().contains("Codex"))
                .map(|p| p.path()),
        );
    }
    dirs.extend(env::split_paths(&env::var_os("PATH").unwrap_or_default()).filter(|p| p.is_absolute()));
    for d in dirs {
        for suffix in if cfg!(windows) {
            vec![".exe", ".cmd", ".bat", ".ps1"]
        } else {
            vec![""]
        } {
            let p = d.join(format!("{bare}{suffix}"));
            if p.is_file() {
                return Ok(p);
            }
        }
    }
    #[cfg(windows)]
    if engine == "codex" {
        if let Some(p) = find_codex_app_exe() {
            return Ok(p);
        }
    }
    if engine == "deepseek" {
        if let Some(p) = find_deepseek_harness() {
            return Ok(p);
        }
    }
    bail!("未找到 {bare}，请在员工设置中指定可执行文件")
}

#[cfg(windows)]
fn find_codex_app_exe() -> Option<PathBuf> {
    use winreg::RegKey;
    use winreg::enums::HKEY_CURRENT_USER;
    // 1. Registry AppModel packages (fast, no PowerShell spawn!)
    if let Ok(key) = RegKey::predef(HKEY_CURRENT_USER)
        .open_subkey(r"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppModel\Repository\Packages")
    {
        let mut cands: Vec<PathBuf> = Vec::new();
        for sub_name in key.enum_keys().flatten() {
            if sub_name.starts_with("OpenAI.Codex_")
                && let Ok(sk) = key.open_subkey(&sub_name)
                && let Ok(root) = sk.get_value::<String, _>("PackageRootFolder")
            {
                let p = PathBuf::from(root).join("app/resources/codex.exe");
                if p.is_file() {
                    cands.push(p);
                }
            }
        }
        cands.sort();
        if let Some(last) = cands.pop() {
            return Some(last);
        }
    }
    // 2. ProgramFiles\WindowsApps
    if let Some(pf) = env::var_os("ProgramFiles")
        && let Ok(rd) = fs::read_dir(PathBuf::from(pf).join("WindowsApps"))
    {
        let mut cands: Vec<PathBuf> = rd
            .flatten()
            .filter(|e| e.file_name().to_string_lossy().starts_with("OpenAI.Codex_"))
            .map(|e| e.path().join("app/resources/codex.exe"))
            .filter(|p| p.is_file())
            .collect();
        cands.sort();
        if let Some(last) = cands.pop() {
            return Some(last);
        }
    }
    // 3. PowerShell fallback (take first non-empty line safely)
    if let Ok(output) = cmd("powershell.exe")
        .args([
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            r"(Get-AppxPackage OpenAI.Codex | Sort-Object Version -Descending | Select-Object -First 1).InstallLocation",
        ])
        .output()
    {
        if let Some(line) = String::from_utf8_lossy(&output.stdout)
            .lines()
            .map(str::trim)
            .find(|l| !l.is_empty())
        {
            let p = PathBuf::from(line).join("app/resources/codex.exe");
            if p.is_absolute() && p.is_file() {
                return Some(p);
            }
        }
    }
    None
}

fn find_deepseek_harness() -> Option<PathBuf> {
    let mut roots = vec![
        home().join("AppData/Local/Programs/DeepSeek Harness"),
        PathBuf::from("C:/Program Files/DeepSeek Harness"),
        PathBuf::from("D:/DeepSeek Harness"),
        PathBuf::from("E:/DeepSeek Harness"),
    ];
    #[cfg(windows)]
    {
        use winreg::RegKey;
        use winreg::enums::{HKEY_CURRENT_USER, HKEY_LOCAL_MACHINE};
        if let Ok(k) = RegKey::predef(HKEY_CURRENT_USER).open_subkey(r"Software\DeepSeekHarness\Command")
            && let Ok(dir) = k.get_value::<String, _>("Directory")
        {
            roots.insert(0, PathBuf::from(dir));
        }
        for hive in [HKEY_CURRENT_USER, HKEY_LOCAL_MACHINE] {
            if let Ok(uninst) = RegKey::predef(hive)
                .open_subkey(r"Software\Microsoft\Windows\CurrentVersion\Uninstall")
            {
                for name in uninst.enum_keys().flatten() {
                    if let Ok(sk) = uninst.open_subkey(&name)
                        && let Ok(dn) = sk.get_value::<String, _>("DisplayName")
                        && dn.to_lowercase().contains("deepseek harness")
                        && let Ok(loc) = sk.get_value::<String, _>("InstallLocation")
                    {
                        roots.insert(0, PathBuf::from(loc));
                    }
                }
            }
        }
    }
    for d in roots {
        for r in [
            "resources/runtime/cli/bin/dsh.cmd",
            "DeepSeek Harness.exe",
            "resources/app/bin/dsh.js",
            "dsh.exe",
        ] {
            let p = d.join(r);
            if p.is_file() {
                return Some(p);
            }
        }
    }
    None
}

fn wrap_executable(path: &Path) -> Command {
    let ext = path
        .extension()
        .and_then(|e| e.to_str())
        .unwrap_or("")
        .to_lowercase();
    #[cfg(windows)]
    {
        if matches!(ext.as_str(), "cmd" | "bat") {
            let mut c = cmd("cmd.exe");
            c.arg("/c").arg(path);
            return c;
        }
        if ext == "ps1" {
            let sibling_cmd = path.with_extension("cmd");
            if sibling_cmd.is_file() {
                let mut c = cmd("cmd.exe");
                c.arg("/c").arg(sibling_cmd);
                return c;
            }
            let mut c = cmd("powershell.exe");
            c.args(["-NoProfile", "-ExecutionPolicy", "Bypass", "-File"])
                .arg(path);
            return c;
        }
    }
    if ext == "js" || ext == "mjs" {
        let mut c = cmd("node");
        c.arg(path);
        return c;
    }
    cmd(path)
}

pub fn cli(engine: &str, cfg: &V) -> Result<Command> {
    let path = find(engine, cfg)?;
    let mut c = if engine == "deepseek"
        && let Some(dir) = path.ancestors().find(|x| {
            x.join("DeepSeek Harness.exe").is_file() && x.join("resources/app.asar").is_file()
        })
    {
        let mut ec = cmd(dir.join("DeepSeek Harness.exe"));
        ec.env("ELECTRON_RUN_AS_NODE", "1")
            .arg("--expose-internals")
            .arg(dir.join(
                "resources/app.asar/dsh/node_modules/@deepseek-ai/dsh-desktop-host/lib/cli.js",
            ));
        ec
    } else {
        wrap_executable(&path)
    };
    c.env("PYTHONIOENCODING", "utf-8").env("NO_COLOR", "1");

    let proxy = resolve_effective_proxy(cfg, engine);
    let is_socks = proxy.to_lowercase().starts_with("socks");
    if engine == "deepseek" {
        // DeepSeek Harness fails/warns on socks* proxy env vars
        for k in [
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "ALL_PROXY",
            "http_proxy",
            "https_proxy",
            "all_proxy",
        ] {
            if let Ok(v) = env::var(k)
                && v.to_lowercase().starts_with("socks")
            {
                c.env_remove(k);
            }
        }
    }
    if !proxy.is_empty() && !(engine == "deepseek" && is_socks) {
        let no_proxy = "localhost,127.0.0.1,::1";
        c.env("HTTP_PROXY", &proxy)
            .env("HTTPS_PROXY", &proxy)
            .env("ALL_PROXY", &proxy)
            .env("NO_PROXY", no_proxy)
            .env("http_proxy", &proxy)
            .env("https_proxy", &proxy)
            .env("all_proxy", &proxy)
            .env("no_proxy", no_proxy);
    }
    Ok(c)
}

fn split_args(raw: &str) -> Vec<String> {
    let mut out = Vec::new();
    let mut cur = String::new();
    let mut quote: Option<char> = None;
    for ch in raw.chars() {
        match (quote, ch) {
            (Some(q), c) if c == q => quote = None,
            (None, '"' | '\'') => quote = Some(ch),
            (None, c) if c.is_whitespace() => {
                if !cur.is_empty() {
                    out.push(std::mem::take(&mut cur));
                }
            }
            (_, c) => cur.push(c),
        }
    }
    if !cur.is_empty() {
        out.push(cur);
    }
    out
}

fn valid_images(files: &[String]) -> Vec<String> {
    files
        .iter()
        .filter(|f| {
            let p = Path::new(f);
            p.is_file()
                && p.extension()
                    .and_then(|e| e.to_str())
                    .is_some_and(|e| {
                        matches!(
                            e.to_lowercase().as_str(),
                            "png" | "jpg" | "jpeg" | "webp" | "gif" | "bmp"
                        )
                    })
        })
        .take(4)
        .cloned()
        .collect()
}

fn acp_prompt_blocks(text: &str, files: &[String]) -> Vec<V> {
    let mut blocks = vec![json!({"type": "text", "text": text})];
    for f in valid_images(files) {
        if let Ok(bytes) = fs::read(&f)
            && bytes.len() <= 12 * 1024 * 1024
        {
            let mime = crate::transfer::mime(&f);
            blocks.push(json!({
                "type": "image",
                "mimeType": mime,
                "data": STANDARD.encode(bytes),
            }));
        }
    }
    blocks
}

fn wire(w: &mut impl Write, v: V) -> Result<()> {
    writeln!(w, "{v}")?;
    w.flush()?;
    Ok(())
}

fn text_of(v: &V) -> String {
    if let Some(x) = v.as_str() {
        return x.to_owned();
    }
    if let Some(obj) = v.as_object() {
        for k in ["response", "text", "content", "output", "message"] {
            if let Some(s) = obj.get(k).and_then(V::as_str)
                && !s.is_empty()
            {
                return s.to_owned();
            }
        }
    }
    v.as_array()
        .into_iter()
        .flatten()
        .filter_map(|a| {
            a.as_str()
                .map(str::to_owned)
                .or_else(|| a["text"].as_str().map(str::to_owned))
        })
        .collect::<Vec<_>>()
        .join("\n")
}

struct TempFile(PathBuf);
impl Drop for TempFile {
    fn drop(&mut self) {
        let _ = fs::remove_file(&self.0);
    }
}

fn kill_tree(child: &mut std::process::Child) {
    if child.try_wait().ok().flatten().is_none() {
        #[cfg(windows)]
        {
            let _ = cmd("taskkill.exe")
                .args(["/PID", &child.id().to_string(), "/T", "/F"])
                .output();
        }
        let _ = child.kill();
    }
    let _ = child.wait();
}

pub fn run(t: Turn, rx: Receiver<Control>, tx: Sender<Event>) {
    let mid_box = Arc::new(std::sync::Mutex::new(t.mid.clone()));
    let outcome = drive(t, rx, &tx, mid_box.clone());
    let final_mid = mid_box.lock().unwrap().clone();
    let _ = tx.send(Event::Finish(
        final_mid,
        outcome.err().map(|e| format!("{e:#}")),
    ));
}

fn emit_ev(mid_box: &Arc<std::sync::Mutex<String>>, tx: &Sender<Event>, kind: &str, v: V) {
    let mid = mid_box.lock().unwrap().clone();
    let _ = tx.send(Event::Update(mid, kind.into(), v));
}

fn drive(
    t: Turn,
    rx: Receiver<Control>,
    tx: &Sender<Event>,
    mid_box: Arc<std::sync::Mutex<String>>,
) -> Result<()> {
    let started = Instant::now();
    let emp = &t.employee;
    let eng = st(emp, "engine");
    if flag(&t.cfg, "simulation_mode") {
        emit_ev(
            &mid_box,
            tx,
            "step",
            json!({"op":"tool_start","id":"sim","name":"模拟调度","title":"模拟调度","detail":st(emp,"name")}),
        );
        for part in ["已收到任务。", "当前为模拟模式，", "未调用外部 CLI。"] {
            if let Ok(Control::Stop) = rx.recv_timeout(Duration::from_millis(120)) {
                bail!("已停止");
            }
            emit_ev(&mid_box, tx, "delta", json!(part));
        }
        emit_ev(
            &mid_box,
            tx,
            "step",
            json!({"op":"tool_update","id":"sim","status":"done"}),
        );
        emit_ev(
            &mid_box,
            tx,
            "meta",
            json!(format!("{:.1}s · 模拟模式", started.elapsed().as_secs_f32())),
        );
        return Ok(());
    }

    match eng {
        "codex" => drive_codex(&t, &rx, tx, &mid_box, started),
        "claude" => drive_claude(&t, &rx, tx, &mid_box, started),
        "antigravity" => {
            // Try `agy acp` first; if ACP cannot initialize (e.g. older agy or test fixture), fall back to legacy CLI.
            match drive_antigravity_acp(&t, &rx, tx, &mid_box, started) {
                Ok(Some(())) => Ok(()),
                Ok(None) => drive_antigravity_legacy(&t, &rx, tx, &mid_box, started),
                Err(e) => Err(e),
            }
        }
        "deepseek" => drive_deepseek(&t, &rx, tx, &mid_box, started),
        "custom" => drive_custom(&t, &rx, tx, &mid_box, started),
        _ => bail!("暂不支持的引擎 {eng}"),
    }
}

fn effective_perm<'a>(t: &'a Turn) -> &'a str {
    let eng = st(&t.employee, "engine");
    let ep = st(&t.employee, "permission_mode");
    if !ep.is_empty() {
        return ep;
    }
    let cp = st(&t.cfg["engines"][eng], "permission_mode");
    if !cp.is_empty() {
        return cp;
    }
    if eng == "claude" {
        "accept_edit"
    } else {
        "full_auto"
    }
}

fn effective_model<'a>(t: &'a Turn) -> &'a str {
    let eng = st(&t.employee, "engine");
    let m = st(&t.employee, "model");
    if !m.is_empty() {
        m
    } else {
        st(&t.cfg["engines"][eng], "default_model")
    }
}

fn valid_extra_dirs(t: &Turn) -> Vec<String> {
    let mut out = Vec::new();
    let cwd_key = norm_path_key(st(&t.project, "workdir"));
    for d in array(&t.project, "extra_workdirs") {
        if Path::new(&d).is_dir()
            && norm_path_key(&d) != cwd_key
            && !out.iter().any(|x: &String| norm_path_key(x) == norm_path_key(&d))
        {
            out.push(d);
        }
    }
    out
}

fn spawn_pipe_readers(
    out: std::process::ChildStdout,
    stderr: std::process::ChildStderr,
) -> (Receiver<String>, Receiver<String>) {
    let (ltx, lrx) = crossbeam_channel::bounded(256);
    let (etx, erx) = crossbeam_channel::bounded(1);
    thread::spawn(move || {
        let mut tail = String::new();
        for l in BufReader::new(stderr).lines().map_while(Result::ok) {
            if !l.trim().is_empty() {
                tail = l.chars().take(400).collect();
            }
        }
        let _ = etx.send(tail);
    });
    thread::spawn(move || {
        for line in BufReader::new(out).lines().map_while(Result::ok) {
            if ltx.send(line).is_err() {
                break;
            }
        }
    });
    (lrx, erx)
}

// =========================================================================
// 1. Codex (`codex app-server --stdio`)
// =========================================================================

fn is_codex_retry_notice(ev: &V, msg: &str) -> bool {
    if ev["willRetry"] == true || ev["will_retry"] == true || ev["retryable"] == true {
        return true;
    }
    let low = msg.to_ascii_lowercase();
    low.contains("reconnecting")
        || low.contains("retrying")
        || low.contains("connection reset")
        || low.contains("temporarily unavailable")
        || low.contains("network error")
}

fn drive_codex(
    t: &Turn,
    rx: &Receiver<Control>,
    tx: &Sender<Event>,
    mid_box: &Arc<std::sync::Mutex<String>>,
    started: Instant,
) -> Result<()> {
    let model = effective_model(t);
    let effort = st(&t.employee, "reasoning_effort");
    let perm = effective_perm(t);
    let cwd = st(&t.project, "workdir");
    let extras = valid_extra_dirs(t);

    let mut c = cli("codex", &t.cfg)?;
    c.args(["app-server", "--stdio", "--enable", "default_mode_request_user_input"]);
    if !effort.is_empty() {
        c.args(["-c", &format!("model_reasoning_effort=\"{effort}\"")]);
    }
    for tok in split_args(st(&t.cfg["engines"]["codex"], "extra_args"))
        .into_iter()
        .chain(split_args(st(&t.employee, "extra_args")))
    {
        c.arg(tok);
    }
    c.current_dir(cwd)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    let mut child = c.spawn().context("codex 启动失败")?;
    let mut input = child.stdin.take().unwrap();
    let (events, errrx) = spawn_pipe_readers(child.stdout.take().unwrap(), child.stderr.take().unwrap());

    let result = (|| -> Result<()> {
        wire(
            &mut input,
            json!({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "clientInfo": {"name": "ai_team_native", "version": "1.0.0"},
                    "capabilities": {"experimentalApi": true}
                }
            }),
        )?;

        let mut answer = String::new();
        let mut tid = String::new();
        let mut turn_id = String::new();
        let mut trying_resume = !t.session.is_empty();
        let mut use_fallback_prompt = false;
        let mut use_granular = matches!(perm, "full_auto" | "plan");
        let mut pending: HashMap<String, V> = HashMap::new();
        let mut async_pending: HashMap<String, String> = HashMap::new();
        let mut async_question_ids: std::collections::HashSet<String> = Default::default();
        let mut pending_steer: HashMap<i64, (String, Vec<String>)> = HashMap::new();
        let mut pending_turn_start: std::collections::HashSet<i64> = Default::default();
        let mut flushed_items: std::collections::HashSet<String> = Default::default();
        let mut item_texts: HashMap<String, String> = HashMap::new();
        let mut had_steered = false;
        let mut turn_done = false;
        let mut active_tools = 0usize;
        let mut last = Instant::now();
        let mut turn_started = started;
        let timeout = t.cfg["timeout_seconds"].as_u64().unwrap_or(0);
        let ticker = tick(Duration::from_secs(1));
        let mut req_seq = 10i64;

        let build_approval_policy = |granular: bool| -> V {
            if matches!(perm, "full_auto" | "plan") {
                if granular {
                    json!({"granular": {"mcp_elicitations": true, "rules": false, "sandbox_approval": false}})
                } else {
                    json!("never")
                }
            } else {
                json!("on-request")
            }
        };

        let build_turn_opts = |thread_id: &str, inputs: Vec<V>, granular: bool| -> V {
            let mut writable_roots = vec![cwd.to_owned()];
            writable_roots.extend(extras.iter().cloned());
            let sandbox_policy = if perm == "plan" {
                json!({"type": "readOnly", "networkAccess": false})
            } else {
                json!({"type": "workspaceWrite", "writableRoots": writable_roots, "networkAccess": true})
            };
            let mut opts = json!({
                "threadId": thread_id,
                "input": inputs,
                "cwd": cwd,
                "approvalPolicy": build_approval_policy(granular),
                "sandboxPolicy": sandbox_policy
            });
            if !matches!(perm, "full_auto" | "plan") {
                opts["approvalsReviewer"] = json!("user");
            }
            if !model.is_empty() { opts["model"] = json!(model); }
            if !effort.is_empty() { opts["effort"] = json!(effort); }
            match st(&t.employee, "codex_speed") {
                "fast" => opts["serviceTierForTurn"] = json!("priority"),
                "default" => opts["serviceTierForTurn"] = json!("default"),
                _ => {}
            }
            opts
        };

        let emit_split = |mid_box: &Arc<std::sync::Mutex<String>>,
                          tx: &Sender<Event>,
                          tid: &str,
                          turn_started: &mut Instant,
                          answer: &mut String,
                          item_texts: &mut HashMap<String, String>,
                          flushed_items: &mut std::collections::HashSet<String>| {
            for (k, v) in item_texts.drain() {
                if !v.is_empty() {
                    flushed_items.insert(k);
                }
            }
            let next_mid = id();
            let elapsed = format!("{:.1}s", turn_started.elapsed().as_secs_f32());
            emit_ev(
                mid_box,
                tx,
                "turn_split",
                json!({"next_mid": next_mid, "session": tid, "meta": elapsed}),
            );
            *mid_box.lock().unwrap() = next_mid;
            answer.clear();
            *turn_started = Instant::now();
        };

        loop {
            crossbeam_channel::select! {
                recv(ticker) -> _ => {
                    if timeout > 0 && pending.is_empty() && async_pending.is_empty() {
                        let limit = if active_tools > 0 { (timeout * 4).max(1200) } else { timeout.max(15) };
                        if last.elapsed().as_secs() > limit {
                            bail!("等待 Codex 回复超时（连续 {limit}s 无进展）");
                        }
                    }
                }
                recv(rx) -> ctrl => match ctrl {
                    Err(_) | Ok(Control::Stop) => {
                        if !tid.is_empty() && !turn_id.is_empty() {
                            req_seq += 1;
                            let _ = wire(&mut input, json!({"jsonrpc":"2.0","id":req_seq,"method":"turn/interrupt","params":{"threadId":tid,"turnId":turn_id}}));
                        }
                        bail!("已停止");
                    }
                    Ok(Control::Steer(s, files)) => {
                        let mut inputs = vec![json!({"type":"text","text":s})];
                        for f in valid_images(&files) {
                            inputs.push(json!({"type":"localImage","path":f}));
                        }
                        if !tid.is_empty() && !turn_id.is_empty() && !turn_done {
                            req_seq += 1;
                            pending_steer.insert(req_seq, (s, files));
                            wire(&mut input, json!({"jsonrpc":"2.0","id":req_seq,"method":"turn/steer","params":{"threadId":tid,"expectedTurnId":turn_id,"input":inputs}}))?;
                        } else if !tid.is_empty() {
                            // Previous turn just completed — seamlessly launch follow-up turn on same live thread
                            had_steered = true;
                            turn_done = false;
                            emit_split(mid_box, tx, &tid, &mut turn_started, &mut answer, &mut item_texts, &mut flushed_items);
                            req_seq += 1;
                            pending_turn_start.insert(req_seq);
                            let opts = build_turn_opts(&tid, inputs, use_granular);
                            wire(&mut input, json!({"jsonrpc":"2.0","id":req_seq,"method":"turn/start","params":opts}))?;
                        }
                    }
                    Ok(Control::Answer(v)) => {
                        let iid = st(&v, "interaction_id").to_owned();
                        if let Some(q_iid) = async_pending.remove(&iid) {
                            last = Instant::now();
                            let cancelled = flag(&v, "cancelled");
                            let reply_txt = if cancelled {
                                emit_ev(mid_box, tx, "step", json!({"op":"tool_update","id":q_iid,"status":"denied","output":"用户取消回答"}));
                                "用户取消了本次问题回答，请无需继续等待。".to_owned()
                            } else {
                                let mut lines = Vec::new();
                                if let Some(obj) = v["answers"].as_object() {
                                    for (k, vals) in obj {
                                        let joined = vals.as_array().into_iter().flatten().filter_map(V::as_str).collect::<Vec<_>>().join(", ");
                                        if !joined.is_empty() {
                                            lines.push(format!("- {k}: {joined}"));
                                        }
                                    }
                                }
                                let preview = lines.join("\n");
                                emit_ev(mid_box, tx, "step", json!({"op":"tool_update","id":q_iid,"status":"done","output":preview}));
                                format!("以下是用户在弹窗中提交的回答，请据此继续处理：\n{preview}")
                            };
                            if !tid.is_empty() {
                                let inputs = vec![json!({"type":"text","text":reply_txt})];
                                if !turn_id.is_empty() && !turn_done {
                                    req_seq += 1;
                                    let _ = wire(&mut input, json!({"jsonrpc":"2.0","id":req_seq,"method":"turn/steer","params":{"threadId":tid,"expectedTurnId":turn_id,"input":inputs}}));
                                } else if !cancelled {
                                    turn_done = false;
                                    req_seq += 1;
                                    pending_turn_start.insert(req_seq);
                                    let opts = build_turn_opts(&tid, inputs, use_granular);
                                    let _ = wire(&mut input, json!({"jsonrpc":"2.0","id":req_seq,"method":"turn/start","params":opts}));
                                }
                            }
                            if turn_done && async_pending.is_empty() && pending.is_empty() && pending_steer.is_empty() {
                                break;
                            }
                            continue;
                        }
                        let Some(pend) = pending.remove(&iid) else { continue };
                        last = Instant::now();
                        let method = st(&pend, "method");
                        let resp_result = if method == "item/tool/requestUserInput" {
                            let mut answers = json!({});
                            if let Some(a) = v["answers"].as_object() {
                                for (k, x) in a {
                                    answers[k] = json!({"answers": x});
                                }
                            }
                            json!({"answers": answers})
                        } else if method == "mcpServer/elicitation/request" {
                            let act = if flag(&v, "cancelled") { "cancel" } else { "accept" };
                            json!({"action": act, "content": v["answers"]})
                        } else {
                            let opt = st(&v, "option_id");
                            let dec = if flag(&v, "cancelled") || opt == "decline" || opt == "deny" {
                                json!("decline")
                            } else if opt == "cancel" {
                                json!("cancel")
                            } else if opt == "acceptForSession" || opt == "allow_session" {
                                json!("acceptForSession")
                            } else if opt == "accept_policy" && pend["params"]["proposedExecpolicyAmendment"].is_array() {
                                json!({"acceptWithExecpolicyAmendment": {"execpolicy_amendment": pend["params"]["proposedExecpolicyAmendment"]}})
                            } else {
                                json!("accept")
                            };
                            json!({"decision": dec})
                        };
                        wire(&mut input, json!({"jsonrpc":"2.0","id":pend["id"],"result":resp_result}))?;
                    }
                },
                recv(events) -> raw => {
                    let Ok(raw) = raw else { break };
                    let Ok(e) = serde_json::from_str::<V>(&raw) else { continue };
                    last = Instant::now();
                    let rid = e["id"].as_i64().unwrap_or(0);
                    if !e["error"].is_null() {
                        // Steer RPC race error (e.g. turn just ended) -> seamlessly launch follow-up turn/start!
                        if let Some((s_txt, s_files)) = pending_steer.remove(&rid) {
                            if !tid.is_empty() {
                                had_steered = true;
                                turn_done = false;
                                emit_split(mid_box, tx, &tid, &mut turn_started, &mut answer, &mut item_texts, &mut flushed_items);
                                let mut inputs = vec![json!({"type":"text","text":s_txt})];
                                for f in valid_images(&s_files) {
                                    inputs.push(json!({"type":"localImage","path":f}));
                                }
                                req_seq += 1;
                                pending_turn_start.insert(req_seq);
                                let opts = build_turn_opts(&tid, inputs, use_granular);
                                wire(&mut input, json!({"jsonrpc":"2.0","id":req_seq,"method":"turn/start","params":opts}))?;
                            }
                            continue;
                        }
                        // Fallback: granular approvalPolicy unsupported on older Codex -> retry with "never"
                        if rid == 2 && use_granular {
                            use_granular = false;
                            let mut opts = json!({
                                "cwd": cwd,
                                "approvalPolicy": build_approval_policy(false),
                                "sandbox": if perm == "plan" { "read-only" } else { "workspace-write" }
                            });
                            if !model.is_empty() { opts["model"] = json!(model); }
                            if trying_resume {
                                opts["threadId"] = json!(t.session);
                                opts["excludeTurns"] = json!(true);
                            }
                            wire(&mut input, json!({
                                "jsonrpc":"2.0","id":2,
                                "method": if trying_resume { "thread/resume" } else { "thread/start" },
                                "params": opts
                            }))?;
                            continue;
                        }
                        // Fallback: thread/resume failed -> automatically try thread/start with full prompt!
                        if rid == 2 && trying_resume {
                            trying_resume = false;
                            use_fallback_prompt = true;
                            let mut opts = json!({
                                "cwd": cwd,
                                "approvalPolicy": build_approval_policy(use_granular),
                                "sandbox": if perm == "plan" { "read-only" } else { "workspace-write" }
                            });
                            if !matches!(perm, "full_auto" | "plan") {
                                opts["approvalsReviewer"] = json!("user");
                            }
                            if !model.is_empty() { opts["model"] = json!(model); }
                            wire(&mut input, json!({"jsonrpc":"2.0","id":2,"method":"thread/start","params":opts}))?;
                            continue;
                        }
                        bail!("{}", text_of(&e["error"]));
                    }
                    if e["method"].is_null() {
                        if let Some((s_txt, _)) = pending_steer.remove(&rid) {
                            had_steered = true;
                            emit_split(mid_box, tx, &tid, &mut turn_started, &mut answer, &mut item_texts, &mut flushed_items);
                            let snip: String = s_txt.split_whitespace().collect::<Vec<_>>().join(" ").chars().take(48).collect();
                            emit_ev(mid_box, tx, "step", json!({"op":"tool_update","id":format!("steer_{rid}"),"name":"steer","title":format!("⚡ 已实时接收插话：{snip}"),"status":"done"}));
                            continue;
                        }
                        if pending_turn_start.remove(&rid) {
                            let new_tid = st(&e["result"]["turn"], "id");
                            if !new_tid.is_empty() {
                                turn_id = new_tid.into();
                                emit_ev(mid_box, tx, "ready", json!(true));
                            }
                            continue;
                        }
                        match e["id"].as_i64() {
                            Some(1) => {
                                wire(&mut input, json!({"jsonrpc":"2.0","method":"initialized"}))?;
                                let sandbox = if perm == "plan" { "read-only" } else { "workspace-write" };
                                let mut opts = json!({
                                    "cwd": cwd,
                                    "approvalPolicy": build_approval_policy(use_granular),
                                    "sandbox": sandbox
                                });
                                if !matches!(perm, "full_auto" | "plan") {
                                    opts["approvalsReviewer"] = json!("user");
                                }
                                if !model.is_empty() { opts["model"] = json!(model); }
                                if trying_resume {
                                    opts["threadId"] = json!(t.session);
                                    opts["excludeTurns"] = json!(true);
                                }
                                wire(&mut input, json!({
                                    "jsonrpc": "2.0",
                                    "id": 2,
                                    "method": if trying_resume { "thread/resume" } else { "thread/start" },
                                    "params": opts
                                }))?;
                            }
                            Some(2) => {
                                tid = st(&e["result"]["thread"], "id").into();
                                ensure!(!tid.is_empty(), "缺少 Codex 会话 ID");
                                emit_ev(mid_box, tx, "session", json!(tid));
                                let prompt_text = if use_fallback_prompt && !t.fallback_prompt.is_empty() {
                                    &t.fallback_prompt
                                } else {
                                    &t.prompt
                                };
                                let mut inputs = vec![json!({"type":"text","text":prompt_text})];
                                for f in valid_images(&t.files) {
                                    inputs.push(json!({"type":"localImage","path":f}));
                                }
                                let opts = build_turn_opts(&tid, inputs, use_granular);
                                wire(&mut input, json!({"jsonrpc":"2.0","id":3,"method":"turn/start","params":opts}))?;
                            }
                            Some(3) => {
                                turn_id = st(&e["result"]["turn"], "id").into();
                                emit_ev(mid_box, tx, "ready", json!(true));
                            }
                            _ => {}
                        }
                    } else {
                        let p = &e["params"];
                        let method = st(&e, "method");
                        match method {
                            "thread/name/updated" => {
                                let name = st(p, "threadName");
                                let name = if name.is_empty() { st(p, "name") } else { name };
                                if !name.is_empty() {
                                    emit_ev(mid_box, tx, "title", json!(name));
                                }
                            }
                            "error" => {
                                let err_msg = text_of(if p["error"].is_object() { &p["error"] } else { p });
                                if is_codex_retry_notice(p, &err_msg) {
                                    let title = if err_msg.is_empty() {
                                        "Codex 网络波动，正在自动重连…".to_owned()
                                    } else {
                                        format!("Codex 正在重连 · {}", err_msg.chars().take(80).collect::<String>())
                                    };
                                    emit_ev(mid_box, tx, "step", json!({"op":"tool_update","id":"codex_reconnect","name":"reconnect","title":title,"status":"running"}));
                                } else if !err_msg.is_empty() {
                                    bail!("{err_msg}");
                                }
                            }
                            "item/agentMessage/delta" => {
                                let iid = if !st(p, "itemId").is_empty() {
                                    st(p, "itemId")
                                } else if !st(p, "item_id").is_empty() {
                                    st(p, "item_id")
                                } else {
                                    "msg_0"
                                };
                                if async_question_ids.contains(iid) || flushed_items.contains(iid) {
                                    continue;
                                }
                                let d = st(p, "delta");
                                if !d.is_empty() {
                                    let need_sep = !item_texts.contains_key(iid)
                                        && item_texts.values().any(|v| !v.is_empty());
                                    let entry = item_texts.entry(iid.to_owned()).or_default();
                                    entry.push_str(d);
                                    if need_sep {
                                        answer.push_str("\n\n");
                                        emit_ev(mid_box, tx, "delta", json!("\n\n"));
                                    }
                                    answer.push_str(d);
                                    emit_ev(mid_box, tx, "delta", json!(d));
                                }
                            }
                            "item/reasoning/summaryTextDelta" | "item/reasoning/textDelta" => {
                                let d = st(p, "delta");
                                if !d.is_empty() {
                                    emit_ev(mid_box, tx, "step", json!({"op":"thinking_delta","id":st(p,"itemId"),"delta":d}));
                                }
                            }
                            "item/started" => {
                                let it = &p["item"];
                                let itype = st(it, "type");
                                let iid = st(it, "id");
                                if matches!(itype, "agentMessage" | "agent_message")
                                    && st(it, "delivery").eq_ignore_ascii_case("async")
                                    && it["questions"].as_array().is_some_and(|a| !a.is_empty())
                                {
                                    if async_question_ids.insert(iid.to_owned()) {
                                        let req_id = format!("codex_aq_{}", id());
                                        async_pending.insert(req_id.clone(), iid.to_owned());
                                        emit_ev(mid_box, tx, "step", json!({"op":"tool_start","id":iid,"name":"request_user_input","title":"询问用户","detail":""}));
                                        emit_ev(mid_box, tx, "request", json!({
                                            "id": req_id,
                                            "kind": "question",
                                            "title": "需要你的回答",
                                            "tool_name": "request_user_input_async",
                                            "questions": it["questions"],
                                        }));
                                    }
                                } else if !matches!(itype, "agentMessage" | "agent_message" | "userMessage" | "reasoning") {
                                    active_tools += 1;
                                    let (title, detail) = timeline::format_tool_step(itype, it, "");
                                    let img_path = timeline::detect_step_image(itype, it, &detail).unwrap_or_default();
                                    emit_ev(mid_box, tx, "step", json!({"op":"tool_start","id":iid,"name":itype,"title":title,"detail":detail,"image_path":img_path}));
                                }
                            }
                            "item/completed" => {
                                let it = &p["item"];
                                let itype = st(it, "type");
                                let iid = st(it, "id");
                                if matches!(itype, "agentMessage" | "agent_message") {
                                    if st(it, "delivery").eq_ignore_ascii_case("async")
                                        && it["questions"].as_array().is_some_and(|a| !a.is_empty())
                                    {
                                        if async_question_ids.insert(iid.to_owned()) {
                                            let req_id = format!("codex_aq_{}", id());
                                            async_pending.insert(req_id.clone(), iid.to_owned());
                                            emit_ev(mid_box, tx, "step", json!({"op":"tool_start","id":iid,"name":"request_user_input","title":"询问用户","detail":""}));
                                            emit_ev(mid_box, tx, "request", json!({
                                                "id": req_id,
                                                "kind": "question",
                                                "title": "需要你的回答",
                                                "tool_name": "request_user_input_async",
                                                "questions": it["questions"],
                                            }));
                                        }
                                        continue;
                                    }
                                    if !async_question_ids.contains(iid) && !flushed_items.contains(iid) && answer.is_empty() {
                                        let txt = st(it, "text");
                                        if !txt.is_empty() {
                                            answer.push_str(txt);
                                            emit_ev(mid_box, tx, "delta", json!(txt));
                                        }
                                    }
                                } else if itype == "reasoning" {
                                    emit_ev(mid_box, tx, "step", json!({"op":"thinking_done","id":iid}));
                                } else if itype != "userMessage" {
                                    active_tools = active_tools.saturating_sub(1);
                                    let (title, detail) = timeline::format_tool_step(itype, it, "");
                                    let img_path = timeline::detect_step_image(itype, it, &detail).unwrap_or_default();
                                    let failed = st(it, "status") == "failed" || it["exitCode"].as_i64().is_some_and(|c| c != 0);
                                    let out = text_of(&it["aggregatedOutput"]);
                                    emit_ev(mid_box, tx, "step", json!({
                                        "op": "tool_update",
                                        "id": iid,
                                        "name": itype,
                                        "title": title,
                                        "detail": detail,
                                        "image_path": img_path,
                                        "status": if failed { "error" } else { "done" },
                                        "output": out.chars().take(1200).collect::<String>(),
                                    }));
                                }
                            }
                            "turn/completed" => {
                                emit_ev(mid_box, tx, "step", json!({"op":"thinking_done","id":""}));
                                turn_id.clear();
                                turn_done = true;
                                if p["turn"]["status"] == "failed" {
                                    bail!("{}", text_of(&p["turn"]["error"]));
                                }
                                if async_pending.is_empty() && pending.is_empty() && pending_steer.is_empty() && pending_turn_start.is_empty() {
                                    break;
                                }
                            }
                            "item/commandExecution/requestApproval"
                            | "item/fileChange/requestApproval"
                            | "execCommandApproval"
                            | "applyPatchApproval"
                            | "item/permissions/requestApproval" => {
                                let is_file = method.contains("fileChange") || method.contains("Patch");
                                if perm == "full_auto" || (perm == "accept_edit" && is_file) {
                                    wire(&mut input, json!({"jsonrpc":"2.0","id":e["id"],"result":{"decision":"acceptForSession"}}))?;
                                    continue;
                                }
                                let req_id = format!("codex_{}", e["id"]);
                                let cmd_txt = st(p, "command");
                                let reason = st(p, "reason");
                                let summary = if is_file {
                                    "应用工作区文件改动".to_owned()
                                } else if !cmd_txt.is_empty() {
                                    format!("执行命令: {}", cmd_txt.lines().next().unwrap_or("").chars().take(80).collect::<String>())
                                } else {
                                    "请求执行权限".to_owned()
                                };
                                let mut opts = vec![
                                    json!({"id":"accept","kind":"allow","label":"允许本次","description":"仅允许本次操作"}),
                                    json!({"id":"acceptForSession","kind":"allow_session","label":"本会话允许","description":"本会话同类操作不再询问"}),
                                ];
                                if p["proposedExecpolicyAmendment"].is_array() {
                                    opts.insert(1, json!({"id":"accept_policy","kind":"allow_session","label":"允许并记住规则","description":"保存命令白名单规则"}));
                                }
                                opts.push(json!({"id":"decline","kind":"deny","label":"拒绝","description":"拒绝本次操作但继续对话"}));
                                opts.push(json!({"id":"cancel","kind":"cancel","label":"拒绝并中止","description":"拒绝并立即停止本轮"}));
                                let detail = if !cmd_txt.is_empty() {
                                    format!("命令:\n{cmd_txt}{}", if reason.is_empty() { String::new() } else { format!("\n\n原因: {reason}") })
                                } else {
                                    p.to_string()
                                };
                                pending.insert(req_id.clone(), e.clone());
                                emit_ev(mid_box, tx, "request", json!({
                                    "id": req_id,
                                    "kind": "approval",
                                    "title": if is_file { "文件修改审批" } else { "命令执行审批" },
                                    "tool_name": if is_file { "FileChange" } else { "Shell" },
                                    "summary": summary,
                                    "detail": detail,
                                    "options": opts,
                                }));
                            }
                            "item/tool/requestUserInput" | "mcpServer/elicitation/request" => {
                                let req_id = format!("codex_q_{}", e["id"]);
                                pending.insert(req_id.clone(), e.clone());
                                emit_ev(mid_box, tx, "request", json!({
                                    "id": req_id,
                                    "kind": "question",
                                    "title": "需要你的回答",
                                    "tool_name": "RequestUserInput",
                                    "questions": p["questions"],
                                    "detail": st(p, "message"),
                                }));
                            }
                            _ if !e["id"].is_null() => {
                                wire(&mut input, json!({"jsonrpc":"2.0","id":e["id"],"error":{"code":-32601,"message":"unsupported request"}}))?;
                            }
                            _ => {}
                        }
                    }
                }
            }
        }
        let elapsed = format!("{:.1}s", turn_started.elapsed().as_secs_f32());
        let meta = if model.is_empty() {
            elapsed
        } else {
            format!("{elapsed} · {model}")
        };
        emit_ev(mid_box, tx, "meta", json!(meta));
        if answer.trim().is_empty() && had_steered {
            emit_ev(mid_box, tx, "delta", json!("（实时插话指令已并入上一轮处理完成）"));
            return Ok(());
        }
        ensure!(
            !answer.trim().is_empty(),
            "未收到有效回复。{}",
            errrx.recv_timeout(Duration::from_millis(250)).unwrap_or_default()
        );
        Ok(())
    })();

    drop(input);
    kill_tree(&mut child);
    result
}

// =========================================================================
// 2. Claude Code (`claude -p --output-format stream-json --input-format stream-json`)
// =========================================================================

fn drive_claude(
    t: &Turn,
    rx: &Receiver<Control>,
    tx: &Sender<Event>,
    mid_box: &Arc<std::sync::Mutex<String>>,
    started: Instant,
) -> Result<()> {
    let model = effective_model(t);
    let effort = st(&t.employee, "reasoning_effort");
    let perm = effective_perm(t);
    let cwd = st(&t.project, "workdir");
    let extras = valid_extra_dirs(t);

    // Prefer genuine interactive ConPTY mode on Windows (uses Claude Code's native CLI entrypoint
    // with higher quota allowance than `-p`), falling back to stream-json only if ConPTY fails.
    #[cfg(windows)]
    {
        if let Some(()) = crate::claude_pty::run_interactive(
            t, rx, tx, mid_box, started, &model, effort, perm, &extras,
        )? {
            return Ok(());
        }
    }

    let run_once = |resume_sid: &str, prompt_text: &str| -> Result<()> {
        let mut c = cli("claude", &t.cfg)?;
        c.args([
            "-p",
            "--output-format",
            "stream-json",
            "--verbose",
            "--include-partial-messages",
            "--input-format",
            "stream-json",
            "--replay-user-messages",
            "--permission-prompt-tool",
            "stdio",
        ]);
        if !resume_sid.is_empty() {
            c.args(["--resume", resume_sid]);
        }
        if !model.is_empty() {
            c.args(["--model", model]);
        }
        if !effort.is_empty() {
            c.args(["--effort", effort]);
        }
        match perm {
            "plan" => {
                c.args(["--permission-mode", "plan"]);
            }
            "accept_edit" => {
                c.args(["--permission-mode", "acceptEdits"]);
            }
            "full_auto" => {
                c.args(["--permission-mode", "bypassPermissions"]);
            }
            _ => {}
        }
        for d in &extras {
            c.args(["--add-dir", d]);
        }
        for args in [st(&t.cfg["engines"]["claude"], "extra_args"), st(&t.employee, "extra_args")] {
            c.args(split_args(args));
        }
        c.current_dir(cwd)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped());

        let mut child = c.spawn().context("claude 启动失败")?;
        let mut input = Some(child.stdin.take().unwrap());
        let (events, errrx) =
            spawn_pipe_readers(child.stdout.take().unwrap(), child.stderr.take().unwrap());

        let res = (|| -> Result<()> {
            if let Some(w) = input.as_mut() {
                let _ = wire(
                    w,
                    json!({"type":"control_request","request_id":"init_1","request":{"subtype":"initialize"}}),
                );
                wire(
                    w,
                    json!({"type":"user","message":{"role":"user","content":[{"type":"text","text":prompt_text}]}}),
                )?;
            }
            let mut answer = String::new();
            let mut cur_sid = resume_sid.to_owned();
            let mut got_delta = false;
            let mut pending: HashMap<String, V> = HashMap::new();
            let mut block_tools: HashMap<i64, (String, String, String)> = HashMap::new();
            let mut active_tools = 0usize;
            let mut pending_steers = 0usize;
            let mut had_steered = false;
            let mut steer_seq = 0u64;
            let mut turn_started = started;
            let mut last = Instant::now();
            let timeout = t.cfg["timeout_seconds"].as_u64().unwrap_or(0);
            let ticker = tick(Duration::from_secs(1));
            let mut meta_extra = String::new();

            loop {
                crossbeam_channel::select! {
                    recv(ticker) -> _ => {
                        if timeout > 0 && pending.is_empty() {
                            let limit = if active_tools > 0 { (timeout * 4).max(1200) } else { timeout.max(15) };
                            if last.elapsed().as_secs() > limit {
                                bail!("等待 Claude 回复超时（连续 {limit}s 无进展）");
                            }
                        }
                    }
                    recv(rx) -> ctrl => match ctrl {
                        Err(_) | Ok(Control::Stop) => bail!("已停止"),
                        Ok(Control::Steer(s, _)) => {
                            if let Some(w) = input.as_mut() {
                                steer_seq += 1;
                                pending_steers += 1;
                                had_steered = true;
                                // Gracefully interrupt the current in-flight Claude turn on the warm process,
                                // then immediately queue the steered user message!
                                let _ = wire(
                                    w,
                                    json!({"type":"control_request","request_id":format!("int_{steer_seq}"),"request":{"subtype":"interrupt"}}),
                                );
                                wire(w, json!({"type":"user","message":{"role":"user","content":[{"type":"text","text":s}]}}))?;
                                let snip: String = s.split_whitespace().collect::<Vec<_>>().join(" ").chars().take(48).collect();
                                emit_ev(mid_box, tx, "step", json!({"op":"tool_update","id":format!("cl_steer_{steer_seq}"),"name":"steer","title":format!("⚡ Claude 已接收实时插话：{snip}"),"status":"done"}));
                            }
                        }
                        Ok(Control::Answer(v)) => {
                            let iid = st(&v, "interaction_id").to_owned();
                            let Some(pend) = pending.remove(&iid) else { continue };
                            last = Instant::now();
                            let Some(w) = input.as_mut() else { continue };
                            let req = &pend["request"];
                            let tool_name = st(req, "tool_name");
                            let response = if tool_name == "AskUserQuestion" {
                                if flag(&v, "cancelled") {
                                    json!({"behavior":"deny","message":"用户取消回答"})
                                } else {
                                    let mut updated = req["input"].clone();
                                    let mut ans_map = serde_json::Map::new();
                                    if let Some(obj) = v["answers"].as_object() {
                                        for (k, vals) in obj {
                                            let joined = vals
                                                .as_array()
                                                .into_iter()
                                                .flatten()
                                                .filter_map(V::as_str)
                                                .collect::<Vec<_>>()
                                                .join(", ");
                                            ans_map.insert(k.clone(), json!(joined));
                                        }
                                    }
                                    updated["answers"] = V::Object(ans_map);
                                    json!({"behavior":"allow","updatedInput":updated})
                                }
                            } else {
                                let opt = st(&v, "option_id");
                                let approved = matches!(opt, "allow" | "accept" | "allow_session" | "acceptForSession")
                                    && !flag(&v, "cancelled");
                                if approved {
                                    let mut r = json!({"behavior":"allow","updatedInput":req["input"]});
                                    if matches!(opt, "allow_session" | "acceptForSession")
                                        && req["permission_suggestions"].is_array()
                                    {
                                        r["updatedPermissions"] = req["permission_suggestions"].clone();
                                    }
                                    r
                                } else {
                                    json!({"behavior":"deny","message":"用户拒绝执行"})
                                }
                            };
                            wire(w, json!({
                                "type": "control_response",
                                "response": {
                                    "subtype": "success",
                                    "request_id": pend["request_id"],
                                    "response": response
                                }
                            }))?;
                        }
                    },
                    recv(events) -> raw => {
                        let Ok(raw) = raw else { break };
                        let Ok(e) = serde_json::from_str::<V>(&raw) else { continue };
                        last = Instant::now();
                        for k in ["session_id", "sessionId"] {
                            if let Some(sid) = e[k].as_str() && !sid.is_empty() {
                                cur_sid = sid.to_owned();
                                emit_ev(mid_box, tx, "session", json!(sid));
                            }
                        }
                        match st(&e, "type") {
                            "system" => {
                                emit_ev(mid_box, tx, "ready", json!(true));
                            }
                            "stream_event" => {
                                let ev = &e["event"];
                                match st(ev, "type") {
                                    "content_block_start" => {
                                        let idx = ev["index"].as_i64().unwrap_or(0);
                                        let cb = &ev["content_block"];
                                        if cb["type"] == "tool_use" {
                                            active_tools += 1;
                                            let tid = st(cb, "id").to_owned();
                                            let tname = st(cb, "name").to_owned();
                                            let (title, _) = timeline::format_tool_step(&tname, &json!({}), "");
                                            emit_ev(mid_box, tx, "step", json!({"op":"tool_start","id":tid,"name":tname,"title":title,"detail":""}));
                                            block_tools.insert(idx, (tid, tname, String::new()));
                                        }
                                    }
                                    "content_block_delta" => {
                                        let d = &ev["delta"];
                                        if let Some(txt) = d["text"].as_str() && !txt.is_empty() {
                                            got_delta = true;
                                            answer.push_str(txt);
                                            emit_ev(mid_box, tx, "delta", json!(txt));
                                        } else if let Some(th) = d["thinking"].as_str() && !th.is_empty() {
                                            emit_ev(mid_box, tx, "step", json!({"op":"thinking_delta","id":"cl_th","delta":th}));
                                        } else if let Some(pj) = d["partial_json"].as_str() {
                                            let idx = ev["index"].as_i64().unwrap_or(0);
                                            if let Some(ent) = block_tools.get_mut(&idx) {
                                                ent.2.push_str(pj);
                                            }
                                        }
                                    }
                                    "content_block_stop" => {
                                        let idx = ev["index"].as_i64().unwrap_or(0);
                                        if let Some((tid, tname, raw_in)) = block_tools.remove(&idx) {
                                            let parsed = serde_json::from_str::<V>(&raw_in).unwrap_or(json!({}));
                                            let (title, detail) = timeline::format_tool_step(&tname, &parsed, "");
                                            let img_path = timeline::detect_step_image(&tname, &parsed, &detail).unwrap_or_default();
                                            emit_ev(mid_box, tx, "step", json!({"op":"tool_update","id":tid,"name":tname,"title":title,"detail":detail,"image_path":img_path,"status":"running"}));
                                        } else {
                                            emit_ev(mid_box, tx, "step", json!({"op":"thinking_done","id":"cl_th"}));
                                        }
                                    }
                                    _ => {
                                        let txt = st(&ev["delta"], "text");
                                        if !txt.is_empty() {
                                            got_delta = true;
                                            answer.push_str(txt);
                                            emit_ev(mid_box, tx, "delta", json!(txt));
                                        }
                                    }
                                }
                            }
                            "assistant" => {
                                let msg = &e["message"];
                                if st(msg, "model") != "<synthetic>" {
                                    if !got_delta {
                                        let txt = text_of(&msg["content"]);
                                        if !txt.is_empty() && txt.trim() != "No response requested." {
                                            answer.push_str(&txt);
                                            emit_ev(mid_box, tx, "delta", json!(txt));
                                        }
                                    }
                                    got_delta = false;
                                }
                            }
                            "user" => {
                                for blk in e["message"]["content"].as_array().into_iter().flatten() {
                                    if blk["type"] == "tool_result" {
                                        active_tools = active_tools.saturating_sub(1);
                                        let tid = st(blk, "tool_use_id");
                                        let is_err = flag(blk, "is_error");
                                        let out = text_of(&blk["content"]);
                                        emit_ev(mid_box, tx, "step", json!({
                                            "op": "tool_update",
                                            "id": tid,
                                            "status": if is_err { "error" } else { "done" },
                                            "output": out.chars().take(12000).collect::<String>(),
                                        }));
                                    }
                                }
                            }
                            "control_request" => {
                                let req = &e["request"];
                                let subtype = st(req, "subtype");
                                if subtype != "can_use_tool" {
                                    if let Some(w) = input.as_mut() {
                                        let _ = wire(w, json!({"type":"control_response","response":{"subtype":"success","request_id":e["request_id"],"response":{}}}));
                                    }
                                    continue;
                                }
                                let tool_name = st(req, "tool_name");
                                if tool_name == "AskUserQuestion" {
                                    let req_id = format!("cl_q_{}", st(&e, "request_id"));
                                    pending.insert(req_id.clone(), e.clone());
                                    emit_ev(mid_box, tx, "request", json!({
                                        "id": req_id,
                                        "kind": "question",
                                        "title": "Claude 需要你的回答",
                                        "tool_name": "AskUserQuestion",
                                        "questions": req["input"]["questions"],
                                    }));
                                } else if perm == "full_auto" {
                                    if let Some(w) = input.as_mut() {
                                        let _ = wire(w, json!({"type":"control_response","response":{"subtype":"success","request_id":e["request_id"],"response":{"behavior":"allow","updatedInput":req["input"]}}}));
                                    }
                                } else {
                                    let req_id = format!("cl_p_{}", st(&e, "request_id"));
                                    let (summary, detail) = timeline::format_tool_step(tool_name, &req["input"], "");
                                    let mut opts = vec![
                                        json!({"id":"allow","kind":"allow","label":"允许本次","description":"允许执行本次工具"}),
                                    ];
                                    if req["permission_suggestions"].is_array() {
                                        opts.push(json!({"id":"allow_session","kind":"allow_session","label":"本会话允许","description":"记住本次授权建议"}));
                                    }
                                    opts.push(json!({"id":"deny","kind":"deny","label":"拒绝","description":"拒绝执行"}));
                                    pending.insert(req_id.clone(), e.clone());
                                    emit_ev(mid_box, tx, "request", json!({
                                        "id": req_id,
                                        "kind": "approval",
                                        "title": "Claude 工具执行审批",
                                        "tool_name": tool_name,
                                        "summary": summary,
                                        "detail": detail,
                                        "options": opts,
                                    }));
                                }
                            }
                            "result" => {
                                if let Some(cost) = e["total_cost_usd"].as_f64() && cost > 0. {
                                    meta_extra = format!(" · ${cost:.4}");
                                }
                                if pending_steers > 0 {
                                    // First turn finished (or interrupted by our steer): split bubble cleanly
                                    // and keep stdin OPEN to receive the steered turn's output!
                                    pending_steers -= 1;
                                    if answer.is_empty() && !flag(&e, "is_error") {
                                        let txt = text_of(&e["result"]);
                                        if !txt.is_empty() && txt.trim() != "No response requested." {
                                            answer.push_str(&txt);
                                            emit_ev(mid_box, tx, "delta", json!(txt));
                                        }
                                    }
                                    let elapsed = format!("{:.1}s{meta_extra}", turn_started.elapsed().as_secs_f32());
                                    let next_mid = id();
                                    emit_ev(mid_box, tx, "turn_split", json!({"next_mid": next_mid, "session": cur_sid, "meta": elapsed}));
                                    *mid_box.lock().unwrap() = next_mid;
                                    answer.clear();
                                    got_delta = false;
                                    meta_extra.clear();
                                    turn_started = Instant::now();
                                    continue;
                                }
                                if flag(&e, "is_error") {
                                    bail!("{}", text_of(&e["result"]));
                                }
                                if answer.is_empty() {
                                    let txt = text_of(&e["result"]);
                                    if !txt.is_empty() && txt.trim() != "No response requested." {
                                        answer.push_str(&txt);
                                        emit_ev(mid_box, tx, "delta", json!(txt));
                                    }
                                }
                                drop(input.take());
                            }
                            "error" => bail!("{}", text_of(&e["error"])),
                            _ => {}
                        }
                    }
                }
            }
            let elapsed = format!("{:.1}s{meta_extra}", turn_started.elapsed().as_secs_f32());
            emit_ev(mid_box, tx, "meta", json!(elapsed));
            if answer.trim().is_empty() && had_steered {
                emit_ev(mid_box, tx, "delta", json!("（实时插话指令已并入上一轮处理完成）"));
                return Ok(());
            }
            ensure!(
                !answer.trim().is_empty(),
                "未收到有效回复。{}",
                errrx.recv_timeout(Duration::from_millis(250)).unwrap_or_default()
            );
            Ok(())
        })();
        drop(input);
        kill_tree(&mut child);
        res
    };

    match run_once(&t.session, &t.prompt) {
        Ok(()) => Ok(()),
        Err(e) if !t.session.is_empty() && !e.to_string().contains("已停止") => {
            let fb = if !t.fallback_prompt.is_empty() {
                &t.fallback_prompt
            } else {
                &t.prompt
            };
            run_once("", fb)
        }
        Err(e) => Err(e),
    }
}

// =========================================================================
// 3. Antigravity (`agy acp` primary + legacy `-p --output-format stream-json` fallback)
// =========================================================================

fn drive_antigravity_acp(
    t: &Turn,
    rx: &Receiver<Control>,
    tx: &Sender<Event>,
    mid_box: &Arc<std::sync::Mutex<String>>,
    started: Instant,
) -> Result<Option<()>> {
    let model = effective_model(t);
    let effort = st(&t.employee, "reasoning_effort");
    let perm = effective_perm(t);
    let cwd = st(&t.project, "workdir");
    let extras = valid_extra_dirs(t);

    let mut c = cli("antigravity", &t.cfg)?;
    c.arg("acp");
    if perm == "full_auto" {
        c.arg("--dangerously-skip-permissions");
    }
    for d in &extras {
        c.args(["--add-dir", d]);
    }
    c.current_dir(cwd)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    let Ok(mut child) = c.spawn() else {
        return Ok(None);
    };
    let mut input = child.stdin.take().unwrap();
    let (events, errrx) =
        spawn_pipe_readers(child.stdout.take().unwrap(), child.stderr.take().unwrap());

    let mut initialized = false;
    let outcome = (|| -> Result<Option<()>> {
        wire(
            &mut input,
            json!({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": 1,
                    "clientCapabilities": {"elicitation": {"form": {}, "url": {}}},
                    "clientInfo": {"name": "ai-employee-group", "version": "1.0.0"}
                }
            }),
        )?;

        let mut sid = String::new();
        let mut trying_resume = !t.session.is_empty();
        let mut use_fallback_prompt = false;
        let mut active_prompt_id: i64 = 0;
        let mut superseded_ids: std::collections::HashSet<i64> = Default::default();
        let mut had_steered = false;
        let mut req_seq: i64 = 10;
        let mut answer = String::new();
        let mut last_intermediate = String::new();
        let mut note_seq: usize = 0;
        let mut pending: HashMap<String, V> = HashMap::new();
        let mut active_tools = 0usize;
        let mut turn_started = started;
        let mut last = Instant::now();
        let timeout = t.cfg["timeout_seconds"].as_u64().unwrap_or(0);
        let ticker = tick(Duration::from_secs(1));
        let mut tokens_meta = String::new();

        // Demote pre-tool / between-turn Antigravity commentary into the collapsible process
        // timeline so ONLY the final answer stays in the reply bubble!
        let demote_intermediate = |answer: &mut String,
                                   last_intermediate: &mut String,
                                   note_seq: &mut usize,
                                   mid_box: &Arc<std::sync::Mutex<String>>,
                                   tx: &Sender<Event>| {
            let trimmed = answer.trim().to_owned();
            if trimmed.is_empty() {
                return;
            }
            *note_seq += 1;
            let first_line: String = trimmed
                .lines()
                .map(str::trim)
                .find(|l| !l.is_empty())
                .unwrap_or("")
                .chars()
                .take(56)
                .collect();
            emit_ev(
                mid_box,
                tx,
                "step",
                json!({
                    "op": "tool_update",
                    "id": format!("agy_note_{}", *note_seq),
                    "name": "progress",
                    "title": format!("阶段进展：{first_line}"),
                    "detail": trimmed,
                    "status": "done",
                }),
            );
            *last_intermediate = trimmed;
            answer.clear();
            emit_ev(mid_box, tx, "replace", json!(""));
        };

        loop {
            crossbeam_channel::select! {
                recv(ticker) -> _ => {
                    if !initialized && last.elapsed().as_secs() >= 8 {
                        return Ok(None);
                    }
                    if timeout > 0 && pending.is_empty() {
                        let limit = if active_tools > 0 { (timeout * 4).max(1800) } else { timeout.max(15) };
                        if last.elapsed().as_secs() > limit {
                            bail!("Antigravity 无新输出超时（连续 {limit}s 无进展）");
                        }
                    }
                }
                recv(rx) -> ctrl => match ctrl {
                    Err(_) | Ok(Control::Stop) => {
                        if !sid.is_empty() {
                            let _ = wire(&mut input, json!({"jsonrpc":"2.0","method":"session/cancel","params":{"sessionId":sid}}));
                        }
                        bail!("已停止");
                    }
                    Ok(Control::Steer(s, files)) => {
                        if !sid.is_empty() {
                            if active_prompt_id > 0 {
                                superseded_ids.insert(active_prompt_id);
                            }
                            req_seq += 1;
                            active_prompt_id = req_seq;
                            had_steered = true;
                            let blocks = acp_prompt_blocks(&s, &files);
                            wire(&mut input, json!({"jsonrpc":"2.0","id":active_prompt_id,"method":"session/prompt","params":{"sessionId":sid,"prompt":blocks}}))?;
                            let snip: String = s.split_whitespace().collect::<Vec<_>>().join(" ").chars().take(48).collect();
                            emit_ev(mid_box, tx, "step", json!({"op":"tool_update","id":format!("agy_steer_{req_seq}"),"name":"steer","title":format!("⚡ Antigravity 已实时接收插话：{snip}"),"status":"done"}));
                        }
                    }
                    Ok(Control::Answer(v)) => {
                        let iid = st(&v, "interaction_id").to_owned();
                        let Some(pend) = pending.remove(&iid) else { continue };
                        last = Instant::now();
                        let method = st(&pend, "method");
                        if method == "session/request_permission" {
                            let opt = st(&v, "option_id");
                            let res = if flag(&v, "cancelled") || opt.is_empty() {
                                json!({"outcome": {"outcome": "cancelled"}})
                            } else {
                                json!({"outcome": {"outcome": "selected", "optionId": opt}})
                            };
                            wire(&mut input, json!({"jsonrpc":"2.0","id":pend["id"],"result":res}))?;
                        } else if flag(&v, "cancelled") {
                            wire(&mut input, json!({"jsonrpc":"2.0","id":pend["id"],"result":{"action":"cancel"}}))?;
                        } else {
                            // Map answers back to schema keys / *_other fields
                            let mut content_out = serde_json::Map::new();
                            if let Some(obj) = v["answers"].as_object() {
                                for (k, vals) in obj {
                                    let arr: Vec<String> = vals
                                        .as_array()
                                        .into_iter()
                                        .flatten()
                                        .filter_map(V::as_str)
                                        .map(str::to_owned)
                                        .collect();
                                    if arr.len() == 1 {
                                        content_out.insert(k.clone(), json!(arr[0]));
                                    } else if !arr.is_empty() {
                                        content_out.insert(k.clone(), json!(arr));
                                    }
                                }
                            }
                            wire(&mut input, json!({"jsonrpc":"2.0","id":pend["id"],"result":{"action":"accept","content":content_out}}))?;
                        }
                    }
                },
                recv(events) -> raw => {
                    let Ok(raw) = raw else {
                        if !initialized {
                            return Ok(None);
                        }
                        break;
                    };
                    let Ok(e) = serde_json::from_str::<V>(&raw) else { continue };
                    last = Instant::now();
                    // Server response
                    if e.get("id").is_some() && e.get("method").is_none() {
                        let rid = e["id"].as_i64().unwrap_or(0);
                        if rid == 1 {
                            if !e["error"].is_null() {
                                return Ok(None);
                            }
                            initialized = true;
                            if trying_resume {
                                wire(&mut input, json!({"jsonrpc":"2.0","id":2,"method":"session/resume","params":{"sessionId":t.session,"cwd":cwd,"mcpServers":[]}}))?;
                            } else {
                                wire(&mut input, json!({"jsonrpc":"2.0","id":2,"method":"session/new","params":{"cwd":cwd,"mcpServers":[]}}))?;
                            }
                            continue;
                        }
                        if rid == 2 {
                            if !e["error"].is_null() {
                                if trying_resume {
                                    trying_resume = false;
                                    use_fallback_prompt = true;
                                    wire(&mut input, json!({"jsonrpc":"2.0","id":2,"method":"session/new","params":{"cwd":cwd,"mcpServers":[]}}))?;
                                    continue;
                                }
                                bail!("Antigravity ACP 创建会话失败: {}", text_of(&e["error"]));
                            }
                            sid = st(&e["result"], "sessionId").to_owned();
                            if sid.is_empty() {
                                return Ok(None);
                            }
                            emit_ev(mid_box, tx, "session", json!(sid));
                            if !model.is_empty() {
                                req_seq += 1;
                                let _ = wire(&mut input, json!({"jsonrpc":"2.0","id":req_seq,"method":"session/set_model","params":{"sessionId":sid,"modelId":model}}));
                            }
                            if !effort.is_empty() {
                                req_seq += 1;
                                let _ = wire(&mut input, json!({"jsonrpc":"2.0","id":req_seq,"method":"session/set_config_option","params":{"sessionId":sid,"configId":"thought_level","value":effort}}));
                            }
                            let mode_val = match perm {
                                "accept_edit" => "accept-edits",
                                "plan" => "plan",
                                "default" => "default",
                                _ => "auto",
                            };
                            req_seq += 1;
                            let _ = wire(&mut input, json!({"jsonrpc":"2.0","id":req_seq,"method":"session/set_config_option","params":{"sessionId":sid,"configId":"mode","value":mode_val}}));
                            // Send prompt
                            req_seq += 1;
                            active_prompt_id = req_seq;
                            let ptxt = if use_fallback_prompt && !t.fallback_prompt.is_empty() {
                                &t.fallback_prompt
                            } else {
                                &t.prompt
                            };
                            let blocks = acp_prompt_blocks(ptxt, &t.files);
                            wire(&mut input, json!({"jsonrpc":"2.0","id":active_prompt_id,"method":"session/prompt","params":{"sessionId":sid,"prompt":blocks}}))?;
                            emit_ev(mid_box, tx, "ready", json!(true));
                            continue;
                        }
                        if superseded_ids.remove(&rid) {
                            if let Some(tot) = e["result"]["usage"]["totalTokens"].as_i64()
                                .or_else(|| e["result"]["usage"]["total_tokens"].as_i64())
                                && tot > 0
                            {
                                tokens_meta = format!(" · {tot} tok");
                            }
                            let elapsed = format!("{:.1}s{tokens_meta}", turn_started.elapsed().as_secs_f32());
                            let next_mid = id();
                            emit_ev(mid_box, tx, "turn_split", json!({"next_mid": next_mid, "session": sid, "meta": elapsed}));
                            *mid_box.lock().unwrap() = next_mid;
                            answer.clear();
                            last_intermediate.clear();
                            tokens_meta.clear();
                            turn_started = Instant::now();
                            continue;
                        }
                        if rid == active_prompt_id {
                            if let Some(tot) = e["result"]["usage"]["totalTokens"].as_i64()
                                .or_else(|| e["result"]["usage"]["total_tokens"].as_i64())
                                && tot > 0
                            {
                                tokens_meta = format!(" · {tot} tok");
                            }
                            if !e["error"].is_null() {
                                if superseded_ids.is_empty() {
                                    bail!("{}", text_of(&e["error"]));
                                }
                            }
                            if !superseded_ids.is_empty() {
                                // `agy acp` acknowledged the injected steer RPC early while the
                                // running prompt is still executing; keep the session alive until
                                // the remaining in-flight prompt finishes!
                                if let Some(&next_id) = superseded_ids.iter().max() {
                                    superseded_ids.remove(&next_id);
                                    active_prompt_id = next_id;
                                }
                                continue;
                            }
                            let _ = wire(&mut input, json!({"jsonrpc":"2.0","id":req_seq + 1,"method":"session/close","params":{"sessionId":sid}}));
                            break;
                        }
                        continue;
                    }
                    // Server request
                    if e.get("id").is_some() && e.get("method").is_some() {
                        demote_intermediate(&mut answer, &mut last_intermediate, &mut note_seq, mid_box, tx);
                        let method = st(&e, "method");
                        let p = &e["params"];
                        if method == "session/request_permission" {
                            let opts = p["options"].as_array().cloned().unwrap_or_default();
                            if perm == "full_auto" {
                                let chosen = opts.iter().find(|o| st(o, "kind").to_lowercase().contains("allow")).and_then(|o| o["optionId"].as_str());
                                let res = match chosen {
                                    Some(id) => json!({"outcome":{"outcome":"selected","optionId":id}}),
                                    None => json!({"outcome":{"outcome":"cancelled"}}),
                                };
                                wire(&mut input, json!({"jsonrpc":"2.0","id":e["id"],"result":res}))?;
                                continue;
                            }
                            let tc = &p["toolCall"];
                            let tname = if !st(tc, "name").is_empty() { st(tc, "name") } else { st(tc, "title") };
                            let args = if tc["args"].is_object() { &tc["args"] } else { &tc["rawInput"] };
                            let (summary, detail) = timeline::format_tool_step(tname, args, st(tc, "title"));
                            let dlg_opts: Vec<V> = opts.iter().filter_map(|o| {
                                let oid = st(o, "optionId");
                                if oid.is_empty() { return None; }
                                let kl = st(o, "kind").to_lowercase();
                                let kind = if kl.contains("always") || kl.contains("session") { "allow_session" }
                                    else if kl.contains("allow") { "allow" }
                                    else if kl.contains("reject") || kl.contains("deny") { "deny" }
                                    else { "allow" };
                                Some(json!({"id":oid,"kind":kind,"label":if !st(o,"name").is_empty(){st(o,"name")}else{oid},"description":st(o,"description")}))
                            }).collect();
                            let req_id = format!("agy_p_{}", e["id"]);
                            pending.insert(req_id.clone(), e.clone());
                            emit_ev(mid_box, tx, "request", json!({
                                "id": req_id,
                                "kind": "approval",
                                "title": "Antigravity 执行权限确认",
                                "tool_name": tname,
                                "summary": summary,
                                "detail": detail,
                                "options": dlg_opts,
                            }));
                        } else if matches!(method, "session/request_user_input" | "elicitation/create") {
                            let req_id = format!("agy_q_{}", e["id"]);
                            let qs = if p["questions"].is_array() {
                                p["questions"].clone()
                            } else if let Some(props) = p["requestedSchema"]["properties"].as_object() {
                                let mut arr = Vec::new();
                                for (fname, fdef) in props {
                                    if fname.ends_with("_other") && props.contains_key(&fname[..fname.len() - 6]) {
                                        continue;
                                    }
                                    let qtitle = if !st(fdef, "title").is_empty() { st(fdef, "title") } else { fname.as_str() };
                                    let multi = st(fdef, "type") == "array";
                                    let mut opts = Vec::new();
                                    let src = if multi && fdef["items"].is_object() { &fdef["items"] } else { fdef };
                                    for key_c in ["oneOf", "anyOf"] {
                                        for item in src[key_c].as_array().into_iter().flatten() {
                                            let lbl = if !st(item, "title").is_empty() { st(item, "title") } else { st(item, "const") };
                                            if !lbl.is_empty() {
                                                opts.push(json!({"label":lbl,"description":st(item,"description")}));
                                            }
                                        }
                                    }
                                    if opts.is_empty() {
                                        for ev_v in src["enum"].as_array().into_iter().flatten() {
                                            if let Some(s) = ev_v.as_str() {
                                                opts.push(json!({"label":s,"description":""}));
                                            }
                                        }
                                    }
                                    arr.push(json!({"id":fname,"header":qtitle,"question":qtitle,"options":opts,"multi_select":multi,"allow_other":true}));
                                }
                                V::Array(arr)
                            } else {
                                json!([{"id":"answer","header":"Antigravity 询问","question":st(p,"message"),"options":[],"allow_other":true}])
                            };
                            pending.insert(req_id.clone(), e.clone());
                            emit_ev(mid_box, tx, "request", json!({
                                "id": req_id,
                                "kind": "question",
                                "title": "Antigravity 需要你的回答",
                                "tool_name": "ask_question",
                                "questions": qs,
                            }));
                        } else {
                            wire(&mut input, json!({"jsonrpc":"2.0","id":e["id"],"error":{"code":-32601,"message":"unsupported"}}))?;
                        }
                        continue;
                    }
                    // Notification
                    if st(&e, "method") == "session/update" {
                        let upd = &e["params"]["update"];
                        match st(upd, "sessionUpdate") {
                            "agent_message_chunk" => {
                                let d = st(&upd["content"], "text");
                                if !d.is_empty() {
                                    emit_ev(mid_box, tx, "step", json!({"op":"thinking_done","id":"agy_th"}));
                                    answer.push_str(d);
                                    emit_ev(mid_box, tx, "delta", json!(d));
                                }
                            }
                            "agent_thought_chunk" => {
                                let d = if !st(&upd["content"], "text").is_empty() {
                                    st(&upd["content"], "text")
                                } else {
                                    st(upd, "text")
                                };
                                if !d.is_empty() {
                                    demote_intermediate(&mut answer, &mut last_intermediate, &mut note_seq, mid_box, tx);
                                    emit_ev(mid_box, tx, "step", json!({"op":"thinking_delta","id":"agy_th","delta":d}));
                                }
                            }
                            "tool_call" | "tool_call_update" => {
                                demote_intermediate(&mut answer, &mut last_intermediate, &mut note_seq, mid_box, tx);
                                emit_ev(mid_box, tx, "step", json!({"op":"thinking_done","id":"agy_th"}));
                                let tcid = if !st(upd, "toolCallId").is_empty() { st(upd, "toolCallId") } else { st(upd, "name") };
                                let tname = if !st(upd, "name").is_empty() { st(upd, "name") } else { st(upd, "title") };
                                let args = if upd["args"].is_object() { &upd["args"] } else { &upd["rawInput"] };
                                let (title, detail) = timeline::format_tool_step(tname, args, st(upd, "title"));
                                let img_path = timeline::detect_step_image(tname, args, &detail).unwrap_or_default();
                                let st_low = st(upd, "status").to_lowercase();
                                let terminal = matches!(st_low.as_str(), "completed" | "failed" | "cancelled" | "canceled" | "error");
                                if st(upd, "sessionUpdate") == "tool_call" {
                                    active_tools += 1;
                                    emit_ev(mid_box, tx, "step", json!({"op":"tool_start","id":tcid,"name":tname,"title":title,"detail":detail,"image_path":img_path}));
                                }
                                if terminal {
                                    active_tools = active_tools.saturating_sub(1);
                                    let status = if matches!(st_low.as_str(), "failed" | "error") { "error" }
                                        else if matches!(st_low.as_str(), "cancelled" | "canceled") { "denied" }
                                        else { "done" };
                                    let out = text_of(if status == "error" { &upd["error"] } else { &upd["rawOutput"] });
                                    emit_ev(mid_box, tx, "step", json!({"op":"tool_update","id":tcid,"name":tname,"title":title,"detail":detail,"image_path":img_path,"status":status,"output":out.chars().take(12000).collect::<String>()}));
                                }
                            }
                            "session_info_update" => {
                                let title = st(upd, "title");
                                if !title.is_empty() {
                                    emit_ev(mid_box, tx, "title", json!(title));
                                }
                            }
                            _ => {}
                        }
                    }
                }
            }
        }
        if !initialized {
            return Ok(None);
        }
        // Fallback: if the agent ran a silent trailing tool after writing its final summary
        // and emitted no subsequent text, restore the last moved summary so the bubble isn't empty.
        if answer.trim().is_empty() && !last_intermediate.trim().is_empty() {
            answer = last_intermediate;
            emit_ev(mid_box, tx, "replace", json!(answer));
        }
        let elapsed = format!("{:.1}s{tokens_meta}", turn_started.elapsed().as_secs_f32());
        emit_ev(mid_box, tx, "meta", json!(elapsed));
        if answer.trim().is_empty() && had_steered {
            emit_ev(mid_box, tx, "delta", json!("（实时插话指令已并入上一轮处理完成）"));
            return Ok(Some(()));
        }
        ensure!(
            !answer.trim().is_empty(),
            "未收到有效回复。{}",
            errrx.recv_timeout(Duration::from_millis(250)).unwrap_or_default()
        );
        Ok(Some(()))
    })();

    drop(input);
    kill_tree(&mut child);
    outcome
}

fn drive_antigravity_legacy(
    t: &Turn,
    rx: &Receiver<Control>,
    tx: &Sender<Event>,
    mid_box: &Arc<std::sync::Mutex<String>>,
    started: Instant,
) -> Result<()> {
    let model = effective_model(t);
    let effort = st(&t.employee, "reasoning_effort");
    let perm = effective_perm(t);
    let cwd = st(&t.project, "workdir");
    let extras = valid_extra_dirs(t);

    let mut c = cli("antigravity", &t.cfg)?;
    c.args([
        "-p",
        "请阅读标准输入中的对话和需求并回复。",
        "--output-format",
        "stream-json",
    ]);
    if !t.session.is_empty() {
        c.args(["--conversation", &t.session]);
    }
    match perm {
        "full_auto" => {
            c.arg("--dangerously-skip-permissions");
        }
        "accept_edit" => {
            c.args(["--mode", "accept-edits"]);
        }
        "plan" => {
            c.args(["--mode", "plan"]);
        }
        _ => {}
    }
    if !model.is_empty() {
        c.args(["--model", model]);
    }
    if !effort.is_empty() {
        c.args(["--effort", effort]);
    }
    let proj_bind = st(&t.project["external_bindings"], "antigravity");
    if !proj_bind.is_empty() {
        c.args(["--project", proj_bind]);
    }
    for d in &extras {
        c.args(["--add-dir", d]);
    }
    c.current_dir(cwd)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    let mut child = c.spawn().context("antigravity 启动失败")?;
    let mut input = child.stdin.take().unwrap();
    let (events, errrx) =
        spawn_pipe_readers(child.stdout.take().unwrap(), child.stderr.take().unwrap());

    let res = (|| -> Result<()> {
        writeln!(input, "{}", t.prompt)?;
        drop(input);
        let mut answer = String::new();
        let mut last_intermediate = String::new();
        let mut note_seq: usize = 0;
        let mut last = Instant::now();
        let timeout = t.cfg["timeout_seconds"].as_u64().unwrap_or(0);
        let ticker = tick(Duration::from_secs(1));
        let demote_legacy = |answer: &mut String,
                             last_intermediate: &mut String,
                             note_seq: &mut usize,
                             mid_box: &Arc<std::sync::Mutex<String>>,
                             tx: &Sender<Event>| {
            let trimmed = answer.trim().to_owned();
            if trimmed.is_empty() {
                return;
            }
            *note_seq += 1;
            let first_line: String = trimmed
                .lines()
                .map(str::trim)
                .find(|l| !l.is_empty())
                .unwrap_or("")
                .chars()
                .take(56)
                .collect();
            emit_ev(
                mid_box,
                tx,
                "step",
                json!({
                    "op": "tool_update",
                    "id": format!("agy_note_{}", *note_seq),
                    "name": "progress",
                    "title": format!("阶段进展：{first_line}"),
                    "detail": trimmed,
                    "status": "done",
                }),
            );
            *last_intermediate = trimmed;
            answer.clear();
            emit_ev(mid_box, tx, "replace", json!(""));
        };
        loop {
            crossbeam_channel::select! {
                recv(ticker) -> _ => {
                    if timeout > 0 && last.elapsed().as_secs() > timeout.max(15) {
                        bail!("等待 Antigravity 回复超时");
                    }
                }
                recv(rx) -> ctrl => match ctrl {
                    Err(_) | Ok(Control::Stop) => bail!("已停止"),
                    _ => {}
                },
                recv(events) -> raw => {
                    let Ok(raw) = raw else { break };
                    let Ok(e) = serde_json::from_str::<V>(&raw) else { continue };
                    last = Instant::now();
                    for k in ["conversation_id", "session_id"] {
                        if let Some(s) = e[k].as_str() && !s.is_empty() {
                            emit_ev(mid_box, tx, "session", json!(s));
                        }
                    }
                    if e["event"] == "step_update" {
                        let su = &e["step_update"];
                        if let Some(s) = su["conversation_id"].as_str() && !s.is_empty() {
                            emit_ev(mid_box, tx, "session", json!(s));
                        }
                        match st(su, "step_type") {
                            "agent_response" => {
                                let d = st(su, "text_delta");
                                if !d.is_empty() {
                                    answer.push_str(d);
                                    emit_ev(mid_box, tx, "delta", json!(d));
                                }
                            }
                            "thought" => {
                                let d = st(su, "thought_delta");
                                if !d.is_empty() {
                                    demote_legacy(&mut answer, &mut last_intermediate, &mut note_seq, mid_box, tx);
                                    emit_ev(mid_box, tx, "step", json!({"op":"thinking_delta","id":"agy_th","delta":d}));
                                }
                            }
                            other if !other.is_empty() => {
                                demote_legacy(&mut answer, &mut last_intermediate, &mut note_seq, mid_box, tx);
                                emit_ev(mid_box, tx, "step", json!({"op":"tool_update","id":other,"name":other,"title":other,"status":"done"}));
                            }
                            _ => {}
                        }
                    } else if e["event"] == "result" {
                        let r = &e["result"];
                        if let Some(s) = r["conversation_id"].as_str() && !s.is_empty() {
                            emit_ev(mid_box, tx, "session", json!(s));
                        }
                        if answer.is_empty() {
                            let txt = text_of(r);
                            if !txt.is_empty() {
                                answer.push_str(&txt);
                                emit_ev(mid_box, tx, "delta", json!(txt));
                            }
                        }
                    }
                }
            }
        }
        if answer.trim().is_empty() && !last_intermediate.trim().is_empty() {
            answer = last_intermediate;
            emit_ev(mid_box, tx, "replace", json!(answer));
        }
        emit_ev(
            mid_box,
            tx,
            "meta",
            json!(format!("{:.1}s", started.elapsed().as_secs_f32())),
        );
        ensure!(
            !answer.trim().is_empty(),
            "未收到有效回复。{}",
            errrx.recv_timeout(Duration::from_millis(250)).unwrap_or_default()
        );
        Ok(())
    })();
    kill_tree(&mut child);
    res
}

// =========================================================================
// 4. DeepSeek Harness (`dsh` + local Cordis HTTP question/approval bridge)
// =========================================================================

fn start_dsh_bridge(
    token: String,
    mid_box: Arc<std::sync::Mutex<String>>,
    tx: Sender<Event>,
    answer_rx: Receiver<(String, V)>,
    stop_flag: Arc<AtomicBool>,
) -> Option<String> {
    let listener = TcpListener::bind("127.0.0.1:0").ok()?;
    let port = listener.local_addr().ok()?.port();
    let _ = listener.set_nonblocking(true);
    let url = format!("http://127.0.0.1:{port}/hook");
    thread::spawn(move || {
        while !stop_flag.load(Ordering::Acquire) {
            match listener.accept() {
                Ok((mut stream, _)) => {
                    let _ = stream.set_nonblocking(false);
                    let _ = stream.set_read_timeout(Some(Duration::from_secs(10)));
                    let mut buf = Vec::new();
                    let mut tmp = [0u8; 4096];
                    let mut content_len = 0usize;
                    let mut hdr_end = None;
                    while buf.len() < 512 * 1024 {
                        let Ok(n) = stream.read(&mut tmp) else { break };
                        if n == 0 { break; }
                        buf.extend_from_slice(&tmp[..n]);
                        if hdr_end.is_none()
                            && let Some(pos) = buf.windows(4).position(|w| w == b"\r\n\r\n")
                        {
                            hdr_end = Some(pos + 4);
                            let hdr = String::from_utf8_lossy(&buf[..pos]);
                            for line in hdr.lines() {
                                if let Some((k, v)) = line.split_once(':')
                                    && k.eq_ignore_ascii_case("content-length")
                                {
                                    content_len = v.trim().parse().unwrap_or(0);
                                }
                            }
                        }
                        if let Some(he) = hdr_end
                            && buf.len() >= he + content_len
                        {
                            break;
                        }
                    }
                    let body = hdr_end
                        .map(|he| &buf[he..buf.len().min(he + content_len)])
                        .unwrap_or(&[]);
                    let req_json: V = serde_json::from_slice(body).unwrap_or(json!({}));
                    let req_id = format!("dsh_{}", id());
                    let qs = req_json["questions"].clone();
                    emit_ev(
                        &mid_box,
                        &tx,
                        "request",
                        json!({
                            "id": req_id,
                            "kind": "question",
                            "title": "DeepSeek 需要你的确认",
                            "tool_name": "DeepSeek",
                            "questions": qs,
                        }),
                    );
                    let mut reply_body = json!({"cancelled": true});
                    while !stop_flag.load(Ordering::Acquire) {
                        if let Ok((aid, ans)) = answer_rx.recv_timeout(Duration::from_millis(250))
                            && aid == req_id
                        {
                            if flag(&ans, "cancelled") {
                                reply_body = json!({"cancelled": true});
                            } else {
                                let mut arr = Vec::new();
                                if let Some(obj) = ans["answers"].as_object() {
                                    for (k, v) in obj {
                                        arr.push(json!({"id": k, "selected": v}));
                                    }
                                }
                                reply_body = json!({"answers": arr});
                            }
                            break;
                        }
                    }
                    let bytes = reply_body.to_string().into_bytes();
                    let resp = format!(
                        "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                        bytes.len()
                    );
                    let _ = stream.write_all(resp.as_bytes());
                    let _ = stream.write_all(&bytes);
                    let _ = stream.flush();
                    let _ = &token;
                }
                Err(ref e) if e.kind() == std::io::ErrorKind::WouldBlock => {
                    thread::sleep(Duration::from_millis(80));
                }
                Err(_) => break,
            }
        }
    });
    Some(url)
}

fn drive_deepseek(
    t: &Turn,
    rx: &Receiver<Control>,
    tx: &Sender<Event>,
    mid_box: &Arc<std::sync::Mutex<String>>,
    started: Instant,
) -> Result<()> {
    let cfg = &t.cfg["engines"]["deepseek"];
    let (def_m, def_e) = crate::tools::read_dsh_patch_defaults();
    let model = {
        let m = effective_model(t);
        if m.is_empty() { def_m.as_str() } else { m }
    };
    let effort = {
        let e = st(&t.employee, "reasoning_effort");
        if e.is_empty() { def_e.as_str() } else { e }
    };
    let perm = effective_perm(t);
    let cwd = st(&t.project, "workdir");
    let extras = valid_extra_dirs(t);

    let bridge_file = t.home.join("dsh_bridge.mjs");
    let _ = fs::write(&bridge_file, DSH_BRIDGE_MJS);
    let bridge_stop = Arc::new(AtomicBool::new(false));
    let (ans_tx, ans_rx) = crossbeam_channel::bounded::<(String, V)>(8);
    let bridge_token = id();
    let bridge_url = if perm != "full_auto" {
        start_dsh_bridge(
            bridge_token.clone(),
            mid_box.clone(),
            tx.clone(),
            ans_rx,
            bridge_stop.clone(),
        )
    } else {
        None
    };

    let patch_file = t.home.join(format!("engine-{}.yml", id()));
    let mut spec = String::from("- id: credentials\n  disabled: false\n");
    if !model.is_empty() {
        spec.push_str("- id: agent-default-model\n  config:\n");
        spec.push_str(&format!(
            "    provider: deepseek-official\n    model: {}\n",
            json!(model)
        ));
        if !effort.is_empty() && matches!(effort, "off" | "low" | "high" | "max") {
            spec.push_str(&format!("    reasoningEffort: {}\n", json!(effort)));
        }
    }
    if let Some(ref url) = bridge_url {
        spec.push_str(&format!(
            "- id: aiteam-question-bridge\n  module: {}\n  config:\n    hookUrl: {}\n    hookToken: {}\n",
            json!(bridge_file.to_string_lossy().replace('\\', "/")),
            json!(url),
            json!(bridge_token)
        ));
    }
    fs::write(&patch_file, spec)?;
    let _patch_guard = TempFile(patch_file.clone());

    let mut c = cli("deepseek", &t.cfg)?;
    c.args(["--profile", "headless", "--patch"])
        .arg(&patch_file)
        .args([
            "--permission-mode",
            match perm {
                "plan" => "read-only",
                "full_auto" => "danger-full-access",
                _ => "workspace-write",
            },
            "--approval-policy",
            if perm == "full_auto" { "never" } else { "ask" },
            "--json",
        ]);
    if !t.session.is_empty() {
        c.args(["--session-id", &t.session]);
    }
    for d in &extras {
        c.args(["--add-dir", d]);
    }
    c.arg("-");
    let has_local_creds = home().join(".dsh/.credentials.yaml").is_file();
    if !has_local_creds && !st(cfg, "api_key").is_empty() {
        c.env("DEEPSEEK_API_KEY", st(cfg, "api_key"));
    }
    if let Some(ref url) = bridge_url {
        c.env("AITEAM_DSH_HOOK_URL", url)
            .env("AITEAM_DSH_HOOK_TOKEN", &bridge_token);
    }
    c.current_dir(cwd)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());

    let mut child = c.spawn().context("deepseek 启动失败")?;
    let mut input = child.stdin.take().unwrap();
    let (events, errrx) =
        spawn_pipe_readers(child.stdout.take().unwrap(), child.stderr.take().unwrap());

    let res = (|| -> Result<()> {
        writeln!(input, "{}", t.prompt)?;
        drop(input);
        let mut answer = String::new();
        let mut last = Instant::now();
        let timeout = t.cfg["timeout_seconds"].as_u64().unwrap_or(0);
        let ticker = tick(Duration::from_secs(1));

        loop {
            crossbeam_channel::select! {
                recv(ticker) -> _ => {
                    if timeout > 0 && last.elapsed().as_secs() > timeout.max(15) {
                        bail!("等待 DeepSeek 回复超时");
                    }
                }
                recv(rx) -> ctrl => match ctrl {
                    Err(_) | Ok(Control::Stop) => bail!("已停止"),
                    Ok(Control::Answer(v)) => {
                        let aid = st(&v, "interaction_id").to_owned();
                        let _ = ans_tx.try_send((aid, v));
                    }
                    _ => {}
                },
                recv(events) -> raw => {
                    let Ok(raw) = raw else { break };
                    let Ok(e) = serde_json::from_str::<V>(&raw) else { continue };
                    last = Instant::now();
                    for k in ["sessionId", "session_id"] {
                        if let Some(s) = e[k].as_str() && !s.is_empty() {
                            emit_ev(mid_box, tx, "session", json!(s));
                        }
                    }
                    match st(&e, "type") {
                        "thinking" => {
                            let th = st(&e, "text");
                            if !th.is_empty() {
                                emit_ev(mid_box, tx, "step", json!({"op":"thinking_delta","id":"dsh_th","delta":th}));
                            }
                        }
                        "tool_call" => {
                            emit_ev(mid_box, tx, "step", json!({"op":"thinking_done","id":"dsh_th"}));
                            let tname = if !st(&e, "tool").is_empty() { st(&e, "tool") } else { st(&e, "name") };
                            let (title, detail) = timeline::format_tool_step(tname, &e["input"], "");
                            let img_path = timeline::detect_step_image(tname, &e["input"], &detail).unwrap_or_default();
                            emit_ev(mid_box, tx, "step", json!({"op":"tool_start","id":st(&e,"callId"),"name":tname,"title":title,"detail":detail,"image_path":img_path}));
                        }
                        "tool_result" => {
                            let out = text_of(&e["output"]);
                            let err = flag(&e, "isError") || !st(&e, "error").is_empty();
                            emit_ev(mid_box, tx, "step", json!({"op":"tool_update","id":st(&e,"callId"),"status":if err{"error"}else{"done"},"output":out.chars().take(600).collect::<String>()}));
                        }
                        "text" => {
                            emit_ev(mid_box, tx, "step", json!({"op":"thinking_done","id":"dsh_th"}));
                            let txt = st(&e, "text");
                            if !txt.is_empty() {
                                if !answer.is_empty() && !answer.ends_with('\n') {
                                    answer.push_str("\n\n");
                                    emit_ev(mid_box, tx, "delta", json!("\n\n"));
                                }
                                answer.push_str(txt);
                                emit_ev(mid_box, tx, "delta", json!(txt));
                            }
                        }
                        "final" => {
                            let fin = st(&e, "text");
                            if !fin.is_empty() && fin.len() > answer.len() {
                                answer = fin.to_owned();
                                emit_ev(mid_box, tx, "replace", json!(answer));
                            }
                            if let Some(reason) = e["reason"].as_str()
                                && reason.to_lowercase().contains("error")
                                && answer.is_empty()
                            {
                                bail!("DeepSeek 执行失败: {reason}");
                            }
                        }
                        "status" => {
                            if st(&e, "code") == "MISSING_CREDENTIAL" {
                                bail!("DeepSeek 缺少凭据，请在 DeepSeek Harness 中登录或在员工配置中填写 API Key");
                            }
                        }
                        "error" => bail!("{}", text_of(&e["error"])),
                        _ => {}
                    }
                }
            }
        }
        emit_ev(
            mid_box,
            tx,
            "meta",
            json!(format!("{:.1}s", started.elapsed().as_secs_f32())),
        );
        ensure!(
            !answer.trim().is_empty(),
            "未收到有效回复。{}",
            errrx.recv_timeout(Duration::from_millis(250)).unwrap_or_default()
        );
        Ok(())
    })();

    bridge_stop.store(true, Ordering::Release);
    kill_tree(&mut child);
    res
}

// =========================================================================
// 5. Custom CLI Engine
// =========================================================================

fn drive_custom(
    t: &Turn,
    rx: &Receiver<Control>,
    tx: &Sender<Event>,
    mid_box: &Arc<std::sync::Mutex<String>>,
    started: Instant,
) -> Result<()> {
    let cwd = st(&t.project, "workdir");
    let model = effective_model(t);
    let tmpl = if !st(&t.employee, "extra_args").trim().is_empty() {
        st(&t.employee, "extra_args")
    } else {
        st(&t.cfg["engines"]["custom"], "custom_template")
    };
    let mut c = cli("custom", &t.cfg)?;
    let mut used_prompt_arg = false;
    for tok in split_args(tmpl) {
        if tok.contains("{prompt}") {
            used_prompt_arg = true;
        }
        let expanded = tok
            .replace("{prompt}", &t.prompt)
            .replace("{cwd}", cwd)
            .replace("{model}", model);
        c.arg(expanded);
    }
    c.current_dir(cwd)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    let mut child = c.spawn().context("自定义 CLI 启动失败")?;
    if let Some(mut stdin) = child.stdin.take() {
        if !used_prompt_arg {
            let _ = writeln!(stdin, "{}", t.prompt);
        }
    }
    let (events, errrx) =
        spawn_pipe_readers(child.stdout.take().unwrap(), child.stderr.take().unwrap());
    let res = (|| -> Result<()> {
        let mut answer = String::new();
        let mut last = Instant::now();
        let timeout = t.cfg["timeout_seconds"].as_u64().unwrap_or(0);
        let ticker = tick(Duration::from_secs(1));
        loop {
            crossbeam_channel::select! {
                recv(ticker) -> _ => {
                    if timeout > 0 && last.elapsed().as_secs() > timeout.max(15) {
                        bail!("自定义 CLI 响应超时");
                    }
                }
                recv(rx) -> ctrl => match ctrl {
                    Err(_) | Ok(Control::Stop) => bail!("已停止"),
                    _ => {}
                },
                recv(events) -> raw => {
                    let Ok(line) = raw else { break };
                    last = Instant::now();
                    if !answer.is_empty() {
                        answer.push('\n');
                        emit_ev(mid_box, tx, "delta", json!("\n"));
                    }
                    answer.push_str(&line);
                    emit_ev(mid_box, tx, "delta", json!(line));
                }
            }
        }
        emit_ev(
            mid_box,
            tx,
            "meta",
            json!(format!("{:.1}s", started.elapsed().as_secs_f32())),
        );
        ensure!(
            !answer.trim().is_empty(),
            "自定义 CLI 未返回输出。{}",
            errrx.recv_timeout(Duration::from_millis(250)).unwrap_or_default()
        );
        Ok(())
    })();
    kill_tree(&mut child);
    res
}

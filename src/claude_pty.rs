//! Native Windows ConPTY interactive runner for Claude Code (no `-p` print mode).
//! Uses official loopback HTTP hooks + `~/.claude/projects/<slug>/<sid>.jsonl` tailing
//! + bracketed paste for live mid-turn steering and zero orphaned conhost processes.
#![cfg(windows)]

use crate::{
    engines::{self, Control, Turn},
    host::Event,
    storage::*,
    timeline,
};
use anyhow::{Context, Result, bail, ensure};
use crossbeam_channel::{Receiver, Sender, bounded, tick};
use regex::Regex;
use serde_json::{Value as V, json};
use std::{
    collections::{HashMap, HashSet},
    env,
    ffi::OsStr,
    fs::{self, File},
    io::{Read, Seek, SeekFrom, Write},
    net::{TcpListener, TcpStream},
    os::windows::ffi::OsStrExt,
    path::{Path, PathBuf},
    sync::{
        Arc, Mutex, OnceLock,
        atomic::{AtomicBool, Ordering},
    },
    thread,
    time::{Duration, Instant},
};
use windows_sys::Win32::{
    Foundation::{CloseHandle, HANDLE, INVALID_HANDLE_VALUE, STILL_ACTIVE},
    Security::SECURITY_ATTRIBUTES,
    Storage::FileSystem::{ReadFile, WriteFile},
    System::{
        Console::{COORD, ClosePseudoConsole, CreatePseudoConsole, HPCON},
        JobObjects::{
            AssignProcessToJobObject, CreateJobObjectW, JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
            JOBOBJECT_EXTENDED_LIMIT_INFORMATION, JobObjectExtendedLimitInformation,
            SetInformationJobObject, TerminateJobObject,
        },
        Pipes::CreatePipe,
        Threading::{
            CREATE_UNICODE_ENVIRONMENT, CreateProcessW, DeleteProcThreadAttributeList,
            EXTENDED_STARTUPINFO_PRESENT, GetExitCodeProcess, InitializeProcThreadAttributeList,
            PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE, PROCESS_INFORMATION, STARTF_USESTDHANDLES,
            STARTUPINFOEXW, TerminateProcess, UpdateProcThreadAttribute,
        },
    },
};

fn to_wide_nul(s: &str) -> Vec<u16> {
    OsStr::new(s).encode_wide().chain(std::iter::once(0)).collect()
}

fn quote_win_arg(arg: &str) -> String {
    if !arg.is_empty() && !arg.chars().any(|c| matches!(c, ' ' | '\t' | '"')) {
        return arg.to_owned();
    }
    let mut out = String::from("\"");
    let mut backslashes = 0usize;
    for c in arg.chars() {
        match c {
            '\\' => backslashes += 1,
            '"' => {
                out.push_str(&"\\".repeat(backslashes * 2 + 1));
                out.push('"');
                backslashes = 0;
            }
            _ => {
                if backslashes > 0 {
                    out.push_str(&"\\".repeat(backslashes));
                    backslashes = 0;
                }
                out.push(c);
            }
        }
    }
    if backslashes > 0 {
        out.push_str(&"\\".repeat(backslashes * 2));
    }
    out.push('"');
    out
}

fn build_cmdline(exe: &Path, args: &[String]) -> String {
    let ext = exe
        .extension()
        .and_then(|s| s.to_str())
        .unwrap_or("")
        .to_ascii_lowercase();
    let exe_str = exe.to_string_lossy().to_string();
    let mut parts: Vec<String> = Vec::new();
    if matches!(ext.as_str(), "cmd" | "bat") {
        parts.push("cmd.exe".into());
        parts.push("/c".into());
        parts.push(quote_win_arg(&exe_str));
    } else if ext == "ps1" {
        let sib = exe.with_extension("cmd");
        if sib.is_file() {
            parts.push("cmd.exe".into());
            parts.push("/c".into());
            parts.push(quote_win_arg(&sib.to_string_lossy()));
        } else {
            parts.push("powershell.exe".into());
            parts.push("-NoProfile".into());
            parts.push("-ExecutionPolicy".into());
            parts.push("Bypass".into());
            parts.push("-File".into());
            parts.push(quote_win_arg(&exe_str));
        }
    } else {
        parts.push(quote_win_arg(&exe_str));
    }
    for a in args {
        parts.push(quote_win_arg(a));
    }
    parts.join(" ")
}

fn build_env_block(overrides: &HashMap<String, String>) -> Vec<u16> {
    let mut merged: HashMap<String, (String, String)> = HashMap::new();
    for (k, v) in env::vars() {
        merged.insert(k.to_ascii_uppercase(), (k, v));
    }
    for (k, v) in overrides {
        merged.insert(k.to_ascii_uppercase(), (k.clone(), v.clone()));
    }
    let mut entries: Vec<(String, String)> = merged.into_values().collect();
    entries.sort_by(|a, b| a.0.to_ascii_uppercase().cmp(&b.0.to_ascii_uppercase()));
    let mut block: Vec<u16> = Vec::new();
    for (k, v) in entries {
        let pair = format!("{k}={v}");
        block.extend(OsStr::new(&pair).encode_wide());
        block.push(0);
    }
    block.push(0);
    block
}

struct HandleGuard(HANDLE);
impl Drop for HandleGuard {
    fn drop(&mut self) {
        if !self.0.is_null() && self.0 != INVALID_HANDLE_VALUE {
            unsafe {
                CloseHandle(self.0);
            }
        }
    }
}

struct ConPty {
    hpc: HPCON,
    in_write: HANDLE,
    out_read: HANDLE,
    proc_handle: HANDLE,
    job_handle: HANDLE,
    closed: AtomicBool,
}

unsafe impl Send for ConPty {}
unsafe impl Sync for ConPty {}

impl ConPty {
    fn spawn(
        cmdline: &str,
        cwd: &str,
        env_overrides: &HashMap<String, String>,
        cols: i16,
        rows: i16,
    ) -> Result<Self> {
        unsafe {
            let mut sa = SECURITY_ATTRIBUTES {
                nLength: std::mem::size_of::<SECURITY_ATTRIBUTES>() as u32,
                lpSecurityDescriptor: std::ptr::null_mut(),
                bInheritHandle: 0,
            };
            let mut pty_in_read: HANDLE = std::ptr::null_mut();
            let mut pty_in_write: HANDLE = std::ptr::null_mut();
            let mut pty_out_read: HANDLE = std::ptr::null_mut();
            let mut pty_out_write: HANDLE = std::ptr::null_mut();
            ensure!(
                CreatePipe(&mut pty_in_read, &mut pty_in_write, &mut sa, 0) != 0,
                "CreatePipe(in) 失败"
            );
            let in_r_guard = HandleGuard(pty_in_read);
            let mut in_w_guard = HandleGuard(pty_in_write);
            ensure!(
                CreatePipe(&mut pty_out_read, &mut pty_out_write, &mut sa, 0) != 0,
                "CreatePipe(out) 失败"
            );
            let mut out_r_guard = HandleGuard(pty_out_read);
            let out_w_guard = HandleGuard(pty_out_write);

            let mut hpc: HPCON = 0;
            let hr = CreatePseudoConsole(
                COORD { X: cols, Y: rows },
                in_r_guard.0,
                out_w_guard.0,
                0,
                &mut hpc,
            );
            ensure!(hr == 0 && hpc != 0, "CreatePseudoConsole 失败 (hr=0x{hr:x})");
            // ConPTY duplicates the pipe endpoints internally; close our copies now.
            drop(in_r_guard);
            drop(out_w_guard);

            let mut attr_size: usize = 0;
            InitializeProcThreadAttributeList(std::ptr::null_mut(), 1, 0, &mut attr_size);
            let mut attr_buf = vec![0u8; attr_size.max(64)];
            let attr_list = attr_buf.as_mut_ptr() as _;
            if InitializeProcThreadAttributeList(attr_list, 1, 0, &mut attr_size) == 0 {
                ClosePseudoConsole(hpc);
                bail!("InitializeProcThreadAttributeList 失败");
            }
            if UpdateProcThreadAttribute(
                attr_list,
                0,
                PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE as usize,
                hpc as *const std::ffi::c_void,
                std::mem::size_of::<HPCON>(),
                std::ptr::null_mut(),
                std::ptr::null_mut(),
            ) == 0
            {
                DeleteProcThreadAttributeList(attr_list);
                ClosePseudoConsole(hpc);
                bail!("UpdateProcThreadAttribute 失败");
            }

            let mut si: STARTUPINFOEXW = std::mem::zeroed();
            si.StartupInfo.cb = std::mem::size_of::<STARTUPINFOEXW>() as u32;
            si.StartupInfo.dwFlags = STARTF_USESTDHANDLES;
            si.lpAttributeList = attr_list;

            let mut cmd_w = to_wide_nul(cmdline);
            let cwd_w = to_wide_nul(cwd);
            let mut env_w = build_env_block(env_overrides);
            let mut pi: PROCESS_INFORMATION = std::mem::zeroed();

            let ok = CreateProcessW(
                std::ptr::null(),
                cmd_w.as_mut_ptr(),
                std::ptr::null(),
                std::ptr::null(),
                0,
                EXTENDED_STARTUPINFO_PRESENT | CREATE_UNICODE_ENVIRONMENT,
                env_w.as_mut_ptr() as *const std::ffi::c_void,
                cwd_w.as_ptr(),
                &mut si.StartupInfo,
                &mut pi,
            );
            DeleteProcThreadAttributeList(attr_list);
            if ok == 0 {
                ClosePseudoConsole(hpc);
                bail!("CreateProcessW(ConPTY) 启动失败");
            }
            CloseHandle(pi.hThread);

            // Attach child to a Kill-on-Close Job Object so no orphan node/conhost survives teardown!
            let job = CreateJobObjectW(std::ptr::null(), std::ptr::null());
            if !job.is_null() {
                let mut info: JOBOBJECT_EXTENDED_LIMIT_INFORMATION = std::mem::zeroed();
                info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
                SetInformationJobObject(
                    job,
                    JobObjectExtendedLimitInformation,
                    &info as *const _ as *const std::ffi::c_void,
                    std::mem::size_of::<JOBOBJECT_EXTENDED_LIMIT_INFORMATION>() as u32,
                );
                AssignProcessToJobObject(job, pi.hProcess);
            }

            let in_write = in_w_guard.0;
            in_w_guard.0 = std::ptr::null_mut();
            let out_read = out_r_guard.0;
            out_r_guard.0 = std::ptr::null_mut();

            Ok(Self {
                hpc,
                in_write,
                out_read,
                proc_handle: pi.hProcess,
                job_handle: job,
                closed: AtomicBool::new(false),
            })
        }
    }

    fn is_alive(&self) -> bool {
        if self.closed.load(Ordering::Acquire) || self.proc_handle.is_null() {
            return false;
        }
        let mut code: u32 = 0;
        unsafe { GetExitCodeProcess(self.proc_handle, &mut code) != 0 && code == STILL_ACTIVE as u32 }
    }

    fn write_all(&self, data: &[u8]) -> bool {
        if self.closed.load(Ordering::Acquire) || self.in_write.is_null() {
            return false;
        }
        let mut offset = 0usize;
        while offset < data.len() {
            let mut written: u32 = 0;
            let ok = unsafe {
                WriteFile(
                    self.in_write,
                    data[offset..].as_ptr(),
                    (data.len() - offset).min(4096) as u32,
                    &mut written,
                    std::ptr::null_mut(),
                )
            };
            if ok == 0 || written == 0 {
                return false;
            }
            offset += written as usize;
        }
        true
    }

    fn write_bracketed_paste(&self, text: &str, cancelled: &AtomicBool) -> bool {
        if !self.is_alive() {
            return false;
        }
        let clean = text
            .replace("\r\n", "\n")
            .replace('\r', "\n")
            .replace("\x1b[201~", "");
        if !self.write_all(b"\x1b[200~") {
            return false;
        }
        let bytes = clean.as_bytes();
        let mut i = 0;
        while i < bytes.len() {
            if !self.is_alive() || cancelled.load(Ordering::Acquire) {
                return false;
            }
            let end = (i + 2048).min(bytes.len());
            if !self.write_all(&bytes[i..end]) {
                return false;
            }
            i = end;
            if i < bytes.len() {
                thread::sleep(Duration::from_millis(10));
            }
        }
        if !self.write_all(b"\x1b[201~") {
            return false;
        }
        let settle = if clean.len() > 1500 || clean.contains('\n') {
            280
        } else {
            180
        };
        thread::sleep(Duration::from_millis(settle));
        self.write_all(b"\r")
    }

    fn close_all(&self) {
        if self.closed.swap(true, Ordering::AcqRel) {
            return;
        }
        unsafe {
            if self.hpc != 0 {
                ClosePseudoConsole(self.hpc);
            }
            if !self.job_handle.is_null() {
                TerminateJobObject(self.job_handle, 1);
                CloseHandle(self.job_handle);
            } else if !self.proc_handle.is_null() {
                TerminateProcess(self.proc_handle, 1);
            }
            if !self.in_write.is_null() {
                CloseHandle(self.in_write);
            }
            if !self.out_read.is_null() {
                CloseHandle(self.out_read);
            }
            if !self.proc_handle.is_null() {
                CloseHandle(self.proc_handle);
            }
        }
    }
}

impl Drop for ConPty {
    fn drop(&mut self) {
        self.close_all();
    }
}

fn strip_ansi(s: &str) -> String {
    static RE: OnceLock<Regex> = OnceLock::new();
    let re = RE.get_or_init(|| {
        Regex::new(r"\x1b\[[0-9:;<=>?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[P_^X][^\x1b]*\x1b\\|\x1b[()][A-Z0-9]|\x1b[@-Z\\-_]").unwrap()
    });
    re.replace_all(s, "").into_owned()
}

fn claude_pty_prompt_ready(joined: &str) -> bool {
    if joined.is_empty() {
        return false;
    }
    let tail: String = joined.chars().rev().take(900).collect::<Vec<_>>().into_iter().rev().collect();
    if tail.contains("Enter y/n")
        || tail.contains("Accessing workspace")
        || tail.contains("Yes, I trust this folder")
    {
        return false;
    }
    let lines: Vec<&str> = tail
        .lines()
        .map(str::trim)
        .filter(|l| !l.is_empty())
        .collect();
    if lines.is_empty() {
        return false;
    }
    static PROMPT_RE: OnceLock<Regex> = OnceLock::new();
    let pre = PROMPT_RE.get_or_init(|| Regex::new(r"^[$❯>](?:\s+(?:Try \x22.*|Type a message.*))?$").unwrap());
    for ln in lines.iter().rev().take(3) {
        if pre.is_match(ln) || ln.contains("Try \"") || ln.contains("Type a message") {
            return true;
        }
    }
    let tail4 = lines.iter().rev().take(4).copied().collect::<Vec<_>>().join("\n");
    tail4.contains("? for shortcuts") && (tail.contains('❯') || joined.contains("Claude Code"))
}

fn find_claude_transcript(work_path: &str, sid: &str) -> Option<PathBuf> {
    if sid.is_empty() {
        return None;
    }
    let claude_home = env::var_os("CLAUDE_CONFIG_DIR")
        .map(PathBuf::from)
        .unwrap_or_else(|| engines::home().join(".claude"));
    let proj_root = claude_home.join("projects");
    if !proj_root.is_dir() {
        return None;
    }
    let canon = fs::canonicalize(work_path)
        .map(|p| {
            let s = p.to_string_lossy().to_string();
            s.strip_prefix(r"\\?\").unwrap_or(&s).to_owned()
        })
        .unwrap_or_else(|_| work_path.to_owned());
    let encoded: String = canon
        .chars()
        .map(|c| if c.is_ascii_alphanumeric() { c } else { '-' })
        .collect();
    let cand = proj_root.join(&encoded).join(format!("{sid}.jsonl"));
    if cand.is_file() {
        return Some(cand);
    }
    let fname = format!("{sid}.jsonl");
    for ent in fs::read_dir(&proj_root).ok()?.flatten() {
        let c = ent.path().join(&fname);
        if c.is_file() {
            return Some(c);
        }
    }
    None
}

fn extract_text(v: &V) -> String {
    match v {
        V::String(s) => s.clone(),
        V::Array(arr) => arr
            .iter()
            .filter_map(|b| b["text"].as_str().or_else(|| b["content"].as_str()))
            .collect::<Vec<_>>()
            .join("\n"),
        V::Object(m) => m
            .get("text")
            .or_else(|| m.get("content"))
            .or_else(|| m.get("message"))
            .map(extract_text)
            .unwrap_or_default(),
        _ => String::new(),
    }
}

struct SharedState {
    last_activity: Instant,
    turn_started: Instant,
    transcript_path: Option<PathBuf>,
    tail_offset: u64,
    seen_assistant_blocks: HashSet<String>,
    seen_tool_results: HashSet<String>,
    active_tools: HashSet<String>,
    had_tool: bool,
    collected: String,
    last_stop_message: String,
    last_api_error: String,
    saw_initial_submit: bool,
    saw_initial_activity: bool,
    turn_ended: bool,
    turn_failed: bool,
    steer_sent: usize,
    steer_consumed: usize,
    steer_queue_depth: usize,
    steer_last_at: Instant,
    post_steer_api_started: bool,
    post_steer_reply_seen: bool,
    stop_grace_deadline: Option<Instant>,
    stop_hook_at: Option<Instant>,
    waiting_interaction: usize,
    pty_tail: String,
    pty_last_rx: Instant,
    trust_handled: bool,
    trust_denied: bool,
}

fn emit_ev(mid_box: &Arc<Mutex<String>>, tx: &Sender<Event>, k: &str, v: V) {
    let mid = mid_box.lock().unwrap().clone();
    let _ = tx.send(Event::Update(mid, k.into(), v));
}

fn drain_transcript(
    st_lock: &Arc<Mutex<SharedState>>,
    work_path: &str,
    active_sid: &str,
    mid_box: &Arc<Mutex<String>>,
    tx: &Sender<Event>,
) {
    let (tp_opt, offset) = {
        let mut g = st_lock.lock().unwrap();
        if g.transcript_path.as_ref().is_none_or(|p| !p.is_file()) {
            g.transcript_path = find_claude_transcript(work_path, active_sid);
        }
        (g.transcript_path.clone(), g.tail_offset)
    };
    let Some(tp) = tp_opt else { return };
    let Ok(mut f) = File::open(&tp) else { return };
    let sz = f.metadata().map(|m| m.len()).unwrap_or(0);
    if sz <= offset {
        return;
    }
    if f.seek(SeekFrom::Start(offset)).is_err() {
        return;
    }
    let mut chunk = Vec::new();
    if f.read_to_end(&mut chunk).is_err() || chunk.is_empty() {
        return;
    }
    let Some(nl_idx) = chunk.iter().rposition(|&b| b == b'\n') else {
        return;
    };
    {
        let mut g = st_lock.lock().unwrap();
        g.tail_offset = offset + (nl_idx as u64) + 1;
    }
    let text = String::from_utf8_lossy(&chunk[..=nl_idx]);
    for line in text.lines() {
        let s = line.trim();
        if !s.starts_with('{') {
            continue;
        }
        let Ok(rec) = serde_json::from_str::<V>(s) else {
            continue;
        };
        if flag(&rec, "isSidechain") || flag(&rec, "isMeta") {
            continue;
        }
        let rtype = st(&rec, "type");
        {
            let mut g = st_lock.lock().unwrap();
            g.last_activity = Instant::now();
        }
        match rtype {
            "queue-operation" => {
                let qc = st(&rec, "content").trim_start();
                if qc.starts_with("<task-notification>") {
                    continue;
                }
                let op = st(&rec, "operation").to_ascii_lowercase();
                let reason = st(&rec, "reason").to_ascii_lowercase();
                let mut g = st_lock.lock().unwrap();
                match op.as_str() {
                    "enqueue" => {
                        g.steer_queue_depth += 1;
                        g.stop_grace_deadline = None;
                    }
                    "remove" | "dequeue" => {
                        g.steer_queue_depth = g.steer_queue_depth.saturating_sub(1);
                        if op == "dequeue" || reason == "absorbed_mid_turn" {
                            if g.steer_consumed < g.steer_sent {
                                g.steer_consumed += 1;
                            }
                            g.post_steer_api_started = false;
                            g.post_steer_reply_seen = false;
                            g.stop_grace_deadline = None;
                        }
                    }
                    "popall" => g.steer_queue_depth = 0,
                    _ => {}
                }
            }
            "api-request" => {
                let mut g = st_lock.lock().unwrap();
                g.saw_initial_activity = true;
                if g.steer_sent > 0
                    && g.steer_consumed >= g.steer_sent
                    && g.steer_queue_depth == 0
                    && g.steer_last_at.elapsed().as_millis() >= 50
                {
                    g.post_steer_api_started = true;
                    g.stop_grace_deadline = None;
                }
            }
            "system" if st(&rec, "subtype") == "turn_duration" => {
                let mut g = st_lock.lock().unwrap();
                let failed_no_txt = g.turn_failed && g.collected.is_empty() && !g.last_api_error.is_empty();
                let steered_done = g.steer_sent > 0
                    && g.steer_consumed >= g.steer_sent
                    && g.steer_queue_depth == 0
                    && (g.post_steer_reply_seen || g.post_steer_api_started);
                if failed_no_txt || steered_done {
                    g.stop_grace_deadline = None;
                    g.turn_ended = true;
                    g.stop_hook_at = Some(Instant::now());
                }
            }
            "assistant" => {
                let msg = &rec["message"];
                let Some(content) = msg["content"].as_array() else { continue };
                if flag(&rec, "isApiErrorMessage") {
                    let err_txt = extract_text(&msg["content"]);
                    let mut g = st_lock.lock().unwrap();
                    g.saw_initial_activity = true;
                    g.turn_failed = true;
                    if !err_txt.is_empty() {
                        g.last_api_error = err_txt;
                    }
                    continue;
                }
                if st(msg, "model") == "<synthetic>" {
                    continue;
                }
                let rec_uid = st(&rec, "uuid").to_owned();
                {
                    let mut g = st_lock.lock().unwrap();
                    g.saw_initial_activity = true;
                    if g.steer_sent > 0
                        && g.steer_consumed >= g.steer_sent
                        && g.steer_last_at.elapsed().as_millis() >= 50
                    {
                        g.post_steer_reply_seen = true;
                    }
                }
                for (bi, blk) in content.iter().enumerate() {
                    let btype = st(blk, "type");
                    let bkey = format!("{rec_uid}:{bi}:{btype}");
                    {
                        let mut g = st_lock.lock().unwrap();
                        if !g.seen_assistant_blocks.insert(bkey) {
                            continue;
                        }
                    }
                    match btype {
                        "thinking" => {
                            let th = st(blk, "thinking").trim();
                            if !th.is_empty() {
                                let tid = format!("cc_th_{}_{bi}", if rec_uid.is_empty() { "0" } else { &rec_uid });
                                emit_ev(mid_box, tx, "step", json!({"op":"thinking_delta","id":tid,"delta":th}));
                                emit_ev(mid_box, tx, "step", json!({"op":"thinking_done","id":tid}));
                            }
                        }
                        "tool_use" => {
                            let tid = {
                                let s = st(blk, "id");
                                if s.is_empty() { format!("cc_tool_{rec_uid}_{bi}") } else { s.to_owned() }
                            };
                            let tname = if !st(blk, "name").is_empty() { st(blk, "name") } else { "tool" };
                            let (title, detail) = timeline::format_tool_step(tname, &blk["input"], "");
                            let img_path = timeline::detect_step_image(tname, &blk["input"], &detail).unwrap_or_default();
                            {
                                let mut g = st_lock.lock().unwrap();
                                g.active_tools.insert(tid.clone());
                                g.had_tool = true;
                            }
                            emit_ev(mid_box, tx, "step", json!({"op":"tool_start","id":tid,"name":tname,"title":title,"detail":detail,"image_path":img_path}));
                        }
                        "text" => {
                            let txt_s = st(blk, "text");
                            if !txt_s.is_empty() {
                                let piece = {
                                    let mut g = st_lock.lock().unwrap();
                                    let sep = if !g.collected.is_empty()
                                        && !g.collected.ends_with('\n')
                                        && !txt_s.starts_with('\n')
                                    {
                                        "\n\n"
                                    } else {
                                        ""
                                    };
                                    let p = format!("{sep}{txt_s}");
                                    g.collected.push_str(&p);
                                    p
                                };
                                emit_ev(mid_box, tx, "delta", json!(piece));
                            }
                        }
                        _ => {}
                    }
                }
            }
            "user" => {
                let msg = &rec["message"];
                if let Some(u_str) = msg["content"].as_str() {
                    let s = u_str.trim_start();
                    if !s.is_empty() && !s.starts_with("<command-") && !s.starts_with("<local-command-") {
                        st_lock.lock().unwrap().saw_initial_activity = true;
                    }
                } else if let Some(arr) = msg["content"].as_array() {
                    for blk in arr {
                        if st(blk, "type") != "tool_result" {
                            continue;
                        }
                        let tid = st(blk, "tool_use_id").to_owned();
                        if tid.is_empty() {
                            continue;
                        }
                        {
                            let mut g = st_lock.lock().unwrap();
                            if !g.seen_tool_results.insert(tid.clone()) {
                                continue;
                            }
                            g.active_tools.remove(&tid);
                        }
                        let is_err = flag(blk, "is_error");
                        let out_txt = extract_text(&blk["content"]);
                        emit_ev(mid_box, tx, "step", json!({
                            "op": "tool_update",
                            "id": tid,
                            "status": if is_err { "error" } else { "done" },
                            "output": out_txt.chars().take(12000).collect::<String>(),
                        }));
                    }
                }
            }
            _ => {}
        }
    }
}

fn read_http_post(stream: &mut TcpStream) -> Option<(String, V)> {
    let _ = stream.set_read_timeout(Some(Duration::from_secs(10)));
    let mut buf = Vec::new();
    let mut tmp = [0u8; 4096];
    let mut content_len = 0usize;
    let mut hdr_end = None;
    let mut req_path = String::new();
    while buf.len() < 1024 * 1024 {
        let Ok(n) = stream.read(&mut tmp) else { break };
        if n == 0 {
            break;
        }
        buf.extend_from_slice(&tmp[..n]);
        if hdr_end.is_none()
            && let Some(pos) = buf.windows(4).position(|w| w == b"\r\n\r\n")
        {
            hdr_end = Some(pos + 4);
            let hdr = String::from_utf8_lossy(&buf[..pos]);
            if let Some(first) = hdr.lines().next() {
                req_path = first.split_whitespace().nth(1).unwrap_or("").to_owned();
            }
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
    let json_val = serde_json::from_slice(body).unwrap_or_else(|_| json!({}));
    Some((req_path, json_val))
}

fn write_http_json(stream: &mut TcpStream, status: u16, body: &V) {
    let bytes = body.to_string().into_bytes();
    let reason = if status == 200 { "OK" } else { "Forbidden" };
    let hdr = format!(
        "HTTP/1.1 {status} {reason}\r\nContent-Type: application/json; charset=utf-8\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
        bytes.len()
    );
    let _ = stream.write_all(hdr.as_bytes());
    let _ = stream.write_all(&bytes);
    let _ = stream.flush();
}

/// Run Claude Code in genuine Windows ConPTY interactive mode (higher quota allowance than `-p`).
/// Returns `Ok(None)` ONLY if ConPTY itself cannot be created (caller falls back to stream-json).
pub fn run_interactive(
    t: &Turn,
    rx: &Receiver<Control>,
    tx: &Sender<Event>,
    mid_box: &Arc<Mutex<String>>,
    started: Instant,
    model: &str,
    effort: &str,
    perm: &str,
    extras: &[String],
) -> Result<Option<()>> {
    let cwd = st(&t.project, "workdir").to_owned();
    let exe = engines::find("claude", &t.cfg)?;

    let run_once = |resume_sid: &str, prompt_text: &str| -> Result<Option<()>> {
        let resuming = !resume_sid.is_empty();
        let active_sid = if resuming {
            resume_sid.to_owned()
        } else {
            uuid::Uuid::new_v4().to_string()
        };
        let initial_tp = find_claude_transcript(&cwd, &active_sid);
        let initial_off = if resuming {
            initial_tp
                .as_ref()
                .and_then(|p| p.metadata().ok())
                .map(|m| m.len())
                .unwrap_or(0)
        } else {
            0
        };

        let st_lock = Arc::new(Mutex::new(SharedState {
            last_activity: Instant::now(),
            turn_started: started,
            transcript_path: initial_tp,
            tail_offset: initial_off,
            seen_assistant_blocks: HashSet::new(),
            seen_tool_results: HashSet::new(),
            active_tools: HashSet::new(),
            had_tool: false,
            collected: String::new(),
            last_stop_message: String::new(),
            last_api_error: String::new(),
            saw_initial_submit: false,
            saw_initial_activity: false,
            turn_ended: false,
            turn_failed: false,
            steer_sent: 0,
            steer_consumed: 0,
            steer_queue_depth: 0,
            steer_last_at: Instant::now(),
            post_steer_api_started: false,
            post_steer_reply_seen: false,
            stop_grace_deadline: None,
            stop_hook_at: None,
            waiting_interaction: 0,
            pty_tail: String::new(),
            pty_last_rx: Instant::now(),
            trust_handled: false,
            trust_denied: false,
        }));

        // 1. Start local loopback HTTP hook server
        let listener = TcpListener::bind("127.0.0.1:0").context("启动 Claude 交互钩子监听失败")?;
        let port = listener.local_addr()?.port();
        let _ = listener.set_nonblocking(true);
        let hook_token = id();
        let hook_url = format!("http://127.0.0.1:{port}/hook?t={hook_token}");

        let hooks_cfg = json!({
            "hooks": {
                "UserPromptSubmit": [{"matcher": "", "hooks": [{"type": "http", "url": hook_url, "timeout": 20}]}],
                "PermissionRequest": [{"matcher": "", "hooks": [{"type": "http", "url": hook_url, "timeout": 600}]}],
                "PreToolUse": [
                    {"matcher": "AskUserQuestion", "hooks": [{"type": "http", "url": hook_url, "timeout": 600}]},
                    {"matcher": "", "hooks": [{"type": "http", "url": hook_url, "timeout": 20}]}
                ],
                "PostToolUse": [{"matcher": "", "hooks": [{"type": "http", "url": hook_url, "timeout": 20}]}],
                "PostToolUseFailure": [{"matcher": "", "hooks": [{"type": "http", "url": hook_url, "timeout": 20}]}],
                "Stop": [{"matcher": "", "hooks": [{"type": "http", "url": hook_url, "timeout": 20}]}],
                "StopFailure": [{"matcher": "", "hooks": [{"type": "http", "url": hook_url, "timeout": 20}]}]
            }
        });
        let settings_path = env::temp_dir().join(format!("cc_hooks_{}.json", id()));
        fs::write(&settings_path, hooks_cfg.to_string()).context("写入 Claude 临时 hooks 配置失败")?;

        // 2. Build interactive Claude args (NO `-p`!)
        let mut args: Vec<String> = vec![
            "--ax-screen-reader".into(),
            "--settings".into(),
            settings_path.to_string_lossy().to_string(),
        ];
        if resuming {
            args.push("--resume".into());
            args.push(active_sid.clone());
        } else {
            args.push("--session-id".into());
            args.push(active_sid.clone());
        }
        if !model.is_empty() {
            args.push("--model".into());
            args.push(model.to_owned());
        }
        if !effort.is_empty() {
            args.push("--effort".into());
            args.push(effort.to_owned());
        }
        match perm {
            "full_auto" => args.push("--dangerously-skip-permissions".into()),
            "accept_edit" => {
                args.push("--permission-mode".into());
                args.push("acceptEdits".into());
            }
            "plan" => {
                args.push("--permission-mode".into());
                args.push("plan".into());
            }
            _ => {
                args.push("--permission-mode".into());
                args.push("manual".into());
            }
        }
        for d in extras {
            if Path::new(d).is_dir() {
                args.push("--add-dir".into());
                args.push(d.clone());
            }
        }
        for extra_raw in [
            st(&t.cfg["engines"]["claude"], "extra_args"),
            st(&t.employee, "extra_args"),
        ] {
            for tok in extra_raw.split_whitespace() {
                args.push(tok.to_owned());
            }
        }

        let mut env_over: HashMap<String, String> = HashMap::new();
        env_over.insert("TERM".into(), "xterm-256color".into());
        env_over.insert("PYTHONIOENCODING".into(), "utf-8".into());
        let proxy = st(&t.cfg, "proxy_url").trim();
        if !proxy.is_empty() {
            env_over.insert("HTTP_PROXY".into(), proxy.to_owned());
            env_over.insert("HTTPS_PROXY".into(), proxy.to_owned());
            env_over.insert("ALL_PROXY".into(), proxy.to_owned());
        }
        let mut no_px: Vec<String> = env::var("NO_PROXY")
            .or_else(|_| env::var("no_proxy"))
            .unwrap_or_default()
            .split(',')
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(str::to_owned)
            .collect();
        for h in ["127.0.0.1", "localhost", "::1"] {
            if !no_px.iter().any(|x| x == h) {
                no_px.push(h.into());
            }
        }
        let no_px_s = no_px.join(",");
        env_over.insert("NO_PROXY".into(), no_px_s.clone());
        env_over.insert("no_proxy".into(), no_px_s);

        let cmdline = build_cmdline(&exe, &args);
        let pty = match ConPty::spawn(&cmdline, &cwd, &env_over, 140, 40) {
            Ok(p) => Arc::new(p),
            Err(_) => {
                let _ = fs::remove_file(&settings_path);
                return Ok(None);
            }
        };

        emit_ev(mid_box, tx, "session", json!(active_sid));

        let stop_bg = Arc::new(AtomicBool::new(false));
        let cancelled = Arc::new(AtomicBool::new(false));
        let pending_answers: Arc<Mutex<HashMap<String, Sender<V>>>> =
            Arc::new(Mutex::new(HashMap::new()));

        // 3. HTTP Hook server thread
        let srv_handle = {
            let stop_bg = stop_bg.clone();
            let st_lock = st_lock.clone();
            let mid_box = mid_box.clone();
            let tx = tx.clone();
            let pending_answers = pending_answers.clone();
            let cwd_c = cwd.clone();
            let sid_c = active_sid.clone();
            let perm_c = perm.to_owned();
            let token_c = hook_token.clone();
            thread::spawn(move || {
                while !stop_bg.load(Ordering::Acquire) {
                    match listener.accept() {
                        Ok((mut stream, _)) => {
                            let _ = stream.set_nonblocking(false);
                            let st_lock = st_lock.clone();
                            let mid_box = mid_box.clone();
                            let tx = tx.clone();
                            let pending_answers = pending_answers.clone();
                            let cwd_c = cwd_c.clone();
                            let sid_c = sid_c.clone();
                            let perm_c = perm_c.clone();
                            let token_c = token_c.clone();
                            let stop_bg = stop_bg.clone();
                            thread::spawn(move || {
                                let Some((req_path, payload)) = read_http_post(&mut stream) else {
                                    return;
                                };
                                if !req_path.contains(&format!("t={token_c}")) {
                                    write_http_json(&mut stream, 403, &json!({}));
                                    return;
                                }
                                if let Some(tp_raw) = payload["transcript_path"].as_str()
                                    && !tp_raw.trim().is_empty()
                                {
                                    let mut g = st_lock.lock().unwrap();
                                    if g.transcript_path.is_none() {
                                        g.transcript_path = Some(PathBuf::from(tp_raw.trim()));
                                    }
                                    g.last_activity = Instant::now();
                                } else {
                                    st_lock.lock().unwrap().last_activity = Instant::now();
                                }

                                let ev_name = st(&payload, "hook_event_name");
                                let mut resp_obj = json!({});

                                match ev_name {
                                    "UserPromptSubmit" => {
                                        let mut g = st_lock.lock().unwrap();
                                        if !g.saw_initial_submit {
                                            g.saw_initial_submit = true;
                                        } else {
                                            if g.steer_consumed < g.steer_sent {
                                                g.steer_consumed += 1;
                                            }
                                            g.post_steer_api_started = false;
                                            g.post_steer_reply_seen = false;
                                        }
                                        g.stop_grace_deadline = None;
                                    }
                                    "PreToolUse" => {
                                        st_lock.lock().unwrap().stop_grace_deadline = None;
                                        drain_transcript(&st_lock, &cwd_c, &sid_c, &mid_box, &tx);
                                        let tname = if !st(&payload, "tool_name").is_empty() {
                                            st(&payload, "tool_name")
                                        } else {
                                            "tool"
                                        };
                                        let tinp = &payload["tool_input"];
                                        let tid = if !st(&payload, "tool_use_id").is_empty() {
                                            st(&payload, "tool_use_id").to_owned()
                                        } else {
                                            format!("cc_hook_{}", &id()[..6])
                                        };
                                        let (title, detail) = timeline::format_tool_step(tname, tinp, "");
                                        let img_path = timeline::detect_step_image(tname, tinp, &detail).unwrap_or_default();
                                        {
                                            let mut g = st_lock.lock().unwrap();
                                            g.active_tools.insert(tid.clone());
                                            g.had_tool = true;
                                            if g.steer_sent > 0
                                                && g.steer_consumed >= g.steer_sent
                                                && g.steer_last_at.elapsed().as_millis() >= 50
                                            {
                                                g.post_steer_reply_seen = true;
                                            }
                                        }
                                        emit_ev(&mid_box, &tx, "step", json!({"op":"tool_start","id":tid,"name":tname,"title":title,"detail":detail,"image_path":img_path}));

                                        if tname == "AskUserQuestion" && tinp["questions"].is_array() {
                                            let req_id = format!("claude_q_{}", &id()[..8]);
                                            let (ans_tx, ans_rx) = bounded(1);
                                            pending_answers.lock().unwrap().insert(req_id.clone(), ans_tx);
                                            st_lock.lock().unwrap().waiting_interaction += 1;
                                            emit_ev(&mid_box, &tx, "request", json!({
                                                "id": req_id,
                                                "kind": "question",
                                                "title": "Claude 需要你的回答",
                                                "tool_name": "AskUserQuestion",
                                                "questions": tinp["questions"],
                                            }));
                                            let mut ans_val = None;
                                            while !stop_bg.load(Ordering::Acquire) {
                                                if let Ok(v) = ans_rx.recv_timeout(Duration::from_millis(250)) {
                                                    ans_val = Some(v);
                                                    break;
                                                }
                                            }
                                            pending_answers.lock().unwrap().remove(&req_id);
                                            {
                                                let mut g = st_lock.lock().unwrap();
                                                g.waiting_interaction = g.waiting_interaction.saturating_sub(1);
                                                g.last_activity = Instant::now();
                                            }
                                            if let Some(v) = ans_val && !flag(&v, "cancelled") {
                                                let mut updated = tinp.clone();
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
                                                resp_obj = json!({
                                                    "hookSpecificOutput": {
                                                        "hookEventName": "PreToolUse",
                                                        "permissionDecision": "allow",
                                                        "updatedInput": updated
                                                    }
                                                });
                                            } else {
                                                resp_obj = json!({
                                                    "hookSpecificOutput": {
                                                        "hookEventName": "PreToolUse",
                                                        "permissionDecision": "deny",
                                                        "permissionDecisionReason": "用户取消了问题回答"
                                                    }
                                                });
                                            }
                                        }
                                    }
                                    "PermissionRequest" => {
                                        st_lock.lock().unwrap().stop_grace_deadline = None;
                                        drain_transcript(&st_lock, &cwd_c, &sid_c, &mid_box, &tx);
                                        if perm_c == "full_auto" {
                                            resp_obj = json!({
                                                "hookSpecificOutput": {
                                                    "hookEventName": "PermissionRequest",
                                                    "decision": {"behavior": "allow"}
                                                }
                                            });
                                        } else {
                                            let tname = if !st(&payload, "tool_name").is_empty() {
                                                st(&payload, "tool_name")
                                            } else {
                                                "tool"
                                            };
                                            let tinp = &payload["tool_input"];
                                            let tid = st(&payload, "tool_use_id").to_owned();
                                            let (summary, detail) = timeline::format_tool_step(tname, tinp, "");
                                            let mut opts = vec![json!({"id":"allow","kind":"allow","label":"允许本次","description":"允许执行本次工具"})];
                                            if payload["permission_suggestions"].is_array() {
                                                opts.push(json!({"id":"allow_session","kind":"allow_session","label":"本会话允许","description":"记住本次授权建议"}));
                                            }
                                            opts.push(json!({"id":"deny","kind":"deny","label":"拒绝","description":"拒绝执行"}));
                                            let req_id = format!("claude_p_{}", &id()[..8]);
                                            let (ans_tx, ans_rx) = bounded(1);
                                            pending_answers.lock().unwrap().insert(req_id.clone(), ans_tx);
                                            st_lock.lock().unwrap().waiting_interaction += 1;
                                            emit_ev(&mid_box, &tx, "request", json!({
                                                "id": req_id,
                                                "kind": "approval",
                                                "title": "Claude 工具执行审批",
                                                "tool_name": tname,
                                                "summary": summary,
                                                "detail": detail,
                                                "options": opts,
                                            }));
                                            let mut ans_val = None;
                                            while !stop_bg.load(Ordering::Acquire) {
                                                if let Ok(v) = ans_rx.recv_timeout(Duration::from_millis(250)) {
                                                    ans_val = Some(v);
                                                    break;
                                                }
                                            }
                                            pending_answers.lock().unwrap().remove(&req_id);
                                            {
                                                let mut g = st_lock.lock().unwrap();
                                                g.waiting_interaction = g.waiting_interaction.saturating_sub(1);
                                                g.last_activity = Instant::now();
                                            }
                                            let approved = ans_val.as_ref().is_some_and(|v| {
                                                let opt = st(v, "option_id");
                                                matches!(opt, "allow" | "accept" | "allow_session" | "acceptForSession")
                                                    && !flag(v, "cancelled")
                                            });
                                            if approved {
                                                let mut dec = json!({"behavior": "allow"});
                                                let opt = st(ans_val.as_ref().unwrap(), "option_id");
                                                if matches!(opt, "allow_session" | "acceptForSession")
                                                    && payload["permission_suggestions"].is_array()
                                                {
                                                    dec["updatedPermissions"] = payload["permission_suggestions"].clone();
                                                }
                                                resp_obj = json!({
                                                    "hookSpecificOutput": {
                                                        "hookEventName": "PermissionRequest",
                                                        "decision": dec
                                                    }
                                                });
                                            } else {
                                                if !tid.is_empty() {
                                                    emit_ev(&mid_box, &tx, "step", json!({"op":"tool_update","id":tid,"status":"denied","output":"用户拒绝执行"}));
                                                }
                                                resp_obj = json!({
                                                    "hookSpecificOutput": {
                                                        "hookEventName": "PermissionRequest",
                                                        "decision": {"behavior": "deny", "message": "用户拒绝了本次操作"}
                                                    }
                                                });
                                            }
                                        }
                                    }
                                    "PostToolUse" | "PostToolUseFailure" => {
                                        st_lock.lock().unwrap().stop_grace_deadline = None;
                                        let tid = st(&payload, "tool_use_id").to_owned();
                                        if !tid.is_empty() {
                                            st_lock.lock().unwrap().active_tools.remove(&tid);
                                            let is_fail = ev_name == "PostToolUseFailure";
                                            let raw_out = if is_fail { &payload["error"] } else { &payload["tool_response"] };
                                            let out_s = extract_text(raw_out);
                                            emit_ev(&mid_box, &tx, "step", json!({
                                                "op": "tool_update",
                                                "id": tid,
                                                "status": if is_fail { "error" } else { "done" },
                                                "output": out_s.chars().take(12000).collect::<String>(),
                                            }));
                                        }
                                        drain_transcript(&st_lock, &cwd_c, &sid_c, &mid_box, &tx);
                                    }
                                    "Stop" => {
                                        let raw_msg = st(&payload, "last_assistant_message").trim();
                                        if !raw_msg.is_empty() && raw_msg != "No response requested." {
                                            st_lock.lock().unwrap().last_stop_message = raw_msg.to_owned();
                                        }
                                        drain_transcript(&st_lock, &cwd_c, &sid_c, &mid_box, &tx);
                                        let mut g = st_lock.lock().unwrap();
                                        let need_grace = g.steer_sent > g.steer_consumed
                                            || g.steer_queue_depth > 0
                                            || (g.steer_sent > 0 && !(g.post_steer_reply_seen || g.post_steer_api_started));
                                        if need_grace {
                                            g.stop_grace_deadline = Some(Instant::now() + Duration::from_millis(4500));
                                        } else {
                                            g.stop_grace_deadline = None;
                                            g.turn_ended = true;
                                            g.stop_hook_at = Some(Instant::now());
                                        }
                                    }
                                    "StopFailure" => {
                                        let raw_err = [
                                            st(&payload, "last_assistant_message"),
                                            st(&payload, "error_details"),
                                            st(&payload, "message"),
                                            st(&payload, "error"),
                                        ]
                                        .into_iter()
                                        .find(|s| !s.trim().is_empty())
                                        .unwrap_or("Claude Code 请求失败（StopFailure）")
                                        .trim()
                                        .to_owned();
                                        drain_transcript(&st_lock, &cwd_c, &sid_c, &mid_box, &tx);
                                        let mut g = st_lock.lock().unwrap();
                                        g.last_api_error = raw_err;
                                        g.turn_failed = true;
                                        g.turn_ended = true;
                                        g.stop_grace_deadline = None;
                                        g.stop_hook_at = Some(Instant::now());
                                    }
                                    _ => {}
                                }
                                write_http_json(&mut stream, 200, &resp_obj);
                            });
                        }
                        Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => {
                            thread::sleep(Duration::from_millis(30));
                        }
                        Err(_) => break,
                    }
                }
            })
        };

        // 4. PTY output reader thread (strips ANSI, handles workspace trust prompt)
        let pty_reader = {
            let pty_r = pty.clone();
            let stop_bg = stop_bg.clone();
            let st_lock = st_lock.clone();
            let mid_box = mid_box.clone();
            let tx = tx.clone();
            let pending_answers = pending_answers.clone();
            let perm_c = perm.to_owned();
            let cwd_c = cwd.clone();
            thread::spawn(move || {
                let mut buf = [0u8; 4096];
                while !stop_bg.load(Ordering::Acquire) {
                    let mut read_n: u32 = 0;
                    let ok = unsafe {
                        ReadFile(
                            pty_r.out_read,
                            buf.as_mut_ptr(),
                            buf.len() as u32,
                            &mut read_n,
                            std::ptr::null_mut(),
                        )
                    };
                    if ok == 0 || read_n == 0 {
                        break;
                    }
                    let text = String::from_utf8_lossy(&buf[..read_n as usize]);
                    let clean = strip_ansi(&text);
                    if clean.is_empty() {
                        continue;
                    }
                    let trigger_trust = {
                        let mut g = st_lock.lock().unwrap();
                        g.last_activity = Instant::now();
                        g.pty_last_rx = Instant::now();
                        g.pty_tail.push_str(&clean);
                        if g.pty_tail.len() > 12000 {
                            let start = g.pty_tail.len() - 8000;
                            let safe = g.pty_tail.ceil_char_boundary(start);
                            g.pty_tail = g.pty_tail[safe..].to_owned();
                        }
                        for ln in clean.lines() {
                            let t = ln.trim();
                            if let Some(pos) = t.find("API Error:") {
                                g.last_api_error = t[pos..].chars().take(240).collect();
                            }
                        }
                        let tail_check = &g.pty_tail[g.pty_tail.ceil_char_boundary(g.pty_tail.len().saturating_sub(1200))..];
                        if !g.trust_handled
                            && (tail_check.contains("Yes, I trust this folder")
                                || tail_check.contains("Accessing workspace:")
                                || tail_check.contains("Enter y/n:"))
                        {
                            g.trust_handled = true;
                            true
                        } else {
                            false
                        }
                    };
                    if trigger_trust {
                        if perm_c == "full_auto" {
                            let _ = pty_r.write_all(b"y\r");
                        } else {
                            let pty_t = pty_r.clone();
                            let st_t = st_lock.clone();
                            let mid_t = mid_box.clone();
                            let tx_t = tx.clone();
                            let pa_t = pending_answers.clone();
                            let sb_t = stop_bg.clone();
                            let wd_t = cwd_c.clone();
                            thread::spawn(move || {
                                let req_id = format!("claude_trust_{}", &id()[..8]);
                                let (ans_tx, ans_rx) = bounded(1);
                                pa_t.lock().unwrap().insert(req_id.clone(), ans_tx);
                                st_t.lock().unwrap().waiting_interaction += 1;
                                emit_ev(&mid_t, &tx_t, "request", json!({
                                    "id": req_id,
                                    "kind": "approval",
                                    "title": "Claude 工作目录信任确认",
                                    "tool_name": "Workspace Trust",
                                    "summary": format!("信任并访问项目目录：{wd_t}"),
                                    "detail": "Claude Code 交互模式首次进入该目录时的安全确认。",
                                    "options": [
                                        {"id":"allow","kind":"allow","label":"信任此目录","description":"允许 Claude Code 在此目录运行"},
                                        {"id":"deny","kind":"deny","label":"拒绝","description":"拒绝信任并取消本次调用"}
                                    ]
                                }));
                                let mut approved = false;
                                while !sb_t.load(Ordering::Acquire) {
                                    if let Ok(v) = ans_rx.recv_timeout(Duration::from_millis(250)) {
                                        let opt = st(&v, "option_id");
                                        approved = matches!(opt, "allow" | "allow_session") && !flag(&v, "cancelled");
                                        break;
                                    }
                                }
                                pa_t.lock().unwrap().remove(&req_id);
                                st_t.lock().unwrap().waiting_interaction =
                                    st_t.lock().unwrap().waiting_interaction.saturating_sub(1);
                                if approved {
                                    let _ = pty_t.write_all(b"y\r");
                                } else {
                                    st_t.lock().unwrap().trust_denied = true;
                                    let _ = pty_t.write_all(b"n\r");
                                }
                            });
                        }
                    }
                }
            })
        };

        // 5. Main control + wait loop
        let outcome = (|| -> Result<Option<()>> {
            let ready_wait_secs = if resuming { 45 } else { 25 };
            let mut ready_deadline = Instant::now() + Duration::from_secs(ready_wait_secs);
            let mut prompt_ready = false;
            let ticker = tick(Duration::from_millis(120));

            while Instant::now() < ready_deadline {
                crossbeam_channel::select! {
                    recv(rx) -> ctrl => match ctrl {
                        Err(_) | Ok(Control::Stop) => {
                            cancelled.store(true, Ordering::Release);
                            bail!("已停止");
                        }
                        Ok(Control::Answer(v)) => {
                            let iid = st(&v, "interaction_id").to_owned();
                            if let Some(tx_a) = pending_answers.lock().unwrap().remove(&iid) {
                                let _ = tx_a.send(v);
                            }
                        }
                        Ok(Control::Steer(_, _)) => {}
                    },
                    recv(ticker) -> _ => {
                        if !pty.is_alive() {
                            break;
                        }
                        let g = st_lock.lock().unwrap();
                        if g.trust_denied {
                            bail!("已拒绝 Claude Code 信任该工作目录，本次调用已取消。");
                        }
                        if g.waiting_interaction > 0 {
                            ready_deadline = Instant::now() + Duration::from_secs(20);
                            continue;
                        }
                        if claude_pty_prompt_ready(&g.pty_tail) && g.pty_last_rx.elapsed().as_millis() >= 220 {
                            prompt_ready = true;
                            break;
                        }
                    }
                }
            }

            if !pty.is_alive() {
                let err_tail: String = {
                    let g = st_lock.lock().unwrap();
                    g.pty_tail.chars().rev().take(400).collect::<Vec<_>>().into_iter().rev().collect()
                };
                bail!("Claude 交互模式进程提前退出：{}", err_tail.trim());
            }
            if !prompt_ready {
                let tail = st_lock.lock().unwrap().pty_tail.clone();
                if !tail.contains("Claude Code") && !tail.contains("[Screen Reader Mode") {
                    bail!("Claude Code 交互终端启动超时（{ready_wait_secs}s 未就绪）");
                }
            }

            thread::sleep(Duration::from_millis(180));
            ensure!(
                pty.write_bracketed_paste(prompt_text, &cancelled),
                "向 Claude 交互终端发送提示词失败"
            );
            emit_ev(mid_box, tx, "ready", json!(true));

            let mut prompt_sent_at = Instant::now();
            let mut enter_retried = false;
            let mut repaste_retried = false;
            let mut had_steered = false;
            let timeout = t.cfg["timeout_seconds"].as_u64().unwrap_or(0);

            loop {
                crossbeam_channel::select! {
                    recv(rx) -> ctrl => match ctrl {
                        Err(_) | Ok(Control::Stop) => {
                            cancelled.store(true, Ordering::Release);
                            let _ = pty.write_all(b"\x03");
                            bail!("已停止");
                        }
                        Ok(Control::Answer(v)) => {
                            let iid = st(&v, "interaction_id").to_owned();
                            if let Some(tx_a) = pending_answers.lock().unwrap().remove(&iid) {
                                let _ = tx_a.send(v);
                            }
                        }
                        Ok(Control::Steer(s, _)) => {
                            if !pty.is_alive() {
                                continue;
                            }
                            drain_transcript(&st_lock, &cwd, &active_sid, mid_box, tx);
                            {
                                let mut g = st_lock.lock().unwrap();
                                g.stop_grace_deadline = None;
                                g.steer_sent += 1;
                                g.steer_last_at = Instant::now();
                                g.post_steer_api_started = false;
                                g.post_steer_reply_seen = false;
                            }
                            if pty.write_bracketed_paste(&s, &cancelled) {
                                had_steered = true;
                                let elapsed = {
                                    let mut g = st_lock.lock().unwrap();
                                    let e = format!("{:.1}s · 交互模式", g.turn_started.elapsed().as_secs_f32());
                                    g.collected.clear();
                                    g.last_stop_message.clear();
                                    g.turn_started = Instant::now();
                                    e
                                };
                                let next_mid = id();
                                emit_ev(mid_box, tx, "turn_split", json!({"next_mid": next_mid, "session": active_sid, "meta": elapsed}));
                                *mid_box.lock().unwrap() = next_mid;
                                let snip: String = s.split_whitespace().collect::<Vec<_>>().join(" ").chars().take(48).collect();
                                emit_ev(mid_box, tx, "step", json!({"op":"tool_update","id":format!("cl_pty_steer_{}", id()),"name":"steer","title":format!("⚡ Claude 交互会话已接收插话：{snip}"),"status":"done"}));
                            }
                        }
                    },
                    recv(ticker) -> _ => {
                        drain_transcript(&st_lock, &cwd, &active_sid, mid_box, tx);
                        let (done_now, waiting, has_sub, active_t, last_act, grace_hit, pty_snap) = {
                            let mut g = st_lock.lock().unwrap();
                            if let Some(dl) = g.stop_grace_deadline && Instant::now() >= dl {
                                g.stop_grace_deadline = None;
                                g.turn_ended = true;
                                g.stop_hook_at = Some(Instant::now());
                            }
                            let has_sub = g.saw_initial_submit
                                || g.saw_initial_activity
                                || g.turn_ended
                                || !g.collected.is_empty()
                                || !g.active_tools.is_empty()
                                || g.had_tool
                                || !g.last_api_error.is_empty();
                            (
                                g.turn_ended,
                                g.waiting_interaction > 0,
                                has_sub,
                                !g.active_tools.is_empty() || g.had_tool,
                                g.last_activity,
                                g.stop_hook_at,
                                g.pty_tail[g.pty_tail.ceil_char_boundary(g.pty_tail.len().saturating_sub(400))..].to_owned(),
                            )
                        };
                        if done_now || !pty.is_alive() {
                            if let Some(at) = grace_hit && at.elapsed().as_millis() < 260 {
                                // Let final JSONL records flush
                                thread::sleep(Duration::from_millis(120));
                                drain_transcript(&st_lock, &cwd, &active_sid, mid_box, tx);
                            }
                            break;
                        }
                        if waiting {
                            prompt_sent_at = Instant::now();
                            continue;
                        }
                        if !has_sub {
                            let since = prompt_sent_at.elapsed().as_secs_f32();
                            if !enter_retried && since >= 3.5 {
                                enter_retried = true;
                                let _ = pty.write_all(b"\r");
                            } else if !repaste_retried && since >= 8.5 {
                                repaste_retried = true;
                                if pty_snap.contains("[Pasted text") {
                                    let _ = pty.write_all(b"\r");
                                } else if claude_pty_prompt_ready(&pty_snap) {
                                    let _ = pty.write_bracketed_paste(prompt_text, &cancelled);
                                }
                            } else if since >= 18.0 {
                                bail!("Claude Code 交互终端未确认接收指令，已中止等待，请重试。");
                            }
                        }
                        if timeout > 0 {
                            let limit = if active_t { (timeout * 4).max(1800) } else { timeout.max(15) };
                            if last_act.elapsed().as_secs() > limit {
                                bail!("Claude Code 交互模式无新输出超时（连续 {limit}s 无进展）");
                            }
                        }
                    }
                }
            }

            // Graceful /exit so Claude flushes session files cleanly
            if pty.is_alive() && !cancelled.load(Ordering::Acquire) {
                let _ = pty.write_all(b"/exit\r");
                let wait_end = Instant::now() + Duration::from_secs(2);
                while pty.is_alive() && Instant::now() < wait_end {
                    drain_transcript(&st_lock, &cwd, &active_sid, mid_box, tx);
                    thread::sleep(Duration::from_millis(80));
                }
            }

            drain_transcript(&st_lock, &cwd, &active_sid, mid_box, tx);
            let (mut final_text, stop_fb, api_err, elapsed) = {
                let g = st_lock.lock().unwrap();
                (
                    g.collected.trim().to_owned(),
                    g.last_stop_message.trim().to_owned(),
                    g.last_api_error.trim().to_owned(),
                    format!("{:.1}s · 交互模式", g.turn_started.elapsed().as_secs_f32()),
                )
            };
            if final_text.is_empty() && !stop_fb.is_empty() && stop_fb != "No response requested." {
                final_text = stop_fb;
                emit_ev(mid_box, tx, "delta", json!(final_text));
            }
            emit_ev(mid_box, tx, "meta", json!(elapsed));
            if final_text.is_empty() && had_steered {
                emit_ev(mid_box, tx, "delta", json!("（实时插话指令已并入上一轮处理完成）"));
                return Ok(Some(()));
            }
            if final_text.is_empty() && !api_err.is_empty() {
                bail!("Claude Code 接口报错：{api_err}");
            }
            ensure!(!final_text.is_empty(), "Claude 交互会话未返回有效回复");
            Ok(Some(()))
        })();

        stop_bg.store(true, Ordering::Release);
        pty.close_all();
        let _ = pty_reader.join();
        let _ = srv_handle.join();
        let _ = fs::remove_file(&settings_path);
        outcome
    };

    match run_once(&t.session, &t.prompt) {
        Ok(v) => Ok(v),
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

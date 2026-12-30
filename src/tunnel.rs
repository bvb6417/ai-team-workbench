//! Self-healing 3-mode public tunnel manager (zero-config Cloudflare + localhost.run/serveo/pinggy
//! parallel race, self-hosted VPS SSH reverse forwarding with keepalive & reconnect, fixed URL),
//! DoH + pinned-IP rustls verification, and 45s active health watchdog.
use crate::engines::cmd;
use anyhow::{Result, bail, ensure};
use regex::Regex;
use rustls::{ClientConfig, ClientConnection, RootCertStore, StreamOwned};
use rustls_pki_types::ServerName;
use serde_json::Value as V;
use std::{
    env,
    io::{BufRead, BufReader, Read, Write},
    net::{Ipv4Addr, SocketAddr, TcpStream, ToSocketAddrs},
    path::{Path, PathBuf},
    process::{Child, Command, Stdio},
    sync::{
        Arc, Mutex, OnceLock,
        atomic::{AtomicBool, AtomicU64, Ordering},
    },
    thread,
    time::{Duration, Instant},
};

const PROXY_ENV_KEYS: &[&str] = &[
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
];

pub(crate) fn tls_config() -> Arc<ClientConfig> {
    static CFG: OnceLock<Arc<ClientConfig>> = OnceLock::new();
    CFG.get_or_init(|| {
        let mut roots = RootCertStore::empty();
        roots.extend(webpki_roots::TLS_SERVER_ROOTS.iter().cloned());
        #[allow(deprecated)]
        let provider = Arc::new(rustls::crypto::ring::default_provider());
        Arc::new(
            ClientConfig::builder_with_provider(provider)
                .with_safe_default_protocol_versions()
                .unwrap()
                .with_root_certificates(roots)
                .with_no_client_auth(),
        )
    })
    .clone()
}

fn clean_tunnel_cmd(bin: impl AsRef<std::ffi::OsStr>) -> Command {
    let mut c = cmd(bin);
    for k in PROXY_ENV_KEYS {
        c.env_remove(k);
    }
    c
}

/// Resolve fresh tunnel hostnames via IP-literal DoH (`223.5.5.5` / `1.1.1.1`) so Windows Dnscache
/// never caches NXDOMAIN on freshly minted Cloudflare / localhost.run subdomains.
fn doh_resolve_ipv4(host: &str, timeout: Duration) -> Vec<Ipv4Addr> {
    for (ip, path) in [
        ([223, 5, 5, 5], "/resolve"),
        ([1, 1, 1, 1], "/dns-query"),
    ] {
        let addr = SocketAddr::from((ip, 443));
        let Ok(tcp) = TcpStream::connect_timeout(&addr, timeout) else {
            continue;
        };
        let _ = tcp.set_read_timeout(Some(timeout));
        let _ = tcp.set_write_timeout(Some(timeout));
        let Ok(sni) = ServerName::try_from(Ipv4Addr::from(ip).to_string()) else {
            continue;
        };
        let Ok(conn) = ClientConnection::new(tls_config(), sni) else {
            continue;
        };
        let mut tls = StreamOwned::new(conn, tcp);
        let q: String = url::form_urlencoded::Serializer::new(String::new())
            .append_pair("name", host)
            .append_pair("type", "A")
            .finish();
        let req = format!(
            "GET {path}?{q} HTTP/1.1\r\nHost: {}\r\nAccept: application/dns-json\r\nConnection: close\r\n\r\n",
            Ipv4Addr::from(ip)
        );
        if tls.write_all(req.as_bytes()).is_err() || tls.flush().is_err() {
            continue;
        }
        let mut raw = Vec::new();
        let _ = tls.take(16384).read_to_end(&mut raw);
        let text = String::from_utf8_lossy(&raw);
        let Some((_, body)) = text.split_once("\r\n\r\n") else {
            continue;
        };
        // Strip chunked framing if present
        let json_str = body
            .find('{')
            .and_then(|s| body.rfind('}').map(|e| &body[s..=e]))
            .unwrap_or(body);
        let Ok(v) = serde_json::from_str::<V>(json_str) else {
            continue;
        };
        let mut ips = Vec::new();
        for ans in v["Answer"].as_array().into_iter().flatten() {
            if ans["type"] == 1
                && let Some(s) = ans["data"].as_str()
                && let Ok(v4) = s.trim().parse::<Ipv4Addr>()
                && !ips.contains(&v4)
            {
                ips.push(v4);
            }
        }
        if !ips.is_empty() {
            return ips;
        }
    }
    vec![]
}

fn ping_http_once(
    scheme: &str,
    host: &str,
    port: u16,
    connect_ip: Option<Ipv4Addr>,
    ping_path: &str,
    timeout: Duration,
) -> bool {
    let addr = if let Some(ip) = connect_ip {
        SocketAddr::from((ip, port))
    } else {
        let Ok(mut it) = (host, port).to_socket_addrs() else {
            return false;
        };
        let Some(a) = it.find(SocketAddr::is_ipv4).or_else(|| (host, port).to_socket_addrs().ok()?.next()) else {
            return false;
        };
        a
    };
    let Ok(mut tcp) = TcpStream::connect_timeout(&addr, timeout) else {
        return false;
    };
    let _ = tcp.set_read_timeout(Some(timeout));
    let _ = tcp.set_write_timeout(Some(timeout));
    let path = if ping_path.starts_with('/') {
        ping_path.to_owned()
    } else {
        format!("/{ping_path}")
    };
    let host_hdr = if (scheme == "https" && port == 443) || (scheme == "http" && port == 80) {
        host.to_owned()
    } else {
        format!("{host}:{port}")
    };
    let req = format!(
        "GET {path} HTTP/1.1\r\nHost: {host_hdr}\r\nX-Pinggy-No-Screen: 1\r\nUser-Agent: AITeamTunnelCheck/1.0\r\nConnection: close\r\n\r\n"
    );
    let mut raw = Vec::new();
    if scheme == "https" {
        let Ok(sni) = ServerName::try_from(host.to_owned()) else {
            return false;
        };
        let Ok(conn) = ClientConnection::new(tls_config(), sni) else {
            return false;
        };
        let mut tls = StreamOwned::new(conn, tcp);
        if tls.write_all(req.as_bytes()).is_err() || tls.flush().is_err() {
            return false;
        }
        let _ = tls.take(4096).read_to_end(&mut raw);
    } else {
        if tcp.write_all(req.as_bytes()).is_err() || tcp.flush().is_err() {
            return false;
        }
        let _ = tcp.take(4096).read_to_end(&mut raw);
    }
    let text = String::from_utf8_lossy(&raw);
    let Some((head, body)) = text.split_once("\r\n\r\n") else {
        return false;
    };
    if !head.starts_with("HTTP/1.1 200") && !head.starts_with("HTTP/1.0 200") {
        return false;
    }
    let json_str = body
        .find('{')
        .and_then(|s| body.rfind('}').map(|e| &body[s..=e]))
        .unwrap_or(body);
    let Ok(info) = serde_json::from_str::<V>(json_str) else {
        return false;
    };
    info["ok"] == true && info["v"] == 1 && info.get("pc").is_some()
}

pub fn verify_tunnel_ping(origin: &str, ping_path: &str, timeout: Duration, cancel: &AtomicBool) -> bool {
    let Ok(u) = url::Url::parse(origin) else {
        return false;
    };
    let Some(host) = u.host_str() else {
        return false;
    };
    let scheme = u.scheme();
    let port = u.port_or_known_default().unwrap_or(443);
    let started = Instant::now();
    let deadline = started + timeout.max(Duration::from_secs(2));
    while Instant::now() < deadline && !cancel.load(Ordering::Acquire) {
        let rem = deadline.saturating_duration_since(Instant::now());
        if rem.is_zero() {
            break;
        }
        if scheme == "https" && host.parse::<Ipv4Addr>().is_err() {
            let ips = doh_resolve_ipv4(host, rem.min(Duration::from_millis(2200)));
            if let Some(ip) = ips.first() {
                let rem2 = deadline.saturating_duration_since(Instant::now());
                if !rem2.is_zero()
                    && ping_http_once(scheme, host, port, Some(*ip), ping_path, rem2.min(Duration::from_millis(4500)))
                {
                    return true;
                }
            }
        }
        if started.elapsed() >= Duration::from_secs(2) || scheme != "https" || host.parse::<Ipv4Addr>().is_ok() {
            let rem2 = deadline.saturating_duration_since(Instant::now());
            if !rem2.is_zero()
                && ping_http_once(scheme, host, port, None, ping_path, rem2.min(Duration::from_millis(4500)))
            {
                return true;
            }
        }
        thread::sleep(Duration::from_millis(400));
    }
    false
}

pub fn find_cloudflared(home: &Path) -> Option<PathBuf> {
    let names: &[&str] = if cfg!(windows) {
        &["cloudflared.exe", "cloudflared-windows-amd64.exe", "cloudflared-windows-arm64.exe"]
    } else {
        &["cloudflared"]
    };
    let mut dirs = vec![home.to_path_buf()];
    if let Ok(exe) = env::current_exe()
        && let Some(p) = exe.parent()
    {
        dirs.push(p.to_path_buf());
        if let Some(gp) = p.parent() {
            dirs.push(gp.to_path_buf());
            if let Some(ggp) = gp.parent() {
                dirs.push(ggp.to_path_buf());
                if let Some(gggp) = ggp.parent() {
                    dirs.push(gggp.join("文件传输助手"));
                }
            }
        }
    }
    for dir in dirs {
        for n in names {
            let cand = dir.join(n);
            if cand.is_file() {
                return Some(cand);
            }
        }
    }
    for dir in env::split_paths(&env::var_os("PATH").unwrap_or_default()) {
        for n in names {
            let cand = dir.join(n);
            if cand.is_file() {
                return Some(cand);
            }
        }
    }
    None
}

pub fn find_ssh() -> Option<PathBuf> {
    for dir in env::split_paths(&env::var_os("PATH").unwrap_or_default()) {
        let p = dir.join(if cfg!(windows) { "ssh.exe" } else { "ssh" });
        if p.is_file() {
            return Some(p);
        }
    }
    #[cfg(windows)]
    {
        let cand = PathBuf::from(env::var("SystemRoot").unwrap_or_else(|_| r"C:\Windows".into()))
            .join(r"System32\OpenSSH\ssh.exe");
        if cand.is_file() {
            return Some(cand);
        }
    }
    None
}

pub fn parse_ssh_target(raw: &str) -> Result<(String, String, u16)> {
    let txt = raw.trim();
    ensure!(
        !txt.is_empty() && !txt.starts_with('-') && !txt.contains(char::is_whitespace),
        "SSH 目标格式无效，请填写如 ubuntu@example.com 或 ubuntu@1.2.3.4:22"
    );
    let (user, hostport) = match txt.rsplit_once('@') {
        Some((u, hp)) => (u.trim().to_owned(), hp.trim()),
        None => (String::new(), txt),
    };
    let (host, port) = if let Some(rest) = hostport.strip_prefix('[') {
        let (h, tail) = rest.split_once(']').ok_or_else(|| anyhow::anyhow!("SSH 主机格式无效"))?;
        let p = if let Some(ps) = tail.strip_prefix(':') {
            ps.parse::<u16>()?
        } else {
            22
        };
        (h.to_owned(), p)
    } else if hostport.matches(':').count() == 1 {
        let (h, ps) = hostport.rsplit_once(':').unwrap();
        (h.to_owned(), ps.parse::<u16>()?)
    } else {
        (hostport.to_owned(), 22)
    };
    ensure!(!host.is_empty() && port >= 1, "SSH 主机或端口无效");
    Ok((user, host, port))
}

fn kill_child(mut c: Child) {
    let _ = c.kill();
    let _ = c.wait();
}

fn ssh_base_opts() -> Vec<String> {
    let null_file = if cfg!(windows) { "NUL" } else { "/dev/null" };
    vec![
        "-T".into(),
        "-o".into(), "StrictHostKeyChecking=no".into(),
        "-o".into(), format!("UserKnownHostsFile={null_file}"),
        "-o".into(), "ServerAliveInterval=15".into(),
        "-o".into(), "ServerAliveCountMax=3".into(),
        "-o".into(), "TCPKeepAlive=yes".into(),
        "-o".into(), "ExitOnForwardFailure=yes".into(),
        "-o".into(), "ConnectTimeout=8".into(),
        "-o".into(), "GSSAPIAuthentication=no".into(),
    ]
}

fn launch_cloudflared_once(
    bin: &Path,
    local_port: u16,
    ping_path: &str,
    cancel: Arc<AtomicBool>,
) -> Result<(Child, String)> {
    let mut c = clean_tunnel_cmd(bin);
    c.args([
        "tunnel",
        "--no-autoupdate",
        "--protocol",
        "http2",
        "--edge-ip-version",
        "4",
        "--url",
        &format!("http://127.0.0.1:{local_port}"),
    ])
    .stdin(Stdio::null())
    .stdout(Stdio::piped())
    .stderr(Stdio::piped());
    let mut child = c.spawn()?;
    let (tx, rx) = crossbeam_channel::bounded::<(Option<String>, bool, bool)>(32);
    let re = Regex::new(r"https://([a-z0-9-]+\.trycloudflare\.com)").unwrap();
    let spawn_reader = |pipe: Box<dyn Read + Send>, tx: crossbeam_channel::Sender<(Option<String>, bool, bool)>, re: Regex| {
        thread::spawn(move || {
            for line in BufReader::new(pipe).lines().map_while(Result::ok) {
                if line.contains("status 429") || line.contains("failed to request quick Tunnel") {
                    let _ = tx.try_send((None, false, true));
                }
                if let Some(cap) = re.captures(&line)
                    && &cap[1] != "api.trycloudflare.com"
                {
                    let _ = tx.try_send((Some(cap[1].to_owned()), false, false));
                }
                if line.contains("Registered tunnel connection") {
                    let _ = tx.try_send((None, true, false));
                }
            }
        });
    };
    if let Some(out) = child.stdout.take() {
        spawn_reader(Box::new(out), tx.clone(), re.clone());
    }
    if let Some(err) = child.stderr.take() {
        spawn_reader(Box::new(err), tx, re);
    }

    let deadline = Instant::now() + Duration::from_secs(14);
    let mut host = None;
    let mut registered = false;
    while Instant::now() < deadline && !cancel.load(Ordering::Acquire) {
        if child.try_wait().ok().flatten().is_some() {
            break;
        }
        if let Ok((h, reg, fail)) = rx.recv_timeout(Duration::from_millis(200)) {
            if fail {
                break;
            }
            if h.is_some() && host.is_none() {
                host = h;
            }
            if reg {
                registered = true;
            }
            if host.is_some() && registered {
                break;
            }
        }
    }
    let Some(h) = host.filter(|_| registered && !cancel.load(Ordering::Acquire)) else {
        kill_child(child);
        bail!("Cloudflare 隧道建立超时或限流");
    };
    let origin = format!("https://{h}");
    if !ping_path.is_empty() && !verify_tunnel_ping(&origin, ping_path, Duration::from_secs(12), &cancel) {
        kill_child(child);
        bail!("Cloudflare 隧道外网探测超时");
    }
    Ok((child, origin))
}

fn launch_ssh_public_once(
    ssh_bin: &Path,
    extra_args: &[String],
    pattern: &str,
    ping_path: &str,
    wait_sec: u64,
    cancel: Arc<AtomicBool>,
) -> Result<(Child, String)> {
    let mut c = clean_tunnel_cmd(ssh_bin);
    c.args(extra_args)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    let mut child = c.spawn()?;
    let (tx, rx) = crossbeam_channel::bounded::<String>(32);
    let re = Regex::new(pattern)?;
    for pipe in [
        child.stdout.take().map(|p| Box::new(p) as Box<dyn Read + Send>),
        child.stderr.take().map(|p| Box::new(p) as Box<dyn Read + Send>),
    ]
    .into_iter()
    .flatten()
    {
        let tx = tx.clone();
        let re = re.clone();
        thread::spawn(move || {
            for line in BufReader::new(pipe).lines().map_while(Result::ok) {
                if let Some(cap) = re.captures(&line) {
                    let _ = tx.try_send(cap[1].to_owned());
                }
            }
        });
    }
    let deadline = Instant::now() + Duration::from_secs(wait_sec);
    let mut host = None;
    while Instant::now() < deadline && !cancel.load(Ordering::Acquire) {
        if child.try_wait().ok().flatten().is_some() {
            break;
        }
        if let Ok(h) = rx.recv_timeout(Duration::from_millis(200)) {
            host = Some(h);
            break;
        }
    }
    let Some(h) = host.filter(|_| !cancel.load(Ordering::Acquire)) else {
        kill_child(child);
        bail!("内置 SSH 公共隧道连接超时");
    };
    let origin = format!("https://{h}");
    if !ping_path.is_empty() && !verify_tunnel_ping(&origin, ping_path, Duration::from_secs(9), &cancel) {
        kill_child(child);
        bail!("{h} 外网连通性探测失败");
    }
    Ok((child, origin))
}

fn launch_custom_ssh_once(
    ssh_bin: &Path,
    local_port: u16,
    target: &str,
    key: &str,
    remote_port: u16,
    home: &Path,
    cancel: &AtomicBool,
) -> Result<Child> {
    let (user, host, ssh_port) = parse_ssh_target(target)?;
    let kh = home.join("custom_ssh_known_hosts");
    let mut c = clean_tunnel_cmd(ssh_bin);
    c.args([
        "-T",
        "-o", "BatchMode=yes",
        "-o", "ExitOnForwardFailure=yes",
        "-o", "ForwardAgent=no",
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", &format!("UserKnownHostsFile={}", kh.to_string_lossy().replace('\\', "/")),
        "-o", "ServerAliveInterval=15",
        "-o", "ServerAliveCountMax=3",
        "-o", "TCPKeepAlive=yes",
        "-o", "ConnectTimeout=10",
        "-o", "GSSAPIAuthentication=no",
        "-p", &ssh_port.to_string(),
    ]);
    let key_clean = key.trim().trim_matches('"');
    if !key_clean.is_empty() {
        ensure!(Path::new(key_clean).is_file(), "SSH 私钥文件不存在：{key_clean}");
        c.args(["-o", "IdentitiesOnly=yes", "-i", key_clean]);
    }
    let dest = if user.is_empty() { host } else { format!("{user}@{host}") };
    c.args([
        "-R",
        &format!("127.0.0.1:{remote_port}:127.0.0.1:{local_port}"),
        &dest,
        "echo AITEAM_SSH_READY; exec cat >/dev/null",
    ])
    .stdin(Stdio::piped())
    .stdout(Stdio::piped())
    .stderr(Stdio::piped());

    let mut child = c.spawn()?;
    let (tx, rx) = crossbeam_channel::bounded::<(bool, String)>(32);
    for pipe in [
        child.stdout.take().map(|p| Box::new(p) as Box<dyn Read + Send>),
        child.stderr.take().map(|p| Box::new(p) as Box<dyn Read + Send>),
    ]
    .into_iter()
    .flatten()
    {
        let tx = tx.clone();
        thread::spawn(move || {
            for line in BufReader::new(pipe).lines().map_while(Result::ok) {
                let s = line.trim().to_owned();
                if s == "AITEAM_SSH_READY" {
                    let _ = tx.try_send((true, s));
                } else if !s.is_empty() {
                    let _ = tx.try_send((false, s));
                }
            }
        });
    }
    let deadline = Instant::now() + Duration::from_secs(15);
    let mut ready = false;
    let mut logs = Vec::new();
    while Instant::now() < deadline && !cancel.load(Ordering::Acquire) {
        if child.try_wait().ok().flatten().is_some() {
            break;
        }
        if let Ok((ok, s)) = rx.recv_timeout(Duration::from_millis(200)) {
            if ok {
                ready = true;
                break;
            }
            if logs.len() < 12 {
                logs.push(s);
            }
        }
    }
    if !ready || cancel.load(Ordering::Acquire) {
        kill_child(child);
        let joined = logs.join(" | ");
        let low = joined.to_lowercase();
        if low.contains("permission denied") {
            bail!("VPS 拒绝 SSH 认证，请检查用户名与私钥文件");
        }
        if low.contains("bad permissions") || low.contains("unprotected private key") {
            bail!("Windows OpenSSH 拒绝私钥文件权限，请收紧该私钥文件的权限");
        }
        if low.contains("forwarding failed") || low.contains("administratively prohibited") {
            bail!("VPS 远端端口 127.0.0.1:{remote_port} 转发失败（可能被旧会话占用，稍后自动重试）");
        }
        bail!("自建 SSH 隧道建立失败：{}", joined.chars().take(180).collect::<String>());
    }
    Ok(child)
}

#[derive(Clone, Default)]
pub struct TunnelState {
    pub active: bool,
    pub origin: String,
    pub kind: String,
    pub status: String,
    pub error: String,
}

#[derive(Clone)]
pub struct TunnelConfig {
    pub local_port: u16,
    pub ping_path: String,
    pub mode: String, // "auto" | "fixed" | "ssh"
    pub custom_url: String,
    pub ssh_target: String,
    pub ssh_key: String,
    pub ssh_remote_port: u16,
    pub home: PathBuf,
}

pub struct TunnelManager {
    epoch: Arc<AtomicU64>,
    state: Arc<Mutex<TunnelState>>,
    stop_flag: Arc<AtomicBool>,
    child: Arc<Mutex<Option<Child>>>,
}

impl Default for TunnelManager {
    fn default() -> Self {
        Self {
            epoch: Arc::new(AtomicU64::new(0)),
            state: Arc::new(Mutex::new(TunnelState::default())),
            stop_flag: Arc::new(AtomicBool::new(false)),
            child: Arc::new(Mutex::new(None)),
        }
    }
}

impl Drop for TunnelManager {
    fn drop(&mut self) {
        self.stop();
    }
}

impl TunnelManager {
    pub fn snapshot(&self) -> TunnelState {
        self.state.lock().unwrap().clone()
    }

    pub fn stop(&self) {
        self.epoch.fetch_add(1, Ordering::AcqRel);
        self.stop_flag.store(true, Ordering::Release);
        if let Some(c) = self.child.lock().unwrap().take() {
            thread::spawn(move || kill_child(c));
        }
        let mut st = self.state.lock().unwrap();
        *st = TunnelState::default();
    }

    pub fn start(&self, cfg: TunnelConfig, on_change: Arc<dyn Fn() + Send + Sync>) {
        self.stop();
        let my_gen = self.epoch.fetch_add(1, Ordering::AcqRel) + 1;
        let stop = Arc::new(AtomicBool::new(false));
        self.stop_flag.store(false, Ordering::Release);
        let epoch = self.epoch.clone();
        let state = self.state.clone();
        let child_slot = self.child.clone();

        {
            let mut st = state.lock().unwrap();
            st.active = false;
            st.status = "正在建立公网通道…".into();
            st.error.clear();
        }
        on_change();

        thread::spawn(move || {
            let is_live = || epoch.load(Ordering::Acquire) == my_gen && !stop.load(Ordering::Acquire);
            // Fixed URL without SSH reverse tunnel
            if cfg.mode == "fixed" || (cfg.mode != "auto" && !cfg.custom_url.is_empty() && cfg.ssh_target.is_empty()) {
                let origin = cfg.custom_url.trim_end_matches('/').to_owned();
                if origin.is_empty() {
                    let mut st = state.lock().unwrap();
                    st.status.clear();
                    st.error = "请先在设置中配置固定远程地址".into();
                    on_change();
                    return;
                }
                let ok = verify_tunnel_ping(&origin, &cfg.ping_path, Duration::from_secs(6), &stop);
                if !is_live() {
                    return;
                }
                let mut st = state.lock().unwrap();
                st.active = true;
                st.origin = origin;
                st.kind = "固定地址".into();
                st.status = if ok { "已连通".into() } else { "已启用（等待外网可达）".into() };
                st.error = if ok { String::new() } else { "外网地址探测暂未响应，请检查反向代理或证书".into() };
                drop(st);
                on_change();
                return;
            }

            // Supervisor loop for both Self-Hosted SSH and Zero-Config Public Tunnel Race!
            // Actively monitors BOTH process exit AND silent NAT blackholes (45s active health probe)!
            let delays = [2u64, 4, 8, 15];
            let mut fails = 0usize;
            while is_live() {
                let launch_res: Result<(Child, String, String)> = if cfg.mode == "ssh" || (!cfg.custom_url.is_empty() && !cfg.ssh_target.is_empty()) {
                    (|| {
                        ensure!(!cfg.custom_url.is_empty(), "请先配置固定 HTTPS 入口");
                        let ssh = find_ssh().ok_or_else(|| anyhow::anyhow!("未找到系统 ssh.exe 客户端"))?;
                        let proc = launch_custom_ssh_once(
                            &ssh,
                            cfg.local_port,
                            &cfg.ssh_target,
                            &cfg.ssh_key,
                            cfg.ssh_remote_port,
                            &cfg.home,
                            &stop,
                        )?;
                        Ok((proc, cfg.custom_url.trim_end_matches('/').to_owned(), "自建 SSH".into()))
                    })()
                } else {
                    launch_auto_public_race(&cfg, &stop)
                };

                if !is_live() {
                    if let Ok((c, _, _)) = launch_res {
                        kill_child(c);
                    }
                    return;
                }

                match launch_res {
                    Ok((proc, origin, kind)) => {
                        let started_at = Instant::now();
                        *child_slot.lock().unwrap() = Some(proc);
                        {
                            let mut st = state.lock().unwrap();
                            st.active = true;
                            st.origin = origin.clone();
                            st.kind = kind.clone();
                            st.status = format!("{kind} 已连通");
                            st.error.clear();
                        }
                        on_change();

                        // Active health watchdog: check process exit every 2s + end-to-end ping every 45s!
                        let mut last_probe = Instant::now();
                        let mut probe_fails = 0u8;
                        let mut drop_reason = String::new();
                        while is_live() {
                            thread::sleep(Duration::from_secs(2));
                            if !is_live() {
                                break;
                            }
                            let exited = {
                                let mut slot = child_slot.lock().unwrap();
                                slot.as_mut()
                                    .and_then(|c| c.try_wait().ok().flatten())
                                    .is_some()
                            };
                            if exited {
                                drop_reason = format!("{kind} 连接中断，正在自动重连…");
                                break;
                            }
                            if last_probe.elapsed() >= Duration::from_secs(45) {
                                last_probe = Instant::now();
                                if verify_tunnel_ping(&origin, &cfg.ping_path, Duration::from_secs(8), &stop) {
                                    probe_fails = 0;
                                } else {
                                    probe_fails += 1;
                                    if probe_fails >= 2 {
                                        drop_reason = format!("{kind} 通道无响应（疑似休眠/NAT 断链），正在自动重建…");
                                        if let Some(c) = child_slot.lock().unwrap().take() {
                                            kill_child(c);
                                        }
                                        break;
                                    }
                                }
                            }
                        }
                        if !is_live() {
                            return;
                        }
                        if started_at.elapsed() >= Duration::from_secs(60) {
                            fails = 0;
                        }
                        if let Some(c) = child_slot.lock().unwrap().take() {
                            kill_child(c);
                        }
                        let wait_s = delays[fails.min(delays.len() - 1)];
                        fails += 1;
                        {
                            let mut st = state.lock().unwrap();
                            st.active = false;
                            st.status = format!("{wait_s} 秒后重连…");
                            st.error = drop_reason;
                        }
                        on_change();
                        for _ in 0..(wait_s * 5) {
                            if !is_live() {
                                return;
                            }
                            thread::sleep(Duration::from_millis(200));
                        }
                    }
                    Err(e) => {
                        let wait_s = delays[fails.min(delays.len() - 1)];
                        fails += 1;
                        {
                            let mut st = state.lock().unwrap();
                            st.active = false;
                            st.status = format!("重试中（{wait_s}s）…");
                            st.error = e.to_string();
                        }
                        on_change();
                        for _ in 0..(wait_s * 5) {
                            if !is_live() {
                                return;
                            }
                            thread::sleep(Duration::from_millis(200));
                        }
                    }
                }
            }
        });
    }
}

fn launch_auto_public_race(cfg: &TunnelConfig, stop: &Arc<AtomicBool>) -> Result<(Child, String, String)> {
    let cf_bin = find_cloudflared(&cfg.home);
    let ssh_bin = find_ssh();
    ensure!(
        cf_bin.is_some() || ssh_bin.is_some(),
        "未找到 cloudflared 或系统 ssh 客户端"
    );

    let (tx, rx) = crossbeam_channel::unbounded::<(&'static str, Result<(Child, String)>)>();
    let cancel_cf = Arc::new(AtomicBool::new(false));
    let cancel_lhr = Arc::new(AtomicBool::new(false));
    let mut expected = 0usize;

    if let Some(cf) = cf_bin {
        expected += 1;
        let tx = tx.clone();
        let pp = cfg.ping_path.clone();
        let port = cfg.local_port;
        let c = cancel_cf.clone();
        thread::spawn(move || {
            let _ = tx.send(("cf", launch_cloudflared_once(&cf, port, &pp, c)));
        });
    }
    if let Some(ref ssh) = ssh_bin {
        expected += 1;
        let tx = tx.clone();
        let pp = cfg.ping_path.clone();
        let port = cfg.local_port;
        let ssh = ssh.clone();
        let c = cancel_lhr.clone();
        thread::spawn(move || {
            let mut args = ssh_base_opts();
            args.extend([
                "-R".into(),
                format!("80:127.0.0.1:{port}"),
                "nokey@localhost.run".into(),
            ]);
            let _ = tx.send((
                "lhr",
                launch_ssh_public_once(
                    &ssh,
                    &args,
                    r"https://([a-z0-9.-]+\.lhr\.life)",
                    &pp,
                    12,
                    c,
                ),
            ));
        });
    }

    let mut lhr_win: Option<(Child, String)> = None;
    let mut lhr_at: Option<Instant> = None;
    let mut errs = Vec::new();
    let mut done = 0usize;
    let mut chosen: Option<(Child, String, String)> = None;

    while done < expected && !stop.load(Ordering::Acquire) {
        let wait = if let Some(t) = lhr_at {
            Duration::from_millis(3500).saturating_sub(t.elapsed())
        } else {
            Duration::from_millis(250)
        };
        if lhr_win.is_some() && wait.is_zero() {
            let (p, o) = lhr_win.take().unwrap();
            cancel_cf.store(true, Ordering::Release);
            chosen = Some((p, o, "内置 SSH".into()));
            break;
        }
        match rx.recv_timeout(wait.min(Duration::from_millis(250))) {
            Ok((tag, res)) => {
                done += 1;
                match res {
                    Ok((p, o)) if tag == "cf" => {
                        cancel_lhr.store(true, Ordering::Release);
                        if let Some((lp, _)) = lhr_win.take() {
                            kill_child(lp);
                        }
                        chosen = Some((p, o, "Cloudflare".into()));
                        break;
                    }
                    Ok((p, o)) => {
                        if done >= expected {
                            chosen = Some((p, o, "内置 SSH".into()));
                            break;
                        }
                        lhr_win = Some((p, o));
                        lhr_at = Some(Instant::now());
                    }
                    Err(e) => {
                        errs.push(e.to_string());
                        if let Some((p, o)) = lhr_win.take() {
                            chosen = Some((p, o, "内置 SSH".into()));
                            break;
                        }
                    }
                }
            }
            Err(_) => {}
        }
    }
    if chosen.is_none()
        && let Some((p, o)) = lhr_win.take()
    {
        chosen = Some((p, o, "内置 SSH".into()));
    }
    if let Some(win) = chosen {
        return Ok(win);
    }

    // Fallback to serveo.net via SSH
    if let Some(ssh) = ssh_bin
        && !stop.load(Ordering::Acquire)
    {
        let mut args = ssh_base_opts();
        args.extend([
            "-R".into(),
            format!("80:127.0.0.1:{}", cfg.local_port),
            "serveo.net".into(),
        ]);
        if let Ok((p, o)) = launch_ssh_public_once(
            &ssh,
            &args,
            r"https://([a-z0-9.-]+\.(?:serveousercontent\.com|serveo\.net))",
            &cfg.ping_path,
            10,
            stop.clone(),
        ) {
            return Ok((p, o, "内置 SSH".into()));
        }
    }
    bail!(
        "公网隧道建立失败：{}",
        if errs.is_empty() {
            "请检查网络连接".into()
        } else {
            errs.join("；")
        }
    )
}

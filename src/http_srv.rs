//! Lightweight pure-Rust HTTP/1.1 + zero-buffering chunked SSE server.
//! Uses socket2 for TCP_NODELAY + OS TCP keepalive (20s idle / 5s interval),
//! flate2 for gzip JSON compression, and immediate flush on every SSE frame.
use anyhow::Result;
use crossbeam_channel::Receiver;
use flate2::{Compression, write::GzEncoder};
use serde_json::Value as V;
use socket2::{Domain, Protocol, Socket, TcpKeepalive, Type};
use std::{
    collections::HashMap,
    fs::File,
    io::{BufRead, BufReader, Read, Seek, SeekFrom, Write},
    net::{SocketAddr, TcpListener, TcpStream},
    path::Path,
    sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
    },
    thread,
    time::Duration,
};

pub const MAX_JSON_BODY: usize = 2 * 1024 * 1024;
pub const MAX_CHUNK_BODY: usize = 4 * 1024 * 1024;
pub const MAX_UPLOAD_BODY: usize = 64 * 1024 * 1024;

pub struct HttpRequest {
    pub method: String,
    pub path: String,
    pub query: String,
    pub headers: HashMap<String, String>,
    pub body: Vec<u8>,
    pub remote_ip: String,
}

impl HttpRequest {
    pub fn header(&self, name: &str) -> &str {
        self.headers
            .get(&name.to_ascii_lowercase())
            .map(String::as_str)
            .unwrap_or("")
    }

    pub fn client_ip(&self) -> String {
        let cf = self.header("cf-connecting-ip").trim();
        if !cf.is_empty() {
            return format!("{cf} (远程)");
        }
        let xff = self
            .header("x-forwarded-for")
            .split(',')
            .next()
            .unwrap_or("")
            .trim();
        if !xff.is_empty() {
            return format!("{xff} (远程)");
        }
        self.remote_ip.clone()
    }
}

pub enum HttpOutcome {
    Json {
        status: u16,
        body: Vec<u8>,
    },
    Bytes {
        status: u16,
        content_type: String,
        body: Vec<u8>,
        extra_headers: Vec<(String, String)>,
    },
    File {
        path: String,
        mime: String,
        extra_headers: Vec<(String, String)>,
    },
    Sse {
        initial: Vec<V>,
        rx: Receiver<V>,
        on_close: Box<dyn FnOnce() + Send>,
    },
}

pub fn bind_listener(bind: &str, port: u16) -> Result<(TcpListener, u16)> {
    let make = |p: u16| -> Result<TcpListener> {
        let addr: SocketAddr = format!("{bind}:{p}").parse()?;
        let sock = Socket::new(Domain::IPV4, Type::STREAM, Some(Protocol::TCP))?;
        let _ = sock.set_reuse_address(true);
        sock.bind(&addr.into())?;
        sock.listen(128)?;
        sock.set_nonblocking(true)?;
        Ok(sock.into())
    };
    let listener = make(port).or_else(|_| make(0))?;
    let actual = listener.local_addr()?.port();
    Ok((listener, actual))
}

fn configure_socket(stream: &TcpStream) {
    let _ = stream.set_nodelay(true);
    let _ = stream.set_read_timeout(Some(Duration::from_secs(60)));
    let _ = stream.set_write_timeout(Some(Duration::from_secs(30)));
    let sref = socket2::SockRef::from(stream);
    let _ = sref.set_keepalive(true);
    let ka = TcpKeepalive::new()
        .with_time(Duration::from_secs(20))
        .with_interval(Duration::from_secs(5));
    let _ = sref.set_tcp_keepalive(&ka);
}

pub fn spawn_server<F>(listener: TcpListener, on: Arc<AtomicBool>, handler: F)
where
    F: Fn(HttpRequest) -> HttpOutcome + Send + Sync + 'static,
{
    let handler = Arc::new(handler);
    thread::spawn(move || {
        while on.load(Ordering::Acquire) {
            match listener.accept() {
                Ok((stream, addr)) => {
                    let h = handler.clone();
                    let run = on.clone();
                    thread::spawn(move || handle_connection(stream, addr, h, run));
                }
                Err(ref e) if e.kind() == std::io::ErrorKind::WouldBlock => {
                    thread::sleep(Duration::from_millis(25));
                }
                Err(_) => break,
            }
        }
    });
}

fn reason_phrase(code: u16) -> &'static str {
    match code {
        200 => "OK",
        202 => "Accepted",
        206 => "Partial Content",
        400 => "Bad Request",
        401 => "Unauthorized",
        403 => "Forbidden",
        404 => "Not Found",
        413 => "Payload Too Large",
        503 => "Service Unavailable",
        _ => "OK",
    }
}

fn handle_connection<F>(
    mut stream: TcpStream,
    addr: SocketAddr,
    handler: Arc<F>,
    on: Arc<AtomicBool>,
) where
    F: Fn(HttpRequest) -> HttpOutcome + Send + Sync + 'static,
{
    let _ = stream.set_nonblocking(false);
    configure_socket(&stream);
    let mut reader = BufReader::new(match stream.try_clone() {
        Ok(s) => s,
        Err(_) => return,
    });

    // HTTP/1.1 persistent connection loop (up to 64 requests per socket)
    for _ in 0..64 {
        if !on.load(Ordering::Acquire) {
            break;
        }
        let mut req_line = String::new();
        match reader.read_line(&mut req_line) {
            Ok(0) | Err(_) => break,
            Ok(_) => {}
        }
        let line = req_line.trim_end_matches(['\r', '\n']);
        if line.is_empty() {
            continue;
        }
        let mut parts = line.split_whitespace();
        let method = parts.next().unwrap_or("").to_ascii_uppercase();
        let target = parts.next().unwrap_or("");
        let version = parts.next().unwrap_or("HTTP/1.1");
        if method.is_empty() || target.is_empty() {
            break;
        }

        let mut headers = HashMap::new();
        let mut hdr_count = 0;
        loop {
            let mut hline = String::new();
            match reader.read_line(&mut hline) {
                Ok(0) | Err(_) => return,
                Ok(_) => {}
            }
            let trimmed = hline.trim_end_matches(['\r', '\n']);
            if trimmed.is_empty() {
                break;
            }
            hdr_count += 1;
            if hdr_count > 128 {
                return;
            }
            if let Some((k, v)) = trimmed.split_once(':') {
                headers.insert(k.trim().to_ascii_lowercase(), v.trim().to_owned());
            }
        }

        let (path_raw, query_raw) = target.split_once('?').unwrap_or((target, ""));
        let content_len: usize = headers
            .get("content-length")
            .and_then(|s| s.parse().ok())
            .unwrap_or(0);
        let max_body = if path_raw.ends_with("/upload") {
            MAX_UPLOAD_BODY
        } else if path_raw.ends_with("/upload/chunk") {
            MAX_CHUNK_BODY
        } else {
            MAX_JSON_BODY
        };
        if content_len > max_body {
            let _ = write_simple(&mut stream, 413, "application/json; charset=utf-8", b"{\"error\":\"Payload Too Large\"}", &[], true);
            break;
        }
        let mut body = vec![0u8; content_len];
        if content_len > 0 && reader.read_exact(&mut body).is_err() {
            break;
        }

        let accept_gzip = headers
            .get("accept-encoding")
            .is_some_and(|v| v.to_ascii_lowercase().contains("gzip"));
        let client_wants_close = version == "HTTP/1.0"
            || headers
                .get("connection")
                .is_some_and(|v| v.eq_ignore_ascii_case("close"));
        let range_hdr = headers.get("range").cloned().unwrap_or_default();
        let prefix_sha = headers.get("x-prefix-sha256").cloned().unwrap_or_default();

        let req = HttpRequest {
            method,
            path: path_raw.to_owned(),
            query: query_raw.to_owned(),
            headers,
            body,
            remote_ip: addr.ip().to_string(),
        };

        let outcome = handler(req);
        match outcome {
            HttpOutcome::Json { status, body } => {
                let (data, extra) = maybe_gzip(body, accept_gzip);
                let close = client_wants_close || status >= 400;
                if write_simple(
                    &mut stream,
                    status,
                    "application/json; charset=utf-8",
                    &data,
                    &extra,
                    close,
                )
                .is_err()
                    || close
                {
                    break;
                }
            }
            HttpOutcome::Bytes {
                status,
                content_type,
                body,
                extra_headers,
            } => {
                let close = client_wants_close || status >= 400;
                if write_simple(&mut stream, status, &content_type, &body, &extra_headers, close)
                    .is_err()
                    || close
                {
                    break;
                }
            }
            HttpOutcome::File {
                path,
                mime,
                extra_headers,
            } => {
                let ok = stream_file(
                    &mut stream,
                    Path::new(&path),
                    &mime,
                    &range_hdr,
                    &prefix_sha,
                    &extra_headers,
                    client_wants_close,
                )
                .is_ok();
                if !ok || client_wants_close {
                    break;
                }
            }
            HttpOutcome::Sse {
                initial,
                rx,
                on_close,
            } => {
                serve_sse(&mut stream, initial, rx, on, on_close);
                break;
            }
        }
    }
}

fn maybe_gzip(raw: Vec<u8>, accept_gzip: bool) -> (Vec<u8>, Vec<(String, String)>) {
    if accept_gzip && raw.len() >= 1024 {
        let mut enc = GzEncoder::new(Vec::new(), Compression::fast());
        if enc.write_all(&raw).is_ok()
            && let Ok(compressed) = enc.finish()
            && compressed.len() < raw.len()
        {
            return (
                compressed,
                vec![
                    ("Content-Encoding".into(), "gzip".into()),
                    ("Vary".into(), "Accept-Encoding".into()),
                ],
            );
        }
    }
    (raw, vec![])
}

fn write_simple(
    stream: &mut TcpStream,
    status: u16,
    content_type: &str,
    body: &[u8],
    extra: &[(String, String)],
    close: bool,
) -> std::io::Result<()> {
    let mut head = format!(
        "HTTP/1.1 {status} {}\r\nContent-Type: {content_type}\r\nContent-Length: {}\r\nCache-Control: no-store\r\nX-Content-Type-Options: nosniff\r\nConnection: {}\r\n",
        reason_phrase(status),
        body.len(),
        if close { "close" } else { "keep-alive" }
    );
    for (k, v) in extra {
        head.push_str(k);
        head.push_str(": ");
        head.push_str(v);
        head.push_str("\r\n");
    }
    head.push_str("\r\n");
    stream.write_all(head.as_bytes())?;
    stream.write_all(body)?;
    stream.flush()
}

fn stream_file(
    stream: &mut TcpStream,
    path: &Path,
    mime: &str,
    range_hdr: &str,
    prefix_sha: &str,
    extra: &[(String, String)],
    close: bool,
) -> std::io::Result<()> {
    use sha2::{Digest, Sha256};
    let mut f = File::open(path)?;
    let size = f.metadata()?.len();
    let mut offset = range_hdr
        .trim()
        .strip_prefix("bytes=")
        .and_then(|s| s.strip_suffix('-'))
        .and_then(|s| s.parse::<u64>().ok())
        .filter(|&o| o > 0 && o < size)
        .unwrap_or(0);

    // Match Android ApiClient X-Prefix-SHA256 verified resume
    let mut verified_prefix = false;
    if offset > 0 && prefix_sha.len() == 64 && prefix_sha.chars().all(|c| c.is_ascii_hexdigit()) {
        let mut h = Sha256::new();
        let mut left = offset;
        let mut buf = [0u8; 65536];
        while left > 0 {
            let want = (left as usize).min(buf.len());
            let n = f.read(&mut buf[..want])?;
            if n == 0 {
                break;
            }
            h.update(&buf[..n]);
            left -= n as u64;
        }
        if left == 0 && format!("{:x}", h.finalize()).eq_ignore_ascii_case(prefix_sha) {
            verified_prefix = true;
        } else {
            offset = 0;
            f.seek(SeekFrom::Start(0))?;
        }
    } else if offset > 0 {
        f.seek(SeekFrom::Start(offset))?;
    }

    let status = if offset > 0 { 206 } else { 200 };
    let mut head = format!(
        "HTTP/1.1 {status} {}\r\nContent-Type: {mime}\r\nContent-Length: {}\r\nAccept-Ranges: bytes\r\nCache-Control: no-store\r\nX-Content-Type-Options: nosniff\r\nConnection: {}\r\n",
        reason_phrase(status),
        size - offset,
        if close { "close" } else { "keep-alive" }
    );
    if offset > 0 {
        head.push_str(&format!(
            "Content-Range: bytes {offset}-{}/{size}\r\n",
            size - 1
        ));
        if verified_prefix {
            head.push_str(&format!("X-Prefix-SHA256: {prefix_sha}\r\n"));
        }
    }
    for (k, v) in extra {
        head.push_str(k);
        head.push_str(": ");
        head.push_str(v);
        head.push_str("\r\n");
    }
    head.push_str("\r\n");
    stream.write_all(head.as_bytes())?;
    let mut buf = [0u8; 65536];
    let mut left = size - offset;
    while left > 0 {
        let want = (left as usize).min(buf.len());
        let n = f.read(&mut buf[..want])?;
        if n == 0 {
            break;
        }
        stream.write_all(&buf[..n])?;
        left -= n as u64;
    }
    stream.flush()
}

fn write_chunk(stream: &mut TcpStream, payload: &[u8]) -> std::io::Result<()> {
    if payload.is_empty() {
        return Ok(());
    }
    let header = format!("{:x}\r\n", payload.len());
    stream.write_all(header.as_bytes())?;
    stream.write_all(payload)?;
    stream.write_all(b"\r\n")?;
    stream.flush()
}

fn serve_sse(
    stream: &mut TcpStream,
    initial: Vec<V>,
    rx: Receiver<V>,
    on: Arc<AtomicBool>,
    on_close: Box<dyn FnOnce() + Send>,
) {
    let _ = stream.set_write_timeout(Some(Duration::from_secs(20)));
    let head = concat!(
        "HTTP/1.1 200 OK\r\n",
        "Content-Type: text/event-stream; charset=utf-8\r\n",
        "Transfer-Encoding: chunked\r\n",
        "Cache-Control: no-cache, no-store, no-transform\r\n",
        "Connection: keep-alive\r\n",
        "X-Accel-Buffering: no\r\n\r\n"
    );
    if stream.write_all(head.as_bytes()).is_err() || stream.flush().is_err() {
        on_close();
        return;
    }
    // 2KB immediate anti-buffering padding so Cloudflare / Nginx / Pinggy flushes at 0ms!
    let mut pad = Vec::with_capacity(2070);
    pad.extend_from_slice(b": connected ");
    pad.resize(2060, b' ');
    pad.extend_from_slice(b"\n\n");
    if write_chunk(stream, &pad).is_err() {
        on_close();
        return;
    }
    for ev in initial {
        let etype = ev["type"].as_str().unwrap_or("update");
        let frame = format!("event: {etype}\ndata: {ev}\n\n");
        if write_chunk(stream, frame.as_bytes()).is_err() {
            on_close();
            return;
        }
    }
    while on.load(Ordering::Acquire) {
        match rx.recv_timeout(Duration::from_secs(6)) {
            Ok(ev) => {
                let etype = ev["type"].as_str().unwrap_or("update");
                let frame = format!("event: {etype}\ndata: {ev}\n\n");
                if write_chunk(stream, frame.as_bytes()).is_err() {
                    break;
                }
                if etype == "device_revoked" {
                    break;
                }
            }
            Err(crossbeam_channel::RecvTimeoutError::Timeout) => {
                if write_chunk(stream, b": keepalive\n\n").is_err() {
                    break;
                }
            }
            Err(crossbeam_channel::RecvTimeoutError::Disconnected) => break,
        }
    }
    let _ = stream.write_all(b"0\r\n\r\n");
    let _ = stream.flush();
    on_close();
}

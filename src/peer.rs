//! Android v1 direct AES-256-GCM reliable UDP P2P transport.
//! Features parallel 4-server STUN discovery, 4MB UDP socket buffers, thumbnail memory streaming,
//! dynamic SACK windowing, and STREAM_DONE completion signaling.
use crate::{storage::*, transfer};
use anyhow::{Result, ensure};
use base64::{Engine as _, engine::general_purpose::STANDARD};
use ring::{
    aead::{AES_256_GCM, Aad, LessSafeKey, Nonce, UnboundKey},
    rand::{SecureRandom, SystemRandom},
};
use rusqlite::{Connection, OpenFlags};
use serde_json::{Value as V, json};
use socket2::{Domain, Protocol, Socket, Type};
use std::{
    collections::{BTreeMap, HashMap},
    fs::File,
    io::{Read, Seek, SeekFrom},
    net::{Ipv4Addr, SocketAddr, ToSocketAddrs, UdpSocket},
    sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
    },
    thread,
    time::{Duration, Instant},
};

const CHUNK: u64 = 1200;
const STUN_SERVERS: &[(&str, u16)] = &[
    ("stun.hitv.com", 3478),
    ("stun.chat.bilibili.com", 3478),
    ("stun.miwifi.com", 3478),
    ("stun.l.google.com", 19302),
];

fn be(b: &[u8]) -> u32 {
    u32::from_be_bytes(b[..4].try_into().unwrap())
}

struct Codec {
    sid: u32,
    key: LessSafeKey,
    sequence: u32,
}
impl Codec {
    fn new(sid: u32, key: &[u8]) -> Self {
        Self {
            sid,
            key: LessSafeKey::new(UnboundKey::new(&AES_256_GCM, key).expect("32 byte key")),
            sequence: 0,
        }
    }
    fn nonce(&self, d: u8, n: u32) -> Nonce {
        let mut b = [0; 12];
        b[0] = d;
        b[4..8].copy_from_slice(&self.sid.to_be_bytes());
        b[8..].copy_from_slice(&n.to_be_bytes());
        Nonce::assume_unique_for_key(b)
    }
    fn seal(&mut self, kind: u8, stream: u32, seq: u32, body: &[u8]) -> Option<Vec<u8>> {
        self.sequence = self.sequence.checked_add(1)?;
        let mut packet = vec![0xa7, kind, 1, 0];
        for i in [self.sid, stream, seq, self.sequence] {
            packet.extend(i.to_be_bytes());
        }
        let mut content = body.to_vec();
        self.key
            .seal_in_place_append_tag(
                self.nonce(1, self.sequence),
                Aad::from(&packet),
                &mut content,
            )
            .ok()?;
        packet.extend(content);
        Some(packet)
    }
    fn open(&self, raw: &mut [u8]) -> Option<(u8, u32, u32, Vec<u8>)> {
        if raw.len() < 36 || raw[0] != 0xa7 || raw[2] & 1 != 0 || be(&raw[4..]) != self.sid {
            return None;
        }
        let (head, body) = raw.split_at_mut(20);
        let data = self
            .key
            .open_in_place(self.nonce(0, be(&head[16..])), Aad::from(&*head), body)
            .ok()?;
        Some((head[1], be(&head[8..]), be(&head[12..]), data.to_vec()))
    }
}

pub struct Session(Arc<AtomicBool>);
impl Drop for Session {
    fn drop(&mut self) {
        self.0.store(false, Ordering::Release)
    }
}

enum DownloadSource {
    File(File),
    Memory(Vec<u8>),
}

struct Download {
    src: DownloadSource,
    size: u64,
    total_chunks: u32,
    base: u32,
    cwnd: u32,
    sent: HashMap<u32, Instant>,
    sack: Vec<u8>,
    last: Instant,
    done_sent: bool,
}

struct Upload {
    cid: String,
    key: String,
    base: u32,
    pending: BTreeMap<u32, Vec<u8>>,
    block: u64,
}

fn create_tuned_udp() -> Result<UdpSocket> {
    let sock = Socket::new(Domain::IPV4, Type::DGRAM, Some(Protocol::UDP))?;
    let _ = sock.set_send_buffer_size(4 * 1024 * 1024);
    let _ = sock.set_recv_buffer_size(4 * 1024 * 1024);
    sock.bind(&SocketAddr::from(([0, 0, 0, 0], 0)).into())?;
    Ok(sock.into())
}

#[cfg(test)]
pub fn start(db: &Db, dev: String, b: &V, lan: &str, public: bool) -> Result<(Session, V)> {
    let db_snap = (db.home.clone(), db.cfg.clone(), db.assets.clone());
    start_from_parts(db_snap.0, db_snap.1, db_snap.2, dev, b, lan, public)
}

pub fn start_from_parts(
    home: std::path::PathBuf,
    cfg: V,
    assets: std::path::PathBuf,
    dev: String,
    b: &V,
    lan: &str,
    public: bool,
) -> Result<(Session, V)> {
    let mut key = [0u8; 32];
    SystemRandom::new()
        .fill(&mut key)
        .map_err(|_| anyhow::anyhow!("系统随机源异常"))?;
    let sid = (uuid::Uuid::new_v4().as_u128() as u32 & 0x7fffffff).max(1);
    let socket = create_tuned_udp()?;
    let port = socket.local_addr()?.port();
    let mut candidates = Vec::new();
    if public && !cfg!(test) {
        for addr in stun_parallel(&socket) {
            let pair = json!([addr.ip().to_string(), addr.port()]);
            if !candidates.contains(&pair) {
                candidates.push(pair);
            }
        }
    }
    if let Ok(u) = url::Url::parse(lan)
        && let Some(h) = u.host_str()
    {
        let pair = json!([h, port]);
        if !candidates.contains(&pair) {
            candidates.push(pair);
        }
    }
    let hosts = b["candidates"]
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(|pair| {
            let ip = pair[0].as_str()?.parse::<Ipv4Addr>().ok()?;
            let port = u16::try_from(pair[1].as_u64()?).ok()?;
            if port == 0 || ip.is_broadcast() || ip.is_multicast() || ip.is_unspecified() {
                return None;
            }
            Some(SocketAddr::new(ip.into(), port))
        })
        .take(12)
        .collect::<Vec<_>>();

    let live = Arc::new(AtomicBool::new(true));
    let guard = Session(live.clone());
    let db = Db {
        conn: Connection::open_with_flags(home.join("app.db"), OpenFlags::SQLITE_OPEN_READ_ONLY)?,
        cfg,
        home,
        assets,
    };
    let mut codec = Codec::new(sid, &key);
    socket.set_read_timeout(Some(Duration::from_millis(20)))?;
    thread::spawn(move || {
        let mut last = Instant::now();
        let mut punch = last - Duration::from_secs(1);
        let mut count = 0;
        let mut peer = None;
        let mut downloads = HashMap::<u32, Download>::new();
        let mut uploads = HashMap::<u32, Upload>::new();
        let mut transfers = transfer::Transfers::default();
        let mut results = HashMap::<u32, V>::new();
        let mut raw = [0; 65536];
        while live.load(Ordering::Acquire) && last.elapsed().as_secs() < 240 {
            if peer.is_none() && count < 36 && punch.elapsed().as_millis() > 140 {
                punch = Instant::now();
                count += 1;
                for to in &hosts {
                    if let Some(pkt) = codec.seal(1, 0, 0, b"PUNCH") {
                        let _ = socket.send_to(&pkt, to);
                    }
                }
            }
            if let Ok((n, from)) = socket.recv_from(&mut raw)
                && let Some((kind, stream, seq, plain)) = codec.open(&mut raw[..n])
            {
                last = Instant::now();
                peer = Some(from);
                let mut send = |t, sq, data: &[u8]| {
                    if let Some(packet) = codec.seal(t, stream, sq, data) {
                        let _ = socket.send_to(&packet, from);
                    }
                };
                let body = || serde_json::from_slice::<V>(&plain).unwrap_or(V::Null);
                match kind {
                    1 => send(2, 0, b"ACK"),
                    3 => send(4, seq, &plain),
                    5 => break,
                    10 if downloads.len() < 12 => {
                        let req_v = body();
                        let response = (|| -> Result<V> {
                            let data = transfer::file(&db, &req_v)?;
                            let path = st(&data, "download");
                            let want_thumb = flag(&data, "thumb");
                            let max_w = data["max_w"].as_u64().unwrap_or(960) as u32;
                            let (src, size, mime_s) = if want_thumb
                                && let Some((bytes, tmime)) = transfer::build_thumbnail(path, max_w)
                            {
                                let sz = bytes.len() as u64;
                                (DownloadSource::Memory(bytes), sz, tmime)
                            } else {
                                let file = File::open(path)?;
                                let sz = file.metadata()?.len();
                                (DownloadSource::File(file), sz, transfer::mime(path))
                            };
                            let chunks = size.div_ceil(CHUNK);
                            ensure!(chunks < u32::MAX as u64, "文件过大");
                            downloads.insert(
                                stream,
                                Download {
                                    src,
                                    size,
                                    total_chunks: chunks as u32,
                                    base: 0,
                                    cwnd: 32,
                                    sent: HashMap::new(),
                                    sack: vec![],
                                    last: Instant::now(),
                                    done_sent: false,
                                },
                            );
                            Ok(json!({
                                "ok": true,
                                "name": std::path::Path::new(path).file_name().unwrap_or_default().to_string_lossy(),
                                "chunks": chunks,
                                "size": size,
                                "chunk_size": CHUNK,
                                "mime": mime_s,
                            }))
                        })()
                        .unwrap_or(json!({"ok":false,"code":404,"error":"文件不可用"}));
                        send(11, 0, response.to_string().as_bytes());
                    }
                    13 if plain.len() >= 8 => {
                        if let Some(d) = downloads.get_mut(&stream) {
                            let base = be(&plain);
                            if base >= d.base {
                                if base > d.base {
                                    d.cwnd = (d.cwnd + (base - d.base).min(8)).min(256);
                                }
                                d.base = base;
                                d.sack = plain[8..].to_vec();
                                d.sent.retain(|k, _| *k >= base);
                                d.last = Instant::now();
                            }
                        }
                    }
                    14 | 15 => {
                        downloads.remove(&stream);
                        uploads.remove(&stream);
                    }
                    20 if uploads.len() < 12 => {
                        let v = body();
                        let cid = st(&v, "conv_id");
                        let resp = if let Some(u) = uploads.get(&stream) {
                            json!({"ok":true,"upload_id":u.key})
                        } else if let Ok(res) =
                            transfers.update(&db, cid, "init", &json!({"device":dev,"body":v}))
                        {
                            uploads.insert(
                                stream,
                                Upload {
                                    cid: cid.into(),
                                    key: st(&res, "upload_id").into(),
                                    base: 0,
                                    pending: BTreeMap::new(),
                                    block: v["chunk_size"].as_u64().unwrap_or(CHUNK).clamp(512, CHUNK),
                                },
                            );
                            json!({"ok":true,"upload_id":res["upload_id"]})
                        } else {
                            json!({"ok":false,"error":"无法创建上传"})
                        };
                        send(21, 0, resp.to_string().as_bytes());
                    }
                    12 => {
                        if let Some(u) = uploads.get_mut(&stream) {
                            if seq >= u.base && seq - u.base < 512 && plain.len() as u64 <= u.block {
                                u.pending.insert(seq, plain);
                            }
                            while let Some(data) = u.pending.remove(&u.base) {
                                let req = json!({"device":dev,"body":{"upload_id":u.key,"offset":u.base as u64*u.block,"data":STANDARD.encode(data)}});
                                if transfers.update(&db, &u.cid, "chunk", &req).is_err() {
                                    break;
                                }
                                u.base += 1;
                            }
                            let mut ack = vec![0; 136];
                            ack[..4].copy_from_slice(&u.base.to_be_bytes());
                            ack[4..8].copy_from_slice(&(512 - u.pending.len() as u32).to_be_bytes());
                            for k in u.pending.keys() {
                                let b = (k - u.base) as usize;
                                ack[8 + (b >> 3)] |= 1 << (b & 7);
                            }
                            send(13, 0, &ack);
                        }
                    }
                    22 => {
                        if let Some(u) = uploads.remove(&stream) {
                            let req = json!({"device":dev,"body":{"upload_id":u.key,"sha256":body()["sha256"]}});
                            let val = transfers
                                .update(&db, &u.cid, "finish", &req)
                                .unwrap_or(json!({"ok":false,"error":"文件校验失败"}));
                            if results.len() >= 64 {
                                results.clear();
                            }
                            results.insert(stream, val);
                        }
                        if let Some(v) = results.get(&stream) {
                            send(23, 0, v.to_string().as_bytes());
                        }
                    }
                    _ => {}
                }
            }
            if let Some(to) = peer {
                downloads.retain(|_, d| d.last.elapsed().as_secs() < 60);
                for (stream, d) in &mut downloads {
                    if d.base >= d.total_chunks {
                        if !d.done_sent {
                            d.done_sent = true;
                            if let Some(packet) = codec.seal(14, *stream, d.total_chunks, b"DONE") {
                                let _ = socket.send_to(&packet, to);
                            }
                        }
                        continue;
                    }
                    let win = d.cwnd.min(256);
                    for seq in d.base..d.base.saturating_add(win).min(d.total_chunks) {
                        let i = (seq - d.base) as usize;
                        if d.sack.get(i >> 3).is_some_and(|b| b & (1 << (i & 7)) != 0)
                            || d.sent
                                .get(&seq)
                                .is_some_and(|ts| ts.elapsed().as_millis() < 95)
                        {
                            continue;
                        }
                        let pos = seq as u64 * CHUNK;
                        let len = (d.size - pos).min(CHUNK) as usize;
                        let bytes = match &mut d.src {
                            DownloadSource::Memory(buf) => {
                                let s = pos as usize;
                                buf[s..(s + len).min(buf.len())].to_vec()
                            }
                            DownloadSource::File(f) => {
                                let mut b = vec![0; len];
                                if f.seek(SeekFrom::Start(pos)).is_err() || f.read_exact(&mut b).is_err() {
                                    break;
                                }
                                b
                            }
                        };
                        if let Some(packet) = codec.seal(12, *stream, seq, &bytes) {
                            let _ = socket.send_to(&packet, to);
                        }
                        d.sent.insert(seq, Instant::now());
                    }
                }
            }
        }
    });
    Ok((
        guard,
        json!({"ok":true,"sid":sid,"key":STANDARD.encode(key),"candidates":candidates,"chunk_size":CHUNK,"v":1}),
    ))
}

fn stun_parallel(sock: &UdpSocket) -> Vec<SocketAddr> {
    let mut req = [0u8; 20];
    req[1] = 1;
    req[4..8].copy_from_slice(&0x2112A442u32.to_be_bytes());
    req[8..].copy_from_slice(&uuid::Uuid::new_v4().as_bytes()[..12]);
    let tx_copy = req;
    for &(host, port) in STUN_SERVERS {
        if let Ok(clone) = sock.try_clone() {
            thread::spawn(move || {
                if let Ok(mut it) = (host, port).to_socket_addrs()
                    && let Some(addr) = it.find(SocketAddr::is_ipv4)
                {
                    let _ = clone.send_to(&tx_copy, addr);
                }
            });
        }
    }
    let mut out = Vec::new();
    let deadline = Instant::now() + Duration::from_millis(900);
    let mut buf = [0u8; 1024];
    while Instant::now() < deadline {
        let rem = deadline.saturating_duration_since(Instant::now());
        let _ = sock.set_read_timeout(Some(rem.min(Duration::from_millis(120))));
        let Ok((n, _)) = sock.recv_from(&mut buf) else {
            continue;
        };
        if n < 20 || buf[0] != 0x01 || buf[1] != 0x01 || buf[4..20] != req[4..20] {
            continue;
        }
        let mut i = 20;
        while i + 4 <= n {
            let k = u16::from_be_bytes([buf[i], buf[i + 1]]);
            let len = u16::from_be_bytes([buf[i + 2], buf[i + 3]]) as usize;
            if k == 32 && len >= 8 && i + 12 <= n && buf[i + 5] == 1 {
                let ip = Ipv4Addr::from(be(&buf[i + 8..]) ^ 0x2112A442);
                let port = u16::from_be_bytes([buf[i + 6], buf[i + 7]]) ^ 0x2112;
                let sa = SocketAddr::new(ip.into(), port);
                if port > 0 && !out.contains(&sa) {
                    out.push(sa);
                    break;
                }
            } else if k == 1 && len >= 8 && i + 12 <= n && buf[i + 5] == 1 {
                let ip = Ipv4Addr::new(buf[i + 8], buf[i + 9], buf[i + 10], buf[i + 11]);
                let port = u16::from_be_bytes([buf[i + 6], buf[i + 7]]);
                let sa = SocketAddr::new(ip.into(), port);
                if port > 0 && !out.contains(&sa) {
                    out.push(sa);
                    break;
                }
            }
            i += 4 + len.next_multiple_of(4);
        }
        if !out.is_empty() && Instant::now() + Duration::from_millis(150) < deadline {
            break;
        }
    }
    out
}

#[cfg(test)]
#[path = "peer_test.rs"]
mod peer_test;

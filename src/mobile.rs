//! Android companion controller: zero-buffering HTTP/1.1 + flushed chunked SSE,
//! 3-mode self-healing tunnel manager, exact Android 1.4.3 protocol parity,
//! and off-main-thread execution for slow endpoints (STUN, quota, external history, TTS, thumbnails).
use crate::{
    host::{App, Event},
    http_srv::{self, HttpOutcome, HttpRequest},
    storage::*,
    tunnel::{TunnelConfig, TunnelManager},
};
use anyhow::{Context, Result, bail, ensure};
use base64::{Engine as _, engine::general_purpose::STANDARD};
use crossbeam_channel::{Sender, bounded};
use p256::{
    ecdsa::{Signature, VerifyingKey, signature::Verifier},
    pkcs8::{DecodePublicKey, EncodePublicKey},
};
use rusqlite::params;
use serde_json::{Value as V, json};
use sha2::{Digest, Sha256};
use std::{
    collections::{HashMap, HashSet, VecDeque},
    net::UdpSocket,
    path::{Path, PathBuf},
    sync::{
        Arc, Mutex,
        atomic::{AtomicBool, Ordering},
    },
    time::{Duration, Instant},
};

type Listeners = Arc<Mutex<Vec<(String, Sender<V>)>>>;

pub struct Mobile {
    pub on: Option<Arc<AtomicBool>>,
    pub prefix: String,
    pub lan: String,
    pub port: u16,
    pub(crate) code: String,
    expires: Option<Instant>,
    qr: String,
    qr_payload: String,
    pairs: HashMap<String, (Instant, V)>,
    pub peers: Arc<Mutex<HashMap<String, crate::peer::Session>>>,
    transfers: crate::transfer::Transfers,
    used: HashMap<String, Instant>,
    online: HashMap<String, Instant>,
    clients: Listeners,
    pub tunnel: Arc<TunnelManager>,
    client_msg_cache: VecDeque<((String, String), V)>,
}

impl Default for Mobile {
    fn default() -> Self {
        Self {
            on: None,
            prefix: String::new(),
            lan: String::new(),
            port: 0,
            code: String::new(),
            expires: None,
            qr: String::new(),
            qr_payload: String::new(),
            pairs: HashMap::new(),
            peers: Arc::new(Mutex::new(HashMap::new())),
            transfers: Default::default(),
            used: HashMap::new(),
            online: HashMap::new(),
            clients: Arc::new(Mutex::new(Vec::new())),
            tunnel: Arc::new(TunnelManager::default()),
            client_msg_cache: VecDeque::new(),
        }
    }
}

impl Drop for Mobile {
    fn drop(&mut self) {
        self.stop();
    }
}

fn verify(pem: &str, sig: &str, msg: &[u8]) -> Result<Vec<u8>> {
    let key = VerifyingKey::from_public_key_pem(pem).map_err(|_| anyhow::anyhow!("无效公钥"))?;
    let signature =
        Signature::from_der(&STANDARD.decode(sig.trim())?).map_err(|_| anyhow::anyhow!("无效签名"))?;
    key.verify(msg, &signature)
        .map_err(|_| anyhow::anyhow!("设备签名未通过"))?;
    Ok(key.to_public_key_der()?.as_bytes().to_vec())
}

pub fn pc_name() -> String {
    std::env::var("COMPUTERNAME")
        .or_else(|_| std::env::var("HOSTNAME"))
        .unwrap_or_else(|_| "AI Team".into())
}

pub struct AuthErr {
    pub code: &'static str,
    pub message: &'static str,
}

fn dispatch_http(
    req: HttpRequest,
    prefix: &str,
    tx: &Sender<Event>,
    clients: Listeners,
    peers: Arc<Mutex<HashMap<String, crate::peer::Session>>>,
) -> HttpOutcome {
    let prefix_slash = format!("{prefix}/");
    let Some(route_raw) = req.path.strip_prefix(&prefix_slash) else {
        return HttpOutcome::Json {
            status: 404,
            body: br#"{"error":"Not Found"}"#.to_vec(),
        };
    };
    let route = route_raw.trim_matches('/');
    let params_map = url::form_urlencoded::parse(req.query.as_bytes())
        .into_owned()
        .collect::<HashMap<_, _>>();
    let ip = req.client_ip();
    let hash = format!("{:x}", Sha256::digest(&req.body));

    let mut payload = json!({
        "route": route,
        "params": params_map,
        "method": req.method,
        "device": req.header("X-Device-Id"),
        "nonce": req.header("X-Nonce"),
        "ts": req.header("X-Timestamp"),
        "sig": req.header("X-Signature"),
        "ip": ip,
        "prefix": prefix,
        "hash": hash,
    });

    if route.ends_with("/upload/chunk") || route.ends_with("/upload") {
        let up_id = req.header("X-Upload-Id");
        let offset = req.header("X-Upload-Offset");
        let fname_raw = req.header("X-File-Name");
        let fname = url::form_urlencoded::parse(format!("n={fname_raw}").as_bytes())
            .next()
            .map(|x| x.1.into_owned())
            .unwrap_or_default();
        let q = &payload["params"];
        payload["body"] = json!({
            "data": STANDARD.encode(&req.body),
            "size": req.body.len(),
            "offset": offset.parse::<u64>().ok().or_else(|| st(q, "offset").parse().ok()).unwrap_or(0),
            "name": if fname.is_empty() { st(q, "name") } else { &fname },
            "upload_id": if up_id.is_empty() { st(q, "upload_id") } else { up_id },
        });
    } else if !req.body.is_empty() {
        let Ok(d) = serde_json::from_slice::<V>(&req.body) else {
            return HttpOutcome::Json {
                status: 400,
                body: br#"{"error":"Invalid JSON"}"#.to_vec(),
            };
        };
        payload["body"] = d;
    }

    let (s, r) = bounded(1);
    if tx.send(Event::Mobile(payload, s)).is_err() {
        return HttpOutcome::Json {
            status: 503,
            body: r#"{"error":"服务已关闭"}"#.as_bytes().to_vec(),
        };
    }
    let value = r
        .recv_timeout(Duration::from_secs(20))
        .unwrap_or(json!({"http_status": 503, "error": "服务响应超时"}));

    // Off-main-thread slow actions (never freeze desktop UI or other HTTP requests!)
    if let Some(d) = value.get("_async_tts") {
        return match crate::speech::audio(d) {
            Ok(bytes) => HttpOutcome::Bytes {
                status: 200,
                content_type: "audio/wav".into(),
                body: bytes,
                extra_headers: vec![],
            },
            Err(e) => HttpOutcome::Json {
                status: 503,
                body: json!({"ok": false, "error": e.to_string()}).to_string().into_bytes(),
            },
        };
    }
    if let Some(d) = value.get("_async_quota") {
        let eng = st(d, "engine");
        let cfg = &d["cfg"];
        let home = PathBuf::from(st(d, "home"));
        return match crate::tools::quota(eng, cfg) {
            Ok(res) => {
                if !st(d, "home").is_empty() {
                    let mut cache = crate::tools::load_quota_cache(&home);
                    cache[eng] = res.clone();
                    crate::tools::save_quota_cache(&home, &cache);
                }
                HttpOutcome::Json {
                    status: 200,
                    body: res.to_string().into_bytes(),
                }
            }
            Err(e) => HttpOutcome::Json {
                status: 400,
                body: json!({"ok": false, "error": e.to_string()}).to_string().into_bytes(),
            },
        };
    }
    if let Some(d) = value.get("_async_external") {
        let res = crate::tools::external_list(st(d, "engine"), st(d, "q"), flag(d, "refresh"));
        return HttpOutcome::Json {
            status: 200,
            body: res.to_string().into_bytes(),
        };
    }
    if let Some(d) = value.get("_async_p2p") {
        let dev = st(d, "device").to_owned();
        let home = PathBuf::from(st(d, "home"));
        let assets = PathBuf::from(st(d, "assets"));
        let lan = st(d, "lan").to_owned();
        let public = flag(d, "public");
        return match crate::peer::start_from_parts(
            home,
            d["cfg"].clone(),
            assets,
            dev.clone(),
            &d["body"],
            &lan,
            public,
        ) {
            Ok((sess, resp)) => {
                peers.lock().unwrap().insert(dev, sess);
                HttpOutcome::Json {
                    status: 200,
                    body: resp.to_string().into_bytes(),
                }
            }
            Err(e) => HttpOutcome::Json {
                status: 400,
                body: json!({"ok": false, "error": e.to_string()}).to_string().into_bytes(),
            },
        };
    }
    if let Some(path) = value["download"].as_str() {
        let disp = crate::transfer::content_disposition(path);
        let extra = vec![("Content-Disposition".into(), disp)];
        if flag(&value, "thumb") {
            let max_w = value["max_w"].as_u64().unwrap_or(960) as u32;
            if let Some((bytes, mime_s)) = crate::transfer::build_thumbnail(path, max_w) {
                return HttpOutcome::Bytes {
                    status: 200,
                    content_type: mime_s.into(),
                    body: bytes,
                    extra_headers: extra,
                };
            }
        }
        return HttpOutcome::File {
            path: path.to_owned(),
            mime: crate::transfer::mime(path).into(),
            extra_headers: extra,
        };
    }
    if let Some(dev_id) = value["stream_device"].as_str() {
        let dev_owned = dev_id.to_owned();
        let (s, rx) = bounded(512);
        let s_clone = s.clone();
        clients.lock().unwrap().push((dev_owned.clone(), s));
        let clients_cleanup = clients.clone();
        let initial = vec![json!({"type": "interaction_sync", "interactions": value["requests"]})];
        return HttpOutcome::Sse {
            initial,
            rx,
            on_close: Box::new(move || {
                clients_cleanup
                    .lock()
                    .unwrap()
                    .retain(|(d, sender)| !(d == &dev_owned && sender.same_channel(&s_clone)));
            }),
        };
    }

    let status = value["http_status"]
        .as_u64()
        .or_else(|| value["code"].as_u64())
        .unwrap_or(200) as u16;
    let mut out_val = value;
    if let Some(obj) = out_val.as_object_mut() {
        obj.remove("http_status");
    }
    HttpOutcome::Json {
        status,
        body: out_val.to_string().into_bytes(),
    }
}

impl Mobile {
    pub fn wan_base_url(&self, cfg: &V) -> String {
        if self.on.is_none() {
            return String::new();
        }
        let ts = self.tunnel.snapshot();
        if !ts.origin.is_empty() {
            let clean = ts.origin.trim_end_matches('/');
            return if clean.ends_with(&self.prefix) {
                clean.to_owned()
            } else {
                format!("{clean}{}", self.prefix)
            };
        }
        let custom = st(cfg, "remote_custom_url").trim().trim_end_matches('/');
        if !custom.is_empty() && st(cfg, "remote_tunnel_mode") == "fixed" {
            return if custom.ends_with(&self.prefix) {
                custom.to_owned()
            } else {
                format!("{custom}{}", self.prefix)
            };
        }
        String::new()
    }

    pub fn publish_changes(
        &self,
        db: &Db,
        jobs: &crate::scheduler::Scheduler,
        cid: &str,
    ) -> Result<()> {
        for msg in db.messages(cid, 2)? {
            self.broadcast(json!({
                "type": "message_start",
                "conversation_id": cid,
                "message": msg,
                "running_employee_ids": jobs.running(cid),
                "running_employee_names": jobs.running_names(cid),
                "status_text": jobs.status_text(cid),
            }));
        }
        self.broadcast(json!({
            "type": "queue_updated",
            "conversation_id": cid,
            "queued": jobs.queued(cid),
        }));
        Ok(())
    }

    pub fn broadcast(&self, e: V) {
        self.clients.lock().unwrap().retain(|(_, sender)| {
            match sender.try_send(e.clone()) {
                Ok(()) => true,
                // Keep live SSE client connected even if a burst momentarily fills channel!
                Err(crossbeam_channel::TrySendError::Full(_)) => true,
                Err(crossbeam_channel::TrySendError::Disconnected(_)) => false,
            }
        });
    }

    pub fn online_device_ids(&self) -> HashSet<String> {
        let mut set: HashSet<String> = self
            .clients
            .lock()
            .unwrap()
            .iter()
            .map(|(d, _)| d.clone())
            .collect();
        for (d, t) in &self.online {
            if t.elapsed().as_secs() < 45 {
                set.insert(d.clone());
            }
        }
        set
    }

    pub fn stop(&mut self) {
        if let Some(v) = self.on.take() {
            v.store(false, Ordering::Release);
        }
        self.tunnel.stop();
        if !self.qr.is_empty() {
            let _ = std::fs::remove_file(&self.qr);
        }
        self.peers.lock().unwrap().clear();
        self.clients.lock().unwrap().clear();
        self.qr.clear();
        self.qr_payload.clear();
        self.code.clear();
        self.pairs.clear();
        self.online.clear();
    }

    pub fn view(&self, db: &Db) -> Result<V> {
        let online = self.online_device_ids();
        let mut devices = db.rows(
            "SELECT device_id AS id,device_name AS name,brand,model,os_version,key_fingerprint,status,last_ip,paired_at,last_seen FROM trusted_devices ORDER BY status='trusted' DESC,last_seen DESC",
            [],
        )?;
        for d in &mut devices {
            let id_s = st(d, "id").to_owned();
            d["online"] = json!(online.contains(&id_s));
            let hw = format!("{} {} · Android {}", st(d, "brand"), st(d, "model"), st(d, "os_version"))
                .trim()
                .to_owned();
            d["hardware"] = json!(hw);
        }
        let pairs = self
            .pairs
            .iter()
            .filter(|(_, (t, v))| t.elapsed().as_secs() < 180 && v["status"] == "pending")
            .map(|(key, (_, v))| {
                json!({
                    "id": key,
                    "name": v["device_name"],
                    "ip": v["ip"],
                    "android_id": v["android_id"],
                    "fingerprint": v["key_fingerprint"],
                    "hardware": format!("{} {} · Android {}", st(v, "brand"), st(v, "model"), st(v, "os_version")),
                })
            })
            .collect::<Vec<_>>();
        let ts = self.tunnel.snapshot();
        let wan = self.wan_base_url(&db.cfg);
        Ok(json!({
            "remote": self.on.is_some(),
            "devices": devices,
            "pairs": pairs,
            "qr": self.qr,
            "qr_payload": self.qr_payload,
            "pair_code": self.code,
            "lan_url": self.lan,
            "wan_url": wan,
            "wan": ts.active || !wan.is_empty(),
            "tunnel_active": ts.active,
            "tunnel_kind": ts.kind,
            "tunnel_status": ts.status,
            "tunnel_error": ts.error,
            "tunnel_mode": db.cfg["remote_tunnel_mode"],
        }))
    }

    pub fn refresh_qr(&mut self, db: &Db) -> Result<()> {
        ensure!(self.on.is_some(), "请先开启远程服务");
        if self.code.is_empty() || self.expires.is_none_or(|e| e <= Instant::now() + Duration::from_secs(30)) {
            self.code = format!("{:06}", 100000 + (uuid::Uuid::new_v4().as_u128() % 900000));
            self.expires = Some(Instant::now() + Duration::from_secs(600));
        }
        let wan = self.wan_base_url(&db.cfg);
        let payload = json!({"v": 1, "pc": pc_name(), "lan": self.lan, "wan": wan, "code": self.code});
        self.qr_payload = payload.to_string();
        let code = qrcode::QrCode::new(self.qr_payload.as_bytes())?;
        let side = code.width() as u32;
        let im = image::GrayImage::from_fn((side + 8) * 5, (side + 8) * 5, |x, y| {
            let (xx, yy) = (x / 5, y / 5);
            let dark = (4..side + 4).contains(&xx)
                && (4..side + 4).contains(&yy)
                && code[((xx - 4) as usize, (yy - 4) as usize)] == qrcode::Color::Dark;
            image::Luma([if dark { 0 } else { 255 }])
        });
        let name = db.home.join(format!("pair-{}.png", &id()[..10]));
        im.save(&name)?;
        if !self.qr.is_empty() {
            let _ = std::fs::remove_file(&self.qr);
        }
        self.qr = name.to_string_lossy().into();
        Ok(())
    }

    pub fn start_server(&mut self, db: &Db, tx: Sender<Event>) -> Result<()> {
        if self.on.is_some() {
            return Ok(());
        }
        let port = db.cfg["remote_port"].as_u64().unwrap_or(18765) as u16;
        let bind = if cfg!(test) || db.home.ends_with("native-test") {
            "127.0.0.1"
        } else {
            "0.0.0.0"
        };
        let (listener, actual_port) = http_srv::bind_listener(bind, port)?;
        self.port = actual_port;
        let shared_prefix = st(&db.cfg, "remote_prefix").trim();
        let prefix = if shared_prefix.starts_with('/') && shared_prefix.len() >= 8 {
            shared_prefix.to_owned()
        } else {
            db.conn
                .query_row("SELECT value FROM settings WHERE key='native_prefix'", [], |r| {
                    r.get::<_, String>(0)
                })
                .ok()
                .filter(|s| s.starts_with('/') && s.len() >= 8)
                .unwrap_or_else(|| format!("/{}", &id()[..12]))
        };
        db.conn.execute(
            "INSERT OR REPLACE INTO settings VALUES('native_prefix',?)",
            [&prefix],
        )?;
        let ip = if bind == "127.0.0.1" {
            "127.0.0.1".to_string()
        } else {
            UdpSocket::bind("0.0.0.0:0")
                .and_then(|s| {
                    s.connect("192.0.2.1:9")?;
                    Ok(s.local_addr()?.ip().to_string())
                })
                .unwrap_or_else(|_| "127.0.0.1".into())
        };
        self.prefix = prefix.clone();
        self.lan = format!("http://{ip}:{}{prefix}", self.port);
        let on = Arc::new(AtomicBool::new(true));
        self.on = Some(on.clone());
        self.code.clear();
        self.refresh_qr(db)?;
        let clients = self.clients.clone();
        let peers = self.peers.clone();
        http_srv::spawn_server(listener, on, move |req| {
            dispatch_http(req, &prefix, &tx, clients.clone(), peers.clone())
        });
        Ok(())
    }

    pub fn start_tunnel(&mut self, db: &Db, tx: Sender<Event>) -> Result<()> {
        ensure!(self.on.is_some(), "远程服务未启动");
        let mode = {
            let m = st(&db.cfg, "remote_tunnel_mode");
            if !m.is_empty() {
                m.to_owned()
            } else if !st(&db.cfg, "remote_custom_url").is_empty()
                && !st(&db.cfg, "remote_ssh_target").is_empty()
            {
                "ssh".into()
            } else if !st(&db.cfg, "remote_custom_url").is_empty() {
                "fixed".into()
            } else {
                "auto".into()
            }
        };
        let cfg = TunnelConfig {
            local_port: self.port,
            ping_path: format!("{}/api/ping", self.prefix),
            mode,
            custom_url: st(&db.cfg, "remote_custom_url").to_owned(),
            ssh_target: st(&db.cfg, "remote_ssh_target").to_owned(),
            ssh_key: st(&db.cfg, "remote_ssh_key").to_owned(),
            ssh_remote_port: db.cfg["remote_ssh_remote_port"].as_u64().unwrap_or(18765) as u16,
            home: db.home.clone(),
        };
        self.tunnel.start(
            cfg,
            Arc::new(move || {
                let _ = tx.send(Event::TunnelChanged);
            }),
        );
        Ok(())
    }

    pub fn command(&mut self, db: &mut Db, d: &V, tx: Sender<Event>) -> Result<()> {
        let arg = st(d, "arg");
        match st(d, "op") {
            "mobile" if self.on.is_some() => {
                self.stop();
                db.cfg["remote_enabled"] = json!(false);
                db.cfg["remote_tunnel_enabled"] = json!(false);
                db.cfg["remote_user_disabled"] = json!(true);
                db.save_cfg()?;
            }
            "mobile" => {
                self.start_server(db, tx)?;
                db.cfg["remote_enabled"] = json!(true);
                db.cfg["remote_user_disabled"] = json!(false);
                db.save_cfg()?;
            }
            "qr" => {
                self.code.clear();
                self.refresh_qr(db)?;
            }
            "pair" => {
                let (t, v) = self.pairs.get_mut(arg).context("请求已过期")?;
                ensure!(
                    t.elapsed().as_secs() < 180 && v["status"] == "pending",
                    "请求已过期"
                );
                if flag(d, "approve") {
                    db.conn.execute(
                        "INSERT OR REPLACE INTO trusted_devices(device_id,android_id,device_name,brand,manufacturer,model,os_version,sdk_int,abi,app_version,public_key_pem,key_fingerprint,status,last_ip,paired_at,last_seen) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,'trusted',?,?,?)",
                        params![
                            st(v, "device_id"),
                            st(v, "android_id"),
                            st(v, "device_name"),
                            st(v, "brand"),
                            st(v, "manufacturer"),
                            st(v, "model"),
                            st(v, "os_version"),
                            v["sdk_int"].as_i64().unwrap_or(0),
                            st(v, "abi"),
                            st(v, "app_version"),
                            st(v, "pem"),
                            st(v, "key_fingerprint"),
                            st(v, "ip"),
                            now(),
                            now()
                        ],
                    )?;
                    v["status"] = json!("approved");
                    self.online.insert(st(v, "device_id").to_owned(), Instant::now());
                    self.code.clear();
                    let _ = self.refresh_qr(db);
                } else {
                    v["status"] = json!("rejected");
                }
            }
            "revoke" => {
                self.peers.lock().unwrap().remove(arg);
                self.online.remove(arg);
                db.set_trusted_device_status(arg, "revoked")?;
                for (dev, sender) in self.clients.lock().unwrap().iter() {
                    if dev == arg {
                        let _ = sender.try_send(json!({"type": "device_revoked", "device_id": arg}));
                    }
                }
                self.clients
                    .lock()
                    .unwrap()
                    .retain(|(device, _)| device != arg);
            }
            "restore_device" => {
                db.set_trusted_device_status(arg, "trusted")?;
            }
            "delete_device" => {
                self.peers.lock().unwrap().remove(arg);
                self.online.remove(arg);
                db.delete_trusted_device(arg)?;
                self.clients
                    .lock()
                    .unwrap()
                    .retain(|(device, _)| device != arg);
            }
            "rename_device" => {
                db.rename_trusted_device(arg, st(d, "name"))?;
            }
            "tunnel" => {
                ensure!(self.on.is_some(), "远程服务未启动");
                let ts = self.tunnel.snapshot();
                if ts.active || !ts.status.is_empty() {
                    self.tunnel.stop();
                    db.cfg["remote_tunnel_enabled"] = json!(false);
                    db.save_cfg()?;
                    self.refresh_qr(db)?;
                } else {
                    self.start_tunnel(db, tx)?;
                    db.cfg["remote_tunnel_enabled"] = json!(true);
                    db.save_cfg()?;
                }
            }
            "restart_tunnel" => {
                ensure!(self.on.is_some(), "远程服务未启动");
                self.start_tunnel(db, tx)?;
                db.cfg["remote_tunnel_enabled"] = json!(true);
                db.save_cfg()?;
            }
            "tunnel_mode" => {
                ensure!(matches!(arg, "auto" | "fixed" | "ssh"), "未知隧道模式");
                db.cfg["remote_tunnel_mode"] = json!(arg);
                db.save_cfg()?;
            }
            _ => bail!("未知手机操作"),
        }
        Ok(())
    }

    pub(crate) fn auth(&mut self, r: &V, db: &Db) -> std::result::Result<V, AuthErr> {
        let (dev_id, ts, nonce, sig) = (st(r, "device"), st(r, "ts"), st(r, "nonce"), st(r, "sig"));
        if dev_id.is_empty() || ts.is_empty() || nonce.is_empty() || sig.is_empty() {
            return Err(AuthErr {
                code: "AUTH_HEADERS_MISSING",
                message: "缺少设备身份认证头",
            });
        }
        let Ok(ts_val) = ts.parse::<i64>() else {
            return Err(AuthErr {
                code: "CLOCK_SKEW",
                message: "时间戳无效",
            });
        };
        if nonce.len() >= 256 || chrono::Utc::now().timestamp().abs_diff(ts_val) > 600 {
            return Err(AuthErr {
                code: "CLOCK_SKEW",
                message: "设备时间偏差过大，请检查手机系统时间",
            });
        }
        let Ok(d) = db.one("SELECT * FROM trusted_devices WHERE device_id=?", [dev_id]) else {
            return Err(AuthErr {
                code: "DEVICE_UNKNOWN",
                message: "设备未配对或已被移除，请在电脑端重新扫码配对",
            });
        };
        if st(&d, "status") != "trusted" {
            return Err(AuthErr {
                code: "DEVICE_REVOKED",
                message: "该手机设备已被电脑端吊销信任权限",
            });
        }
        let method = st(r, "method").to_ascii_uppercase();
        let route = st(r, "route");
        let canonical = format!("{method}\n{route}\n{ts}\n{nonce}\n{}", st(r, "hash"));
        if verify(st(&d, "public_key_pem"), sig, canonical.as_bytes()).is_err() {
            return Err(AuthErr {
                code: "BAD_SIGNATURE",
                message: "设备密钥签名验证失败",
            });
        }
        // Strict single-use nonces on POST; tolerate transparent OkHttp/Cloudflare GET retries within 20s!
        let nonce_key = format!("{dev_id}:{method}:{route}:{nonce}");
        if self.used.len() > 512 {
            self.used.retain(|_, t| t.elapsed().as_secs() < 660);
        }
        if let Some(prev) = self.used.get(&nonce_key) {
            if method != "GET" || prev.elapsed().as_secs() > 20 {
                return Err(AuthErr {
                    code: "NONCE_REPLAY",
                    message: "重复请求被拒绝",
                });
            }
        } else {
            self.used.insert(nonce_key, Instant::now());
        }
        let need_touch = self
            .online
            .get(dev_id)
            .is_none_or(|t| t.elapsed().as_secs() > 30);
        self.online.insert(dev_id.to_owned(), Instant::now());
        if need_touch {
            let _ = db.touch_trusted_device(dev_id, st(r, "ip"));
        }
        Ok(d)
    }
}

pub fn handle(a: &mut App, r: V) -> Result<V> {
    let route = st(&r, "route");
    let b = &r["body"];
    let method = st(&r, "method");
    let m = &mut a.mobile;
    ensure!(
        m.on.is_some() && st(&r, "prefix") == m.prefix,
        "远程服务未开启"
    );

    // 1. Public pairing & health endpoints
    match (method, route) {
        ("GET", "api/ping") => return Ok(json!({"ok": true, "v": 1, "pc": pc_name()})),
        ("POST", "api/pair/request") => {
            let code = st(b, "pair_code");
            let dev_info = &b["device"];
            let android = st(dev_info, "android_id");
            let pem = st(b, "public_key_pem").trim();
            if code.is_empty()
                || code != m.code
                || android.is_empty()
                || m.expires.is_none_or(|exp| exp <= Instant::now())
            {
                return Ok(json!({"http_status": 403, "error": "配对码已过期或无效，请在电脑端刷新二维码后重扫"}));
            }
            let Ok(der) = verify(
                pem,
                st(b, "signature"),
                format!("PAIR\n{code}\n{android}").as_bytes(),
            ) else {
                return Ok(json!({"http_status": 403, "error": "设备密钥签名校验失败"}));
            };
            let did = format!(
                "{:x}",
                Sha256::digest([android.as_bytes(), b"|", &der].concat())
            )[..32]
                .to_owned();
            let fp = Sha256::digest(&der)[..16]
                .iter()
                .map(|x| format!("{x:02X}"))
                .collect::<Vec<_>>()
                .join(":");
            // Fast-path: if exact hardware + Keystore public key is already trusted, approve immediately!
            if let Ok(existing) = a.db.one(
                "SELECT device_name,public_key_pem,status FROM trusted_devices WHERE device_id=?",
                [&did],
            ) && st(&existing, "status") == "trusted"
                && st(&existing, "public_key_pem").trim() == pem
            {
                let _ = a.db.touch_trusted_device(&did, st(&r, "ip"));
                m.online.insert(did.clone(), Instant::now());
                return Ok(json!({
                    "status": "approved",
                    "device_id": did,
                    "key_fingerprint": fp,
                    "pc": pc_name(),
                    "device_name": existing["device_name"],
                }));
            }
            let req = id();
            m.pairs.retain(|_, (t, _)| t.elapsed().as_secs() < 300);
            ensure!(m.pairs.len() < 16, "配对请求过多");
            m.pairs.insert(
                req.clone(),
                (
                    Instant::now(),
                    json!({
                        "device_id": did,
                        "device_name": dev_info["device_name"],
                        "brand": dev_info["brand"],
                        "manufacturer": dev_info["manufacturer"],
                        "model": dev_info["model"],
                        "os_version": dev_info["os_version"],
                        "sdk_int": dev_info["sdk_int"],
                        "abi": dev_info["abi"],
                        "app_version": dev_info["app_version"],
                        "ip": r["ip"],
                        "android_id": android,
                        "pem": pem,
                        "key_fingerprint": fp,
                        "status": "pending",
                    }),
                ),
            );
            // Wake desktop window from tray and jump straight to Mobile pairing confirmation!
            let _ = a.window.show(&a.db.assets, &a.db.home);
            a.window.emit(json!({"type": "page", "page": "mobile"}));
            return Ok(json!({
                "http_status": 202,
                "status": "pending",
                "req_id": req,
                "device_id": did,
                "key_fingerprint": fp,
                "pc": pc_name(),
            }));
        }
        ("GET", "api/pair/status") => {
            let Some((t, v)) = m.pairs.get(st(&r["params"], "req_id")) else {
                return Ok(json!({"http_status": 404, "status": "expired", "error": "配对请求已失效"}));
            };
            return Ok(json!({
                "device_id": v["device_id"],
                "device_name": v["device_name"],
                "pc": pc_name(),
                "key_fingerprint": v["key_fingerprint"],
                "status": if t.elapsed().as_secs() > 180 && v["status"] == "pending" {
                    "expired"
                } else {
                    st(v, "status")
                },
            }));
        }
        _ => {}
    }

    // 2. ECDSA-authenticated routes
    let dev = match m.auth(&r, &a.db) {
        Ok(d) => d,
        Err(err) => {
            return Ok(json!({
                "http_status": 401,
                "code": err.code,
                "error": err.message,
            }));
        }
    };

    let segments = route.split('/').collect::<Vec<_>>();
    let requests = a.jobs.requests();
    match (method, segments.as_slice()) {
        ("POST", ["api", "p2p", "handshake"]) => {
            // Execute STUN + socket creation off the main event thread!
            return Ok(json!({
                "_async_p2p": {
                    "device": dev["device_id"],
                    "home": a.db.home,
                    "assets": a.db.assets,
                    "cfg": a.db.cfg,
                    "body": b,
                    "lan": a.mobile.lan,
                    "public": !a.mobile.wan_base_url(&a.db.cfg).is_empty(),
                }
            }));
        }
        ("GET", ["api", "tts", "voices"]) => return crate::speech::voices(),
        ("POST", ["api", "tts"]) => return Ok(json!({"_async_tts": b})),
        ("GET", ["api", "fs", "list"]) => return crate::transfer::browse(&a.db, &r["params"]),
        ("GET", ["api", "files"]) => return crate::transfer::file(&a.db, &r["params"]),
        ("POST", ["api", "conversations", cid, "upload", op]) => {
            return a.mobile.transfers.update(&a.db, cid, op, &r);
        }
        ("POST", ["api", "conversations", cid, "upload"]) => {
            return a.mobile.transfers.update(&a.db, cid, "single", &r);
        }
        ("GET", ["api", "external", "list"]) => {
            return Ok(json!({
                "_async_external": {
                    "engine": st(&r["params"], "engine"),
                    "q": st(&r["params"], "q"),
                    "refresh": matches!(st(&r["params"], "refresh"), "1" | "true" | "yes"),
                }
            }));
        }
        ("POST", ["api", "external", "open"]) => {
            let cid = crate::tools::import(&a.db, b)?;
            a.mobile
                .broadcast(json!({"type": "conversation_created", "conversation_id": cid}));
            return Ok(json!({"ok": true, "conversation_id": cid}));
        }
        ("POST", ["api", "employees", eid, "quota"]) => {
            let emp = a.db.one("SELECT engine FROM employees WHERE id=?", [eid])?;
            let eng = st(&emp, "engine");
            let force = matches!(st(&r["params"], "force"), "1" | "true") || flag(b, "force");
            if !force
                && a.quota_cache.get(eng).is_some_and(|v| v["ok"] == true)
                && chrono::Utc::now().timestamp() - a.quota_cache[eng]["fetched_at"].as_i64().unwrap_or(0) < 180
            {
                return Ok(a.quota_cache[eng].clone());
            }
            return Ok(json!({
                "_async_quota": {
                    "engine": emp["engine"],
                    "cfg": a.db.cfg,
                    "home": a.db.home,
                }
            }));
        }
        ("GET", ["api", "stream"]) => {
            return Ok(json!({"stream_device": dev["device_id"], "requests": requests}));
        }
        ("GET", ["api", "bootstrap"]) => {
            let p = a.db.context(&a.current)?;
            let mut projects = a.chats()?;
            for proj in &mut projects {
                proj["conversations"] = proj["chats"].take();
            }
            let mut emps = a.db.members(&p)?;
            let det = crate::tools::detect_all_engines(&a.db.cfg);
            let sim = flag(&a.db.cfg, "simulation_mode");
            for e in &mut emps {
                let eng = st(e, "engine").to_owned();
                let av_path = st(e, "avatar").to_owned();
                e["avatar"] = json!(crate::tools::encode_avatar_data_uri(Path::new(&av_path)));
                e["available"] = json!(sim || flag(&det["engines"][&eng], "available"));
                e["effort_labels"] = json!({"off":"关闭","low":"低","medium":"中","high":"高","xhigh":"极高","max":"最高"});
            }
            let user_av = {
                let p_str = st(&a.db.cfg, "user_avatar_path");
                if !p_str.is_empty() {
                    crate::tools::encode_avatar_data_uri(Path::new(p_str))
                } else {
                    String::new()
                }
            };
            return Ok(json!({
                "ok": true,
                "pc_name": pc_name(),
                "user_name": a.db.cfg["user_name"],
                "user_avatar": user_av,
                "active_conv_id": a.current,
                "device": {
                    "device_id": dev["device_id"],
                    "device_name": dev["device_name"],
                    "key_fingerprint": dev["key_fingerprint"],
                },
                "projects": projects,
                "employees": emps,
                "tts": crate::speech::voices().unwrap_or_else(|_| json!({"ok":true,"available":false,"voices":[]})),
                "pending_interactions": requests,
            }));
        }
        ("GET", ["api", "conversations", cid, "messages"]) => {
            let mut messages = a.db.messages(cid, 500)?;
            for msg in &mut messages {
                a.jobs.overlay(msg);
            }
            let mut c = a.db.one("SELECT * FROM conversations WHERE id=?", [cid])?;
            let proj = a.db.context(cid).unwrap_or_else(|_| json!({}));
            let summ = a.db.mobile_summary(cid).unwrap_or_else(|_| json!({}));
            c["project_name"] = proj["name"].clone();
            c["workdir"] = proj["workdir"].clone();
            c["busy"] = json!(a.jobs.busy(cid));
            c["running_employee_ids"] = json!(a.jobs.running(cid));
            c["running_employee_names"] = json!(a.jobs.running_names(cid));
            c["live_steerable_ids"] = json!(a.jobs.live_steerable(cid));
            c["status_text"] = json!(a.jobs.status_text(cid));
            c["queued"] = json!(a.jobs.queued(cid));
            c["last_seq"] = summ["last_seq"].clone();
            c["last_done_agent_seq"] = summ["last_done_agent_seq"].clone();
            c["done_agent_seqs"] = summ["done_agent_seqs"].clone();
            return Ok(json!({
                "ok": true,
                "conversation": c,
                "messages": messages,
                "pending_interactions": requests,
            }));
        }
        ("GET", ["api", "interactions", "pending"]) => {
            let filter_cid = st(&r["params"], "conv_id");
            let list: Vec<V> = if filter_cid.is_empty() {
                requests
            } else {
                requests
                    .into_iter()
                    .filter(|x| st(x, "conversation_id") == filter_cid)
                    .collect()
            };
            return Ok(json!({"ok": true, "interactions": list}));
        }
        ("POST", ["api", "projects", pid, "conversations"]) => {
            let title = b["title"].as_str().unwrap_or("新对话");
            let cid = a.db.chat(pid, title)?;
            a.mobile.broadcast(json!({
                "type": "conversation_created",
                "project_id": pid,
                "conversation_id": cid,
            }));
            return Ok(json!({"ok": true, "conversation_id": cid, "title": title}));
        }
        ("POST", ["api", "conversations", cid, "send"]) => {
            let client_msg_id = st(b, "client_msg_id").trim().to_owned();
            if !client_msg_id.is_empty()
                && let Some((_, prev)) = a
                    .mobile
                    .client_msg_cache
                    .iter()
                    .find(|((c, m), _)| c == cid && m == &client_msg_id)
            {
                return Ok(prev.clone());
            }
            a.jobs.enqueue(
                &a.db,
                cid,
                &json!({
                    "op": "send",
                    "arg": b["text"],
                    "files": b["attachments"],
                    "mode": b["mode"],
                    "voice_mode": flag(b, "voice_mode"),
                    "user_meta": format!("来自 {}", st(&dev, "device_name")),
                }),
                &a.tx,
            )?;
            a.mobile.publish_changes(&a.db, &a.jobs, cid)?;
            let res = json!({
                "ok": true,
                "queued": b["mode"] == "queue" && a.jobs.busy(cid),
            });
            if !client_msg_id.is_empty() {
                a.mobile
                    .client_msg_cache
                    .push_back((((*cid).to_owned(), client_msg_id), res.clone()));
                while a.mobile.client_msg_cache.len() > 256 {
                    a.mobile.client_msg_cache.pop_front();
                }
            }
            return Ok(res);
        }
        ("POST", ["api", "conversations", cid, "read"]) => {
            a.db.conn
                .execute("UPDATE conversations SET unread=0 WHERE id=?", [cid])?;
            a.mobile
                .broadcast(json!({"type": "conv_read", "conversation_id": cid, "unread": 0}));
        }
        ("POST", ["api", "conversations", cid, "stop"]) => {
            a.jobs.stop(cid);
            a.mobile
                .broadcast(json!({"type": "batch_done", "conversation_id": cid}));
        }
        ("POST", ["api", "conversations", cid, "retry"]) => {
            a.jobs
                .enqueue(&a.db, cid, &json!({"op": "retry", "arg": b["message_id"]}), &a.tx)?;
            a.mobile.publish_changes(&a.db, &a.jobs, cid)?;
        }
        ("POST", ["api", "conversations", cid, "queue", op])
            if matches!(*op, "promote" | "cancel") =>
        {
            a.jobs
                .queued_action(&a.db, st(b, "queue_id"), *op == "promote", &a.tx)?;
            a.mobile.publish_changes(&a.db, &a.jobs, cid)?;
        }
        ("POST", ["api", "interactions", req, "respond"]) => {
            a.jobs.answer(req, b.clone())?;
            a.mobile
                .broadcast(json!({"type": "interaction_resolved", "interaction_id": req}));
        }
        ("POST", ["api", "employees", eid, "config"]) => {
            a.command(json!({
                "op": "employee",
                "arg": eid,
                "model": b["model"],
                "effort": b["effort"],
                "codex_speed": b["codex_speed"],
                "permission": b["permission_mode"],
            }))?;
            if let Ok(p) = a.db.context(&a.current)
                && let Ok(emps) = a.db.members(&p)
            {
                a.mobile
                    .broadcast(json!({"type": "employees_updated", "employees": emps}));
            }
        }
        _ => return Ok(json!({"http_status": 404, "error": "未启用的接口"})),
    }
    Ok(json!({"ok": true}))
}

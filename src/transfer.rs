//! Scoped file browsing, image thumbnail cache, chunked/single uploads, and download helpers
//! for paired Android devices. Upload names cannot select a parent directory.
use crate::storage::*;
use anyhow::{Context, Result, bail, ensure};
use base64::{Engine as _, engine::general_purpose::STANDARD};
use serde_json::{Value as V, json};
use sha2::{Digest, Sha256};
use std::{
    collections::{HashMap, HashSet},
    fs::{self, OpenOptions},
    io::{Cursor, Read, Seek, SeekFrom, Write},
    path::{Path, PathBuf},
    sync::{Mutex, OnceLock},
    time::{Instant, UNIX_EPOCH},
};

struct Upload {
    file: PathBuf,
    final_path: PathBuf,
    device: String,
    cid: String,
    size: u64,
    at: Instant,
}
impl Drop for Upload {
    fn drop(&mut self) {
        let _ = fs::remove_file(&self.file);
    }
}

#[derive(Default)]
pub struct Transfers {
    items: HashMap<String, Upload>,
}

fn safe(path: &str) -> Result<PathBuf> {
    let clean = crate::tools::clean_link_path(path);
    ensure!(
        !clean.starts_with(r"\\") && !clean.starts_with("//") && Path::new(&clean).is_absolute(),
        "请选择本机绝对路径"
    );
    Ok(fs::canonicalize(clean)?)
}

fn show(path: &Path) -> String {
    let path = path.to_string_lossy();
    path.strip_prefix(r"\\?\").unwrap_or(&path).to_owned()
}

fn static_agent_roots(db: &Db) -> Vec<PathBuf> {
    let h = crate::engines::home();
    let cands = vec![
        db.home.join("attachments"),
        db.home.join("math_cache"),
        h.join(".codex/generated_images"),
        h.join(".gemini"),
    ];
    cands
        .into_iter()
        .filter_map(|p| safe(&p.to_string_lossy()).ok())
        .collect()
}

fn project_roots(db: &Db) -> Result<Vec<PathBuf>> {
    let mut roots = vec![db.home.join("attachments")];
    for p in db.rows("SELECT workdir,extra_workdirs FROM projects", [])? {
        roots.push(PathBuf::from(st(&p, "workdir")));
        roots.extend(array(&p, "extra_workdirs").into_iter().map(PathBuf::from));
    }
    let mut out = Vec::new();
    let mut seen = HashSet::new();
    for r in roots {
        if let Ok(canon) = safe(&r.to_string_lossy()) {
            let k = norm_path_key(&show(&canon));
            if seen.insert(k) {
                out.push(canon);
            }
        }
    }
    Ok(out)
}

fn authorize(db: &Db, path: &str, conv_id: &str) -> Result<PathBuf> {
    let cleaned = crate::tools::clean_link_path(path);
    let cand = PathBuf::from(&cleaned);
    let p = if cand.is_absolute() {
        safe(&cleaned)?
    } else {
        // Resolve relative path against project workdirs
        let mut found = None;
        for r in project_roots(db)? {
            let attempt = r.join(&cand);
            if let Ok(c) = fs::canonicalize(&attempt)
                && c.starts_with(&r)
            {
                found = Some(c);
                break;
            }
        }
        found.context("文件不存在")?
    };
    if flag(&db.cfg, "native_full_files")
        || project_roots(db)?.iter().any(|b| p.starts_with(b))
        || static_agent_roots(db).iter().any(|b| p.starts_with(b))
    {
        return Ok(p);
    }
    // Also allow files explicitly referenced in this conversation's messages/attachments
    if !conv_id.is_empty()
        && let Ok(msgs) = db.messages(conv_id, 200)
    {
        let target_key = norm_path_key(&show(&p));
        for m in msgs {
            for att in array(&m, "attachments") {
                if norm_path_key(&att) == target_key {
                    return Ok(p);
                }
            }
            if let Some(tl) = m["timeline"].as_array() {
                for img in crate::timeline::extract_timeline_images(tl) {
                    if norm_path_key(&img) == target_key {
                        return Ok(p);
                    }
                }
            }
            if st(&m, "content").to_lowercase().contains(&target_key) {
                return Ok(p);
            }
        }
    }
    bail!("远程浏览限于项目和附件目录")
}

fn build_breadcrumbs(p: &Path) -> Vec<V> {
    let mut crumbs = vec![json!({"label": "主机", "path": ""})];
    let mut acc = PathBuf::new();
    for (idx, comp) in p.components().enumerate() {
        acc.push(comp.as_os_str());
        let lbl = comp.as_os_str().to_string_lossy();
        let clean_lbl = if idx == 0 {
            lbl.trim_end_matches(['\\', '/']).to_owned()
        } else {
            lbl.into_owned()
        };
        if !clean_lbl.is_empty() {
            crumbs.push(json!({"label": clean_lbl, "path": show(&acc)}));
        }
    }
    crumbs
}

fn list_drives() -> Vec<V> {
    let mut drives = Vec::new();
    #[cfg(windows)]
    {
        use windows_sys::Win32::Storage::FileSystem::{GetDiskFreeSpaceExW, GetLogicalDrives};
        let mask = unsafe { GetLogicalDrives() };
        for i in 0..26u32 {
            if mask & (1 << i) == 0 {
                continue;
            }
            let letter = (b'A' + i as u8) as char;
            let root = format!("{letter}:\\");
            let wide: Vec<u16> = root.encode_utf16().chain(std::iter::once(0)).collect();
            let (mut avail, mut total, mut free) = (0u64, 0u64, 0u64);
            let ok = unsafe { GetDiskFreeSpaceExW(wide.as_ptr(), &mut avail, &mut total, &mut free) };
            if ok == 0 || total == 0 {
                continue;
            }
            let used_pct = (((total - free) as f64 * 100.0) / total as f64 * 10.0).round() / 10.0;
            drives.push(json!({
                "letter": format!("{letter}:"),
                "name": format!("本地磁盘 ({letter}:)"),
                "label": "",
                "path": root,
                "total_bytes": total,
                "free_bytes": free,
                "used_pct": used_pct,
            }));
        }
    }
    #[cfg(not(windows))]
    {
        drives.push(json!({"letter": "/", "name": "根目录 (/)", "label": "", "path": "/"}));
    }
    drives
}

fn is_hidden_name(name: &str) -> bool {
    name.starts_with('.')
        || matches!(
            name,
            "$RECYCLE.BIN"
                | "System Volume Information"
                | "Recovery"
                | "pagefile.sys"
                | "hiberfil.sys"
                | "swapfile.sys"
                | "desktop.ini"
                | "Thumbs.db"
        )
}

pub fn browse(db: &Db, q: &V) -> Result<V> {
    let raw_path = st(q, "path").trim();
    if raw_path.is_empty() {
        let mut quick = Vec::new();
        let mut seen = HashSet::new();
        let mut add_q = |label: &str, path: PathBuf, kind: &str| {
            if path.is_dir() {
                let s = show(&path);
                if seen.insert(norm_path_key(&s)) {
                    quick.push(json!({"label": label, "path": s, "kind": kind}));
                }
            }
        };
        if flag(&db.cfg, "native_full_files") {
            let h = crate::engines::home();
            add_q("桌面", h.join("Desktop"), "desktop");
            add_q("下载", h.join("Downloads"), "downloads");
            add_q("文档", h.join("Documents"), "documents");
            add_q("用户目录", h, "home");
        }
        for p in project_roots(db)? {
            let lbl = p
                .file_name()
                .map(|s| s.to_string_lossy().into_owned())
                .unwrap_or_else(|| show(&p));
            add_q(&lbl, p, "project");
        }
        let drives = if flag(&db.cfg, "native_full_files") {
            list_drives()
        } else {
            vec![]
        };
        return Ok(json!({
            "ok": true,
            "is_root": true,
            "path": "",
            "parent": "",
            "quick": quick,
            "drives": drives,
            "items": [],
            "breadcrumbs": [{"label": "主机", "path": ""}],
        }));
    }

    let normalized = if cfg!(windows) && raw_path.len() == 2 && raw_path.ends_with(':') {
        format!("{raw_path}\\")
    } else {
        raw_path.to_owned()
    };
    let p = authorize(db, &normalized, "")?;
    let search = st(q, "q").to_lowercase();
    let show_hidden = matches!(st(q, "show_hidden"), "1" | "true" | "yes")
        || matches!(st(q, "hidden"), "1" | "true" | "yes");
    let sort_by = st(q, "sort").to_lowercase();

    let mut items = vec![];
    for entry in fs::read_dir(&p)?.flatten() {
        let name = entry.file_name().to_string_lossy().into_owned();
        if (!show_hidden && is_hidden_name(&name))
            || (!search.is_empty() && !name.to_lowercase().contains(&search))
        {
            continue;
        }
        let Ok(m) = entry.metadata() else { continue };
        let is_dir = m.is_dir();
        let mtime = m
            .modified()
            .ok()
            .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
            .map(|d| d.as_secs() as i64)
            .unwrap_or(0);
        let time_str = m
            .modified()
            .ok()
            .map(|t| {
                chrono::DateTime::<chrono::Local>::from(t)
                    .format("%Y-%m-%d %H:%M:%S")
                    .to_string()
            })
            .unwrap_or_default();
        let ext = if is_dir {
            String::new()
        } else {
            entry
                .path()
                .extension()
                .map(|s| format!(".{}", s.to_string_lossy().to_lowercase()))
                .unwrap_or_default()
        };
        items.push(json!({
            "name": name,
            "path": show(&entry.path()),
            "is_dir": is_dir,
            "size": if is_dir { 0 } else { m.len() },
            "ext": ext,
            "is_image": !is_dir && matches!(ext.as_str(), ".png" | ".jpg" | ".jpeg" | ".webp" | ".gif" | ".bmp"),
            "time_str": time_str,
            "time_short": short_time(&time_str),
            "mtime": mtime,
        }));
    }
    match sort_by.as_str() {
        "mtime" => items.sort_by(|a, b| {
            (!flag(a, "is_dir"))
                .cmp(&(!flag(b, "is_dir")))
                .then_with(|| b["mtime"].as_i64().cmp(&a["mtime"].as_i64()))
                .then_with(|| st(a, "name").to_lowercase().cmp(&st(b, "name").to_lowercase()))
        }),
        "size" => items.sort_by(|a, b| {
            (!flag(a, "is_dir"))
                .cmp(&(!flag(b, "is_dir")))
                .then_with(|| b["size"].as_u64().cmp(&a["size"].as_u64()))
                .then_with(|| st(a, "name").to_lowercase().cmp(&st(b, "name").to_lowercase()))
        }),
        _ => items.sort_by_key(|x| (!flag(x, "is_dir"), st(x, "name").to_lowercase())),
    }
    let total_count = items.len();
    let truncated = total_count > 500;
    items.truncate(500);
    let parent = p
        .parent()
        .filter(|v| *v != p && authorize(db, &show(v), "").is_ok())
        .map(show)
        .unwrap_or_default();
    Ok(json!({
        "ok": true,
        "is_root": false,
        "path": show(&p),
        "parent": parent,
        "total_count": total_count,
        "truncated": truncated,
        "items": items,
        "breadcrumbs": build_breadcrumbs(&p),
    }))
}

pub fn file(db: &Db, q: &V) -> Result<V> {
    let cid = st(q, "conv_id");
    let path = authorize(db, st(q, "path"), cid)?;
    ensure!(path.is_file(), "无效文件");
    let want_thumb = matches!(st(q, "thumb"), "1" | "true" | "yes") || q["thumb"] == true;
    let max_w = q["w"]
        .as_u64()
        .or_else(|| st(q, "w").parse().ok())
        .unwrap_or(960)
        .clamp(240, 2560) as u32;
    Ok(json!({"download": show(&path), "thumb": want_thumb, "max_w": max_w}))
}

pub fn mime(path: &str) -> &'static str {
    let ext = Path::new(path)
        .extension()
        .unwrap_or_default()
        .to_string_lossy()
        .to_lowercase();
    match ext.as_str() {
        "jpg" | "jpeg" => "image/jpeg",
        "png" => "image/png",
        "webp" => "image/webp",
        "gif" => "image/gif",
        "bmp" => "image/bmp",
        "svg" => "image/svg+xml",
        "pdf" => "application/pdf",
        "txt" | "md" | "log" | "csv" => "text/plain; charset=utf-8",
        "json" => "application/json; charset=utf-8",
        "html" | "htm" => "text/html; charset=utf-8",
        _ => "application/octet-stream",
    }
}

pub fn content_disposition(path: &str) -> String {
    let name = Path::new(path)
        .file_name()
        .map(|s| s.to_string_lossy().into_owned())
        .unwrap_or_else(|| "file".into());
    let ascii: String = name
        .chars()
        .map(|c| if c.is_ascii_alphanumeric() || "._-".contains(c) { c } else { '_' })
        .collect();
    let encoded: String = url::form_urlencoded::byte_serialize(name.as_bytes()).collect();
    format!("inline; filename=\"{ascii}\"; filename*=UTF-8''{encoded}")
}

/// Build compressed JPEG thumbnail for fast mobile WAN loading (with RAM LRU cache).
pub fn build_thumbnail(path: &str, max_edge: u32) -> Option<(Vec<u8>, &'static str)> {
    let p = Path::new(path);
    let ext = p.extension()?.to_str()?.to_lowercase();
    if !matches!(ext.as_str(), "png" | "jpg" | "jpeg" | "webp" | "gif") {
        return None;
    }
    let meta = fs::metadata(p).ok()?;
    let size = meta.len();
    if size <= 120 * 1024 {
        return None;
    }
    let mtime = meta
        .modified()
        .ok()
        .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
        .map(|d| d.as_secs())
        .unwrap_or(0);
    let key = format!("{}|{mtime}|{size}|{max_edge}", norm_path_key(path));

    static CACHE: OnceLock<Mutex<HashMap<String, (Vec<u8>, &'static str)>>> = OnceLock::new();
    let cache = CACHE.get_or_init(|| Mutex::new(HashMap::new()));
    if let Ok(g) = cache.lock()
        && let Some(hit) = g.get(&key)
    {
        return Some(hit.clone());
    }

    let img = image::open(p).ok()?;
    let resized = if img.width().max(img.height()) > max_edge {
        img.thumbnail(max_edge, max_edge)
    } else {
        img
    };
    let mut out = Cursor::new(Vec::new());
    let rgb = resized.to_rgb8();
    let mut enc = image::codecs::jpeg::JpegEncoder::new_with_quality(&mut out, 82);
    enc.encode_image(&rgb).ok()?;
    let bytes = out.into_inner();
    if bytes.is_empty() || bytes.len() as u64 >= size {
        return None;
    }
    if let Ok(mut g) = cache.lock() {
        if g.len() >= 64 {
            g.clear();
        }
        g.insert(key, (bytes.clone(), "image/jpeg"));
    }
    Some((bytes, "image/jpeg"))
}

impl Transfers {
    pub fn update(&mut self, db: &Db, cid: &str, op: &str, r: &V) -> Result<V> {
        let b = &r["body"];
        let dev = st(r, "device");
        let mut key = st(b, "upload_id").to_string();
        self.items.retain(|_, s| s.at.elapsed().as_secs() < 1800);
        if matches!(op, "init" | "single") {
            db.context(cid)?;
            ensure!(self.items.len() < 32, "上传任务过多");
            key = id();
            let raw = st(b, "name");
            let name = raw
                .rsplit(['\\', '/'])
                .next()
                .unwrap_or("")
                .chars()
                .filter(|c| !c.is_control() && !"<>:\"|?*".contains(*c))
                .take(120)
                .collect::<String>();
            let size = b["size"].as_u64().unwrap_or(0);
            ensure!(size > 0 && size <= 100 * 1024 * 1024u64, "文件大小无效（上限 100 MB）");
            let dir = db.home.join("attachments").join(&key);
            fs::create_dir_all(&dir)?;
            let file = dir.join(".upload");
            let final_path = dir.join(if matches!(name.as_str(), "" | "." | ".." | ".upload") {
                "file.bin"
            } else {
                &name
            });
            OpenOptions::new()
                .write(true)
                .create_new(true)
                .open(&file)?;
            self.items.insert(
                key.clone(),
                Upload {
                    file,
                    final_path,
                    size,
                    device: dev.into(),
                    cid: cid.into(),
                    at: Instant::now(),
                },
            );
            if op == "init" {
                return Ok(json!({"ok":true,"upload_id":key,"chunk_size":524288,"max_size":104857600}));
            }
        }
        let u = self.items.get_mut(&key).context("未知上传")?;
        ensure!(u.device == dev && u.cid == cid, "上传设备不匹配");
        u.at = Instant::now();
        if op == "cancel" {
            self.items.remove(&key);
            return Ok(json!({"ok":true,"cancelled":true}));
        }
        if matches!(op, "chunk" | "single") {
            let bytes = STANDARD.decode(st(b, "data"))?;
            let mut f = OpenOptions::new().read(true).write(true).open(&u.file)?;
            let offset = b["offset"].as_u64().context("缺少分片位置")?;
            ensure!(
                offset <= f.metadata()?.len()
                    && offset.saturating_add(bytes.len() as u64) <= u.size,
                "分片位置无效"
            );
            f.seek(SeekFrom::Start(offset))?;
            f.write_all(&bytes)?;
            if op == "chunk" {
                return Ok(json!({
                    "ok": true,
                    "upload_id": key,
                    "offset": offset,
                    "chunk_len": bytes.len(),
                    "received": f.metadata()?.len()
                }));
            }
        }
        if !matches!(op, "finish" | "single") {
            bail!("无效操作")
        }
        ensure!(u.file.metadata()?.len() == u.size, "文件长度不一致");
        if !st(b, "sha256").is_empty() {
            let mut hash = Sha256::new();
            let mut f = fs::File::open(&u.file)?;
            let mut buf = [0; 65536];
            loop {
                let n = f.read(&mut buf)?;
                if n == 0 {
                    break;
                }
                hash.update(&buf[..n]);
            }
            ensure!(
                format!("{:x}", hash.finalize()).eq_ignore_ascii_case(st(b, "sha256")),
                "上传校验失败"
            );
        }
        fs::rename(&u.file, &u.final_path)?;
        let result = json!({
            "ok": true,
            "path": show(&u.final_path),
            "name": u.final_path.file_name().unwrap_or_default().to_string_lossy(),
            "size": u.size
        });
        self.items.remove(&key);
        Ok(result)
    }
}

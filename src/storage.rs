use anyhow::{Context, Result, ensure};
use rusqlite::{Connection, OpenFlags, OptionalExtension, params, types::ValueRef};
use serde_json::{Value as V, json};
use std::{
    collections::HashSet,
    fs,
    path::{Path, PathBuf},
};

pub fn id() -> String {
    uuid::Uuid::new_v4().simple().to_string()
}

/// Legacy-compatible timestamp format ("YYYY-MM-DD HH:MM:SS") so imported DBs sort cleanly.
pub fn now() -> String {
    chrono::Local::now().format("%Y-%m-%d %H:%M:%S").to_string()
}

/// Smart short time matching legacy `short_time()`: HH:MM for today, MM-DD for earlier days.
pub fn short_time(ts: &str) -> String {
    let s = ts.trim();
    if s.len() < 16 {
        return s.to_owned();
    }
    let today = chrono::Local::now().format("%Y-%m-%d").to_string();
    if s.starts_with(&today) {
        s[11..16].to_owned()
    } else {
        s[5..10].to_owned()
    }
}

pub fn st<'a>(v: &'a V, k: &str) -> &'a str {
    v[k].as_str().unwrap_or("")
}

pub fn flag(v: &V, k: &str) -> bool {
    v[k].as_bool().unwrap_or(false)
}

pub fn array(v: &V, k: &str) -> Vec<String> {
    v[k].as_array()
        .into_iter()
        .flatten()
        .filter_map(V::as_str)
        .map(str::to_owned)
        .collect()
}

pub fn norm_path_key(raw: &str) -> String {
    let mut s = raw.trim().trim_matches('"').trim_matches('\'').to_owned();
    if let Some(rest) = s.strip_prefix(r"\\?\UNC\") {
        s = format!(r"\\{rest}");
    } else if let Some(rest) = s.strip_prefix(r"\\?\") {
        s = rest.to_owned();
    }
    if cfg!(windows) {
        s = s.replace('/', "\\");
        while s.len() > 3 && s.ends_with('\\') {
            s.pop();
        }
        s.to_lowercase()
    } else {
        while s.len() > 1 && s.ends_with('/') {
            s.pop();
        }
        s
    }
}

pub struct Db {
    pub conn: Connection,
    pub home: PathBuf,
    pub cfg: V,
    pub assets: PathBuf,
}

fn ensure_default_cfg(cfg: &mut V, home: &Path) {
    if !cfg.is_object() {
        *cfg = json!({});
    }
    let obj = cfg.as_object_mut().unwrap();
    let defaults = [
        ("user_name", json!("我")),
        ("user_avatar_path", json!("")),
        ("simulation_mode", json!(false)),
        ("desktop_notify", json!(true)),
        ("use_session_resume", json!(true)),
        ("proxy_url", json!("")),
        ("timeout_seconds", json!(0)),
        ("remote_enabled", json!(false)),
        ("remote_port", json!(18765)),
        ("remote_tunnel_enabled", json!(false)),
        ("remote_tunnel_mode", json!("auto")),
        ("remote_custom_url", json!("")),
        ("remote_ssh_target", json!("")),
        ("remote_ssh_key", json!("")),
        ("remote_ssh_remote_port", json!(18765)),
        ("native_full_files", json!(false)),
        (
            "default_workdir",
            json!(home.join("workspaces/general").to_string_lossy().to_string()),
        ),
    ];
    for (k, v) in defaults {
        if !obj.contains_key(k) || obj[k].is_null() {
            obj.insert(k.into(), v);
        }
    }
    if !obj.get("engines").is_some_and(V::is_object) {
        obj.insert("engines".into(), json!({}));
    }
    let engines = obj.get_mut("engines").unwrap().as_object_mut().unwrap();
    for (eng, default_perm, backend) in [
        ("antigravity", "full_auto", "cli"),
        ("codex", "full_auto", "cli"),
        ("claude", "accept_edit", "cli"),
        ("deepseek", "full_auto", "cli"),
        ("custom", "full_auto", "cli"),
    ] {
        let entry = engines.entry(eng.to_string()).or_insert_with(|| json!({}));
        if !entry.is_object() {
            *entry = json!({});
        }
        let eo = entry.as_object_mut().unwrap();
        if !eo.contains_key("executable") {
            eo.insert("executable".into(), json!(""));
        }
        if !eo.contains_key("default_model") {
            eo.insert("default_model".into(), json!(""));
        }
        if !eo.contains_key("permission_mode") || eo["permission_mode"].as_str().unwrap_or("").is_empty() {
            eo.insert("permission_mode".into(), json!(default_perm));
        }
        if !eo.contains_key("backend") {
            eo.insert("backend".into(), json!(backend));
        }
        if !eo.contains_key("extra_args") {
            eo.insert("extra_args".into(), json!(""));
        }
        if !eo.contains_key("api_key") {
            eo.insert("api_key".into(), json!(""));
        }
        if !eo.contains_key("base_url") {
            eo.insert("base_url".into(), json!(""));
        }
        if !eo.contains_key("custom_template") {
            eo.insert("custom_template".into(), json!(""));
        }
    }
}

fn ensure_schema_migrations(conn: &Connection) -> Result<()> {
    let table_cols = |table: &str| -> Result<HashSet<String>> {
        let mut stmt = conn.prepare(&format!("PRAGMA table_info({table})"))?;
        let cols = stmt
            .query_map([], |r| r.get::<_, String>(1))?
            .filter_map(Result::ok)
            .collect();
        Ok(cols)
    };
    let migrations: &[(&str, &str, &str)] = &[
        ("employees", "reasoning_effort", "TEXT NOT NULL DEFAULT ''"),
        ("employees", "codex_speed", "TEXT NOT NULL DEFAULT ''"),
        ("employees", "permission_mode", "TEXT NOT NULL DEFAULT ''"),
        ("employees", "extra_args", "TEXT NOT NULL DEFAULT ''"),
        ("employees", "avatar_path", "TEXT NOT NULL DEFAULT ''"),
        ("projects", "extra_workdirs", "TEXT NOT NULL DEFAULT '[]'"),
        ("projects", "external_bindings", "TEXT NOT NULL DEFAULT '{}'"),
        ("conversations", "bound_employee_id", "TEXT NOT NULL DEFAULT ''"),
        ("conversations", "external_source", "TEXT NOT NULL DEFAULT ''"),
        ("conversations", "external_id", "TEXT NOT NULL DEFAULT ''"),
        ("conversation_sessions", "last_seen_msg_id", "TEXT NOT NULL DEFAULT ''"),
        ("messages", "timeline", "TEXT NOT NULL DEFAULT '[]'"),
    ];
    for (table, col, def) in migrations {
        let cols = table_cols(table)?;
        if !cols.contains(*col) {
            conn.execute(&format!("ALTER TABLE {table} ADD COLUMN {col} {def}"), [])?;
        }
    }
    Ok(())
}

impl Db {
    pub fn open(home: PathBuf, source: Option<&Path>, assets: PathBuf) -> Result<Self> {
        fs::create_dir_all(home.join("attachments"))?;
        fs::create_dir_all(home.join("workspaces/general"))?;
        let db = home.join("app.db");
        let fresh = !db.exists();
        if fresh && let Some(p) = source.filter(|p| p.is_file()) {
            let src = Connection::open_with_flags(p, OpenFlags::SQLITE_OPEN_READ_ONLY)?;
            let staging = home.join(format!("{}.import", id()));
            src.backup("main", &staging, None)?;
            {
                let dest = Connection::open(&staging)?;
                let ok: String = dest.query_row("pragma quick_check", [], |r| r.get(0))?;
                ensure!(ok == "ok", "数据库完整性检查失败");
                let _ = dest.execute(
                    "UPDATE settings SET value=json_set(value,'$.remote_enabled',json('false'),'$.remote_tunnel_enabled',json('false')) WHERE key='app_settings'",
                    [],
                );
                dest.execute_batch("PRAGMA wal_checkpoint(TRUNCATE);")?;
            }
            fs::rename(staging, &db)?;
        }
        let conn = Connection::open(db)?;
        conn.execute_batch(
            "PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL; PRAGMA foreign_keys=ON; PRAGMA busy_timeout=4000; PRAGMA cache_size=-2000;",
        )?;
        conn.execute_batch(include_str!("schema.sql"))?;
        ensure_schema_migrations(&conn)?;
        conn.execute(
            "UPDATE messages SET status='stopped' WHERE status='streaming'",
            [],
        )?;
        let raw: Option<String> = conn
            .query_row(
                "SELECT value FROM settings WHERE key='app_settings'",
                [],
                |r| r.get(0),
            )
            .optional()?;
        let mut cfg = match raw {
            Some(v) => serde_json::from_str(&v).context("配置读取失败")?,
            None => json!({}),
        };
        ensure_default_cfg(&mut cfg, &home);
        let d = Self {
            conn,
            home,
            assets,
            cfg,
        };
        // Ensure built-in employees exist (without clobbering user customizations)
        for (i, (eid, name, engine, color, initials, role)) in [
            ("emp_agy", "Antigravity", "antigravity", "#4F46E5", "AG", "全栈工程与深度研究"),
            ("emp_codex", "Codex", "codex", "#10A37F", "CX", "代码审查与自动化实现"),
            ("emp_claude", "Claude", "claude", "#D97706", "CL", "长文写作与架构分析"),
            ("emp_deepseek", "DeepSeek", "deepseek", "#2563EB", "DS", "逻辑推理与数值算法"),
        ]
        .iter()
        .enumerate()
        {
            d.conn.execute(
                "INSERT OR IGNORE INTO employees(id,sort_order,name,role,engine,color,initials) VALUES(?,?,?,?,?,?,?)",
                params![eid, i, name, role, engine, color, initials],
            )?;
        }
        // Clean legacy DeepSeek model/effort values if imported from an older DB
        let _ = d.conn.execute(
            "UPDATE employees SET model='' WHERE engine='deepseek' AND model IN ('deepseek-chat','deepseek-reasoner')",
            [],
        );
        let _ = d.conn.execute(
            "UPDATE employees SET reasoning_effort='' WHERE engine='deepseek' AND reasoning_effort IN ('standard','reasoner','medium')",
            [],
        );
        if d.rows("SELECT id FROM conversations LIMIT 1", [])?
            .is_empty()
        {
            let root = d.home.join("workspaces/general");
            fs::create_dir_all(&root)?;
            let pid = d.project(&root, "通用工作台")?;
            let _ = d
                .conn
                .execute("UPDATE projects SET pinned=1 WHERE id=?", [&pid]);
            let cid = d.chat(&pid, "日常协作对话")?;
            let sys = json!({"id":"system","name":"系统","engine":""});
            let _ = d.add(
                &cid,
                "system",
                &sys,
                "欢迎使用 AI 员工群 · 首次请 @ 指定员工，后续不 @ 自动延续上次员工",
                &json!([]),
                "done",
            );
        }
        d.save_cfg()?;
        Ok(d)
    }

    pub fn save_cfg(&self) -> Result<()> {
        self.conn.execute(
            "INSERT OR REPLACE INTO settings(key,value)VALUES('app_settings',?)",
            [self.cfg.to_string()],
        )?;
        Ok(())
    }

    pub fn rows(&self, sql: &str, ps: impl rusqlite::Params) -> Result<Vec<V>> {
        let mut q = self.conn.prepare_cached(sql)?;
        let names = q
            .column_names()
            .into_iter()
            .map(str::to_string)
            .collect::<Vec<_>>();
        let mut out = Vec::new();
        let mut rs = q.query(ps)?;
        while let Some(r) = rs.next()? {
            let mut obj = json!({});
            for (i, n) in names.iter().enumerate() {
                obj[n] = match r.get_ref(i)? {
                    ValueRef::Text(t) => {
                        let text = std::str::from_utf8(t)?;
                        if matches!(
                            n.as_str(),
                            "extra_workdirs"
                                | "muted_members"
                                | "external_bindings"
                                | "attachments"
                                | "timeline"
                                | "tool_events"
                        ) {
                            serde_json::from_str(text).unwrap_or_else(|_| {
                                if n == "external_bindings" {
                                    json!({})
                                } else {
                                    json!([])
                                }
                            })
                        } else {
                            V::String(text.into())
                        }
                    }
                    ValueRef::Integer(v)
                        if matches!(
                            n.as_str(),
                            "enabled" | "pinned" | "collapsed" | "auto_relay" | "simulated"
                        ) =>
                    {
                        json!(v != 0)
                    }
                    ValueRef::Integer(v) => json!(v),
                    ValueRef::Real(x) => json!(x),
                    _ => V::Null,
                }
            }
            out.push(obj);
        }
        Ok(out)
    }

    pub fn one(&self, sql: &str, ps: impl rusqlite::Params) -> Result<V> {
        self.rows(sql, ps)?.into_iter().next().context("记录不存在")
    }

    pub fn find_project_by_workdir(&self, path: &Path) -> Result<Option<String>> {
        let target = norm_path_key(&path.to_string_lossy());
        for p in self.rows("SELECT id,workdir FROM projects", [])? {
            if norm_path_key(st(&p, "workdir")) == target {
                return Ok(Some(st(&p, "id").to_owned()));
            }
        }
        Ok(None)
    }

    pub fn is_scratch_workdir(&self, workdir: &str) -> bool {
        let scratch_root = norm_path_key(&self.home.join("workspaces/scratch").to_string_lossy());
        let w = norm_path_key(workdir);
        !w.is_empty() && (w == scratch_root || w.starts_with(&format!("{scratch_root}\\")) || w.starts_with(&format!("{scratch_root}/")))
    }

    pub fn new_scratch_chat(&self) -> Result<String> {
        let stamp = chrono::Local::now().format("%Y%m%d-%H%M").to_string();
        let short_id = &id()[..6];
        let dir = self
            .home
            .join("workspaces/scratch")
            .join(format!("{stamp}-{short_id}"));
        fs::create_dir_all(&dir)?;
        let pid = format!("scratch_{stamp}_{short_id}");
        let ts = now();
        self.conn.execute(
            "INSERT INTO projects(id,name,workdir,dispatch_mode,auto_relay,created_at,updated_at) VALUES(?,'无项目',?,'parallel',1,?,?)",
            params![pid, dir.to_string_lossy().to_string(), ts, ts],
        )?;
        self.chat(&pid, "新对话")
    }

    pub fn project(&self, path: &Path, name: &str) -> Result<String> {
        ensure!(path.is_dir(), "项目目录不存在");
        if let Some(existing) = self.find_project_by_workdir(path)? {
            return Ok(existing);
        }
        let pid = id();
        let path_str = path.to_string_lossy().to_string();
        let bindings = crate::tools::detect_project_bindings(&path_str);
        self.conn.execute(
            "INSERT INTO projects(id,name,workdir,dispatch_mode,auto_relay,external_bindings,created_at,updated_at)VALUES(?,?,?,'parallel',1,?,?,?)",
            params![pid, name, path_str, bindings.to_string(), now(), now()],
        )?;
        Ok(pid)
    }

    pub fn create_project_full(
        &self,
        name: &str,
        workdir: &str,
        extra_dirs: &[String],
    ) -> Result<String> {
        let clean_name = name.trim();
        let dir_path = if workdir.trim().is_empty() {
            let slug: String = clean_name
                .chars()
                .map(|c| {
                    if c.is_alphanumeric() || ('\u{4e00}'..='\u{9fff}').contains(&c) || c == '-' || c == '_' {
                        c
                    } else {
                        '_'
                    }
                })
                .take(40)
                .collect();
            let dir = self.home.join("workspaces").join(if slug.is_empty() {
                format!("proj-{}", &id()[..8])
            } else {
                slug
            });
            fs::create_dir_all(&dir)?;
            dir
        } else {
            let p = PathBuf::from(workdir.trim());
            ensure!(p.is_absolute() && p.is_dir(), "项目目录无效或不存在");
            p
        };
        let final_name = if clean_name.is_empty() {
            dir_path
                .file_name()
                .and_then(|s| s.to_str())
                .unwrap_or("新项目")
                .to_owned()
        } else {
            clean_name.to_owned()
        };
        let pid = self.project(&dir_path, &final_name)?;
        if !extra_dirs.is_empty() {
            let valid: Vec<String> = extra_dirs
                .iter()
                .filter(|d| Path::new(d).is_dir() && norm_path_key(d) != norm_path_key(&dir_path.to_string_lossy()))
                .cloned()
                .collect();
            if !valid.is_empty() {
                self.conn.execute(
                    "UPDATE projects SET extra_workdirs=?,updated_at=? WHERE id=?",
                    params![json!(valid).to_string(), now(), pid],
                )?;
            }
        }
        Ok(pid)
    }

    pub fn chat(&self, pid: &str, name: &str) -> Result<String> {
        let cid = id();
        let ts = now();
        self.conn.execute(
            "INSERT INTO conversations(id,project_id,title,created_at,updated_at) VALUES(?,?,?,?,?)",
            params![cid, pid, name, ts, ts],
        )?;
        let _ = self.conn.execute(
            "UPDATE projects SET collapsed=0,updated_at=? WHERE id=?",
            params![ts, pid],
        );
        Ok(cid)
    }

    pub fn context(&self, cid: &str) -> Result<V> {
        self.one(
            "SELECT p.*,c.title,c.pinned AS conv_pinned,c.unread AS conv_unread,c.last_employee_id,c.bound_employee_id,c.external_source,c.external_id FROM projects p JOIN conversations c ON c.project_id=p.id WHERE c.id=?",
            [cid],
        )
    }

    pub fn employees(&self) -> Result<Vec<V>> {
        self.rows("SELECT * FROM employees ORDER BY sort_order, rowid", [])
    }

    pub fn add_employee(&self, name: &str, role: &str, executable: &str, template: &str) -> Result<String> {
        let clean = name.trim();
        ensure!(!clean.is_empty(), "员工名称不能为空");
        let eid = format!("emp_custom_{}", &id()[..8]);
        let next_order: i64 = self
            .conn
            .query_row("SELECT COALESCE(MAX(sort_order), 0) + 1 FROM employees", [], |r| r.get(0))
            .unwrap_or(10);
        let initials: String = clean.chars().take(2).collect();
        self.conn.execute(
            "INSERT INTO employees(id,sort_order,name,role,engine,color,initials,permission_mode,extra_args,enabled) VALUES(?,?,?,?,'custom','#0F766E',?,'full_auto',?,1)",
            params![eid, next_order, clean, role.trim(), initials, template.trim()],
        )?;
        if !executable.trim().is_empty() {
            // Store per-custom executable in extra_args prefix or engines.custom
            let _ = executable;
        }
        Ok(eid)
    }

    pub fn delete_employee(&self, eid: &str) -> Result<()> {
        let e = self.one("SELECT engine FROM employees WHERE id=?", [eid])?;
        ensure!(st(&e, "engine") == "custom", "内置员工不可删除，可选择停用");
        self.conn.execute("DELETE FROM employees WHERE id=?", [eid])?;
        Ok(())
    }

    pub fn members(&self, p: &V) -> Result<Vec<V>> {
        let mut emps = self.employees()?;
        let workdir = Path::new(st(p, "workdir"));
        let wd_opt = (!st(p, "workdir").is_empty()).then_some(workdir);
        for e in &mut emps {
            let eng = st(e, "engine").to_owned();
            let cfg = &self.cfg["engines"][&eng];
            let profile = crate::tools::detect_local_profile_in(&eng, cfg, wd_opt);
            let default_model = if !st(cfg, "default_model").is_empty() {
                st(cfg, "default_model").to_owned()
            } else {
                profile.default_model.clone()
            };
            let configured_model = st(e, "model").to_owned();
            let mut models = vec!["默认".to_owned()];
            for m in std::iter::once(configured_model.clone())
                .chain(std::iter::once(default_model.clone()))
                .chain(profile.models.iter().cloned())
            {
                if !m.is_empty() && !models.iter().any(|x| x == &m) {
                    models.push(m);
                }
            }
            let effective_model = if configured_model.is_empty() {
                if default_model.is_empty() {
                    "默认".to_owned()
                } else {
                    default_model.clone()
                }
            } else {
                configured_model.clone()
            };
            e["configured_model"] = json!(configured_model);
            e["default_model"] = json!(default_model);
            e["effective_model"] = json!(effective_model);
            e["model"] = json!(effective_model);
            e["models"] = json!(models);
            let configured_effort = st(e, "reasoning_effort").to_owned();
            e["configured_effort"] = json!(configured_effort);
            e["effort"] = json!(configured_effort);
            e["default_effort"] = json!(profile.default_effort);
            let efforts = if eng == "custom" {
                vec![]
            } else {
                profile.efforts_for_model(&effective_model)
            };
            e["efforts"] = json!(efforts);
            e["model_efforts"] = json!(profile.model_efforts);
            e["speed"] = e["codex_speed"].clone();
            e["supports_fast"] = json!(profile.supports_fast_for(&effective_model));
            let eff_perm = if st(e, "permission_mode").is_empty() {
                st(cfg, "permission_mode")
            } else {
                st(e, "permission_mode")
            };
            e["effective_permission"] = json!(eff_perm);
            e["muted"] = json!(false);
            let pic = PathBuf::from(st(e, "avatar_path"));
            e["avatar"] = json!(if pic.is_file() {
                pic
            } else {
                self.assets.join(format!("avatars/{eng}.png"))
            });
            for key in ["system_prompt", "extra_args", "avatar_path"] {
                e.as_object_mut().unwrap().remove(key);
            }
        }
        Ok(emps)
    }

    pub fn get_title_source(&self, cid: &str) -> String {
        let raw: Option<String> = self
            .conn
            .query_row(
                "SELECT value FROM settings WHERE key='native_title_sources'",
                [],
                |r| r.get(0),
            )
            .optional()
            .ok()
            .flatten();
        raw.and_then(|s| serde_json::from_str::<V>(&s).ok())
            .and_then(|v| v[cid].as_str().map(str::to_owned))
            .unwrap_or_default()
    }

    pub fn set_title_source(&self, cid: &str, src: &str) {
        let mut map: V = self
            .conn
            .query_row(
                "SELECT value FROM settings WHERE key='native_title_sources'",
                [],
                |r| r.get::<_, String>(0),
            )
            .optional()
            .ok()
            .flatten()
            .and_then(|s| serde_json::from_str(&s).ok())
            .filter(V::is_object)
            .unwrap_or_else(|| json!({}));
        map[cid] = json!(src);
        let _ = self.conn.execute(
            "INSERT OR REPLACE INTO settings(key,value)VALUES('native_title_sources',?)",
            [map.to_string()],
        );
    }

    pub fn mobile_summary(&self, cid: &str) -> Result<V> {
        let last = self
            .rows(
                "SELECT seq,sender_type,sender_id,sender_name,content,timestamp,attachments FROM messages WHERE conversation_id=? ORDER BY seq DESC LIMIT 1",
                [cid],
            )?
            .into_iter()
            .next();
        let done_rows = self.rows(
            "SELECT seq,id,sender_id,engine FROM messages WHERE conversation_id=? AND sender_type='agent' AND status IN ('done','error') AND trim(content)<>'' ORDER BY seq DESC LIMIT 30",
            [cid],
        )?;
        let last_agent_id = done_rows
            .first()
            .map(|r| st(r, "sender_id").to_owned())
            .unwrap_or_default();
        let last_agent_engine = done_rows
            .first()
            .map(|r| st(r, "engine").to_owned())
            .unwrap_or_default();
        let last_done_seq = done_rows
            .first()
            .and_then(|r| r["seq"].as_i64())
            .unwrap_or(0);
        let last_done_id = done_rows
            .first()
            .map(|r| st(r, "id").to_owned())
            .unwrap_or_default();
        let mut done_seqs: Vec<i64> = done_rows
            .iter()
            .filter_map(|r| r["seq"].as_i64())
            .collect();
        done_seqs.reverse();
        if let Some(m) = last {
            let raw = st(&m, "content").replace('\n', " ");
            let clean: String = raw.split_whitespace().collect::<Vec<_>>().join(" ").chars().take(64).collect();
            let preview = if st(&m, "sender_type") == "system" {
                clean
            } else if clean.is_empty() && !array(&m, "attachments").is_empty() {
                format!("{}: [附件]", st(&m, "sender_name"))
            } else {
                format!("{}: {clean}", st(&m, "sender_name"))
            };
            Ok(json!({
                "preview": preview,
                "last_ts": m["timestamp"],
                "last_seq": m["seq"],
                "last_sender_type": m["sender_type"],
                "last_sender_id": m["sender_id"],
                "last_done_agent_seq": last_done_seq,
                "last_done_agent_id": last_done_id,
                "last_agent_sender_id": last_agent_id,
                "last_agent_engine": last_agent_engine,
                "done_agent_seqs": done_seqs,
            }))
        } else {
            Ok(json!({
                "preview": "",
                "last_ts": "",
                "last_seq": 0,
                "last_sender_type": "",
                "last_sender_id": "",
                "last_done_agent_seq": 0,
                "last_done_agent_id": "",
                "last_agent_sender_id": "",
                "last_agent_engine": "",
                "done_agent_seqs": [],
            }))
        }
    }

    pub fn projects(&self) -> Result<Vec<V>> {
        let mut projects = self.rows(
            "SELECT * FROM projects ORDER BY pinned DESC,updated_at DESC",
            [],
        )?;
        for p in &mut projects {
            let is_scratch = self.is_scratch_workdir(st(p, "workdir"));
            p["is_scratch"] = json!(is_scratch);
            let mut chats = self.rows(
                "SELECT * FROM conversations WHERE project_id=? ORDER BY pinned DESC,updated_at DESC,rowid DESC",
                [st(p, "id")],
            )?;
            for c in &mut chats {
                let summ = self.mobile_summary(st(c, "id")).unwrap_or_else(|_| json!({}));
                let ts = if !st(&summ, "last_ts").is_empty() {
                    st(&summ, "last_ts").to_owned()
                } else {
                    st(c, "updated_at").to_owned()
                };
                c["time"] = json!(short_time(&ts));
                c["time_short"] = json!(short_time(&ts));
                c["last_ts"] = json!(ts);
                c["preview"] = summ["preview"].clone();
                c["last_preview"] = summ["preview"].clone();
                c["last_seq"] = summ["last_seq"].clone();
                c["last_done_agent_seq"] = summ["last_done_agent_seq"].clone();
                c["last_done_agent_id"] = summ["last_done_agent_id"].clone();
                c["last_agent_sender_id"] = summ["last_agent_sender_id"].clone();
                c["last_agent_engine"] = summ["last_agent_engine"].clone();
                c["done_agent_seqs"] = summ["done_agent_seqs"].clone();
                c["project_name"] = p["name"].clone();
                c["project_id"] = p["id"].clone();
                c["is_scratch"] = json!(is_scratch);
            }
            p["chats"] = json!(chats);
        }
        Ok(projects)
    }

    pub fn messages(&self, cid: &str, count: usize) -> Result<Vec<V>> {
        let mut ms = self.rows(
            "SELECT * FROM messages WHERE conversation_id=? ORDER BY seq DESC LIMIT ?",
            params![cid, count],
        )?;
        ms.reverse();
        for m in &mut ms {
            let ts = st(m, "timestamp").to_owned();
            m["time_short"] = json!(short_time(&ts));
        }
        Ok(ms)
    }

    pub fn messages_all(&self, cid: &str) -> Result<Vec<V>> {
        let mut ms = self.rows(
            "SELECT * FROM messages WHERE conversation_id=? ORDER BY seq ASC",
            params![cid],
        )?;
        for m in &mut ms {
            let ts = st(m, "timestamp").to_owned();
            m["time_short"] = json!(short_time(&ts));
        }
        Ok(ms)
    }

    pub fn messages_since_all(&self, cid: &str, after_msg_id: &str) -> Result<Vec<V>> {
        if after_msg_id.is_empty() {
            return self.messages_all(cid);
        }
        let seq: Option<i64> = self
            .conn
            .query_row(
                "SELECT seq FROM messages WHERE id=? AND conversation_id=?",
                params![after_msg_id, cid],
                |r| r.get(0),
            )
            .optional()?;
        let Some(after_seq) = seq else {
            return self.messages_all(cid);
        };
        self.rows(
            "SELECT * FROM messages WHERE conversation_id=? AND seq>? ORDER BY seq ASC",
            params![cid, after_seq],
        )
    }

    pub fn add(
        &self,
        cid: &str,
        kind: &str,
        author: &V,
        text: &str,
        files: &V,
        status: &str,
    ) -> Result<String> {
        self.add_with_meta(cid, kind, author, text, files, status, "", &now())
    }

    pub fn add_with_id(
        &self,
        mid: &str,
        cid: &str,
        kind: &str,
        author: &V,
        text: &str,
        files: &V,
        status: &str,
        meta: &str,
        ts: &str,
    ) -> Result<String> {
        let stamp = if ts.is_empty() { now() } else { ts.to_owned() };
        let tx = self.conn.unchecked_transaction()?;
        tx.execute(
            "INSERT INTO messages(id,conversation_id,sender_type,sender_id,sender_name,engine,content,timestamp,status,meta,attachments,simulated)VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            params![
                mid,
                cid,
                kind,
                st(author, "id"),
                st(author, "name"),
                st(author, "engine"),
                text,
                stamp,
                status,
                meta,
                files.to_string(),
                flag(&self.cfg, "simulation_mode")
            ],
        )?;
        tx.execute(
            "UPDATE conversations SET updated_at=? WHERE id=?",
            params![now(), cid],
        )?;
        tx.execute(
            "UPDATE projects SET updated_at=? WHERE id=(SELECT project_id FROM conversations WHERE id=?)",
            params![now(), cid],
        )?;
        tx.commit()?;
        Ok(mid.to_owned())
    }

    #[allow(clippy::too_many_arguments)]
    pub fn add_with_meta(
        &self,
        cid: &str,
        kind: &str,
        author: &V,
        text: &str,
        files: &V,
        status: &str,
        meta: &str,
        ts: &str,
    ) -> Result<String> {
        self.add_with_id(&id(), cid, kind, author, text, files, status, meta, ts)
    }

    pub fn set_session(&self, cid: &str, emp: &str, sid: &str, mid: &str) -> Result<()> {
        if !sid.is_empty() {
            self.conn.execute(
                "INSERT INTO conversation_sessions(conversation_id,employee_id,session_id,last_seen_msg_id,updated_at)
                 VALUES(?,?,?,?,?)
                 ON CONFLICT(conversation_id,employee_id) DO UPDATE SET
                   session_id=excluded.session_id,
                   last_seen_msg_id=CASE WHEN excluded.last_seen_msg_id<>'' THEN excluded.last_seen_msg_id ELSE conversation_sessions.last_seen_msg_id END,
                   updated_at=excluded.updated_at",
                params![cid, emp, sid, mid, now()],
            )?;
        }
        Ok(())
    }

    pub fn session_with_cursor(&self, cid: &str, emp: &str) -> Result<(String, String)> {
        if !flag(&self.cfg, "use_session_resume") {
            return Ok((String::new(), String::new()));
        }
        let row = self
            .conn
            .query_row(
                "SELECT session_id,last_seen_msg_id FROM conversation_sessions WHERE conversation_id=? AND employee_id=?",
                params![cid, emp],
                |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?)),
            )
            .optional()?;
        Ok(row.unwrap_or_default())
    }

    #[cfg(test)]
    pub fn session(&self, cid: &str, emp: &str) -> Result<String> {
        Ok(self.session_with_cursor(cid, emp)?.0)
    }

    pub fn touch_trusted_device(&self, device_id: &str, ip: &str) -> Result<()> {
        self.conn.execute(
            "UPDATE trusted_devices SET last_seen=?,last_ip=? WHERE device_id=?",
            params![now(), ip, device_id],
        )?;
        Ok(())
    }

    pub fn rename_trusted_device(&self, device_id: &str, name: &str) -> Result<()> {
        let clean = name.trim();
        ensure!(!clean.is_empty(), "设备名称不能为空");
        self.conn.execute(
            "UPDATE trusted_devices SET device_name=? WHERE device_id=?",
            params![clean, device_id],
        )?;
        Ok(())
    }

    pub fn set_trusted_device_status(&self, device_id: &str, status: &str) -> Result<()> {
        self.conn.execute(
            "UPDATE trusted_devices SET status=? WHERE device_id=?",
            params![status, device_id],
        )?;
        Ok(())
    }

    pub fn delete_trusted_device(&self, device_id: &str) -> Result<()> {
        self.conn.execute(
            "DELETE FROM trusted_devices WHERE device_id=?",
            [device_id],
        )?;
        Ok(())
    }
}

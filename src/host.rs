use crate::{
    desktop::{self, WindowHost},
    mobile::Mobile,
    scheduler::Scheduler,
    storage::*,
    tools,
};
use anyhow::{Context, Result, bail, ensure};
use crossbeam_channel::Sender;
use rusqlite::params;
use serde_json::{Value as V, json};
use std::{
    collections::{HashMap, HashSet},
    env,
    path::Path,
    thread,
    time::{Duration, Instant},
};

pub enum Event {
    Input(V),
    Show,
    ShowConversation(String),
    Closed(u64),
    Update(String, String, V),
    Finish(String, Option<String>),
    Result(String, V),
    Mobile(V, Sender<V>),
    TunnelChanged,
    PollQuota,
    QuotaUpdated(String, V, bool),
    ProfilesReady,
    NativeTitle(String, String),
}

pub struct App {
    pub db: Db,
    pub jobs: Scheduler,
    pub current: String,
    pub tx: Sender<Event>,
    pub mobile: Mobile,
    pub window: WindowHost,
    pub(crate) focused: bool,
    pub(crate) tray: bool,
    pub quit: bool,
    pub(crate) limit: usize,
    pub(crate) drafts: V,
    pub(crate) sent: HashMap<String, (usize, String, usize)>,
    pub(crate) draft_init: bool,
    pub(crate) detection: V,
    pub(crate) quota_cache: V,
    pub(crate) quota_busy: HashSet<String>,
    pub(crate) last_quota_attempt: HashMap<String, Instant>,
}

fn toggle(v: &mut V, key: &str) {
    v[key] = json!(!flag(v, key));
}

impl App {
    pub fn select(&mut self, cid: &str) -> Result<()> {
        self.db.context(cid)?;
        self.current = cid.into();
        self.limit = 80;
        self.sent.clear();
        self.db
            .conn
            .execute("UPDATE conversations SET unread=0 WHERE id=?", [&cid])?;
        self.db.conn.execute(
            "INSERT OR REPLACE INTO settings VALUES('native_active',?)",
            [cid],
        )?;
        if self.mobile.on.is_some() {
            self.mobile
                .broadcast(json!({"type": "conv_read", "conversation_id": cid, "unread": 0}));
        }
        Ok(())
    }

    pub fn chats(&self) -> Result<Vec<V>> {
        let mut projects = self.db.projects()?;
        let emps = self.db.employees()?;
        for p in &mut projects {
            for c in p["chats"].as_array_mut().unwrap() {
                let id = st(c, "id").to_owned();
                let busy = self.jobs.busy(&id);
                let running_ids = self.jobs.running(&id);
                let running_names = self.jobs.running_names(&id);
                let status_txt = self.jobs.status_text(&id);
                c["busy"] = json!(busy);
                c["running_employee_ids"] = json!(running_ids);
                c["running_employee_names"] = json!(running_names);
                c["status_text"] = json!(status_txt);
                if !status_txt.is_empty() {
                    c["preview"] = json!(status_txt);
                }
                let last_eid = if !st(c, "last_agent_sender_id").is_empty() {
                    st(c, "last_agent_sender_id").to_owned()
                } else if !st(c, "last_employee_id").is_empty() {
                    st(c, "last_employee_id").to_owned()
                } else {
                    st(c, "bound_employee_id").to_owned()
                };
                if let Some(e) = emps.iter().find(|e| st(e, "id") == last_eid) {
                    let eng = st(e, "engine");
                    let av_custom = Path::new(st(e, "avatar_path"));
                    let av_path = if !st(e, "avatar_path").is_empty() && av_custom.is_file() {
                        av_custom.to_path_buf()
                    } else {
                        self.db.assets.join(format!("avatars/{eng}.png"))
                    };
                    c["last_employee_name"] = e["name"].clone();
                    c["last_employee_color"] = e["color"].clone();
                    c["last_employee_initials"] = e["initials"].clone();
                    c["last_employee_engine"] = json!(eng);
                    c["last_employee_avatar"] = json!(if av_path.is_file() {
                        av_path.to_string_lossy().to_string()
                    } else {
                        String::new()
                    });
                } else if !st(c, "last_agent_engine").is_empty() {
                    let eng = st(c, "last_agent_engine");
                    let av_path = self.db.assets.join(format!("avatars/{eng}.png"));
                    c["last_employee_engine"] = json!(eng);
                    c["last_employee_avatar"] = json!(if av_path.is_file() {
                        av_path.to_string_lossy().to_string()
                    } else {
                        String::new()
                    });
                }
            }
        }
        Ok(projects)
    }

    pub fn snapshot(&mut self) -> Result<V> {
        let cid = self.current.clone();
        let p = self.db.context(&cid)?;
        let mut members = self.db.members(&p)?;
        for e in &mut members {
            let eng = st(e, "engine").to_owned();
            if !st(e, "avatar").is_empty() && !Path::new(st(e, "avatar")).is_file() {
                e["avatar"] = json!("");
            }
            if let Some(det) = self.detection["engines"].get(&eng) {
                e["cli_available"] = det["available"].clone();
                e["cli_status"] = det["status"].clone();
            }
        }
        let mut ms = self.db.messages(&cid, self.limit)?;
        let total: i64 = self.db.conn.query_row(
            "SELECT count(*) FROM messages WHERE conversation_id=?",
            [&cid],
            |r| r.get(0),
        )?;
        let mut ids = vec![];
        let mut patch = vec![];
        let mut next = HashMap::new();
        for m in &mut ms {
            self.jobs.overlay(m);
            let id = st(m, "id").to_owned();
            let tl_len = m["timeline"].as_array().map_or(0, Vec::len);
            let sig = (st(m, "content").len(), st(m, "status").to_owned(), tl_len);
            if sig.1 == "streaming" || self.sent.get(&id) != Some(&sig) {
                tools::rich(m, &p);
                patch.push(m.clone());
            }
            next.insert(id.clone(), sig);
            ids.push(id);
        }
        self.sent = next;
        let cfg = &self.db.cfg;
        let drafts = if self.draft_init {
            self.draft_init = false;
            self.drafts.clone()
        } else {
            V::Null
        };
        let mobile = self.mobile.view(&self.db)?;
        let busy = self.jobs.busy(&cid);
        let status_str = self.jobs.status_text(&cid);
        let user_av = {
            let raw = st(cfg, "user_avatar_path");
            if !raw.is_empty() && Path::new(raw).is_file() {
                raw.to_owned()
            } else {
                String::new()
            }
        };
        let projects_list = self.chats()?;
        let mut flat_chats: Vec<V> = Vec::new();
        for proj in &projects_list {
            for c in proj["chats"].as_array().into_iter().flatten() {
                flat_chats.push(c.clone());
            }
        }
        flat_chats.sort_by(|a, b| {
            let key = |x: &V| {
                (
                    !flag(x, "busy"),
                    !(x["unread"].as_i64().unwrap_or(0) > 0),
                    !flag(x, "pinned"),
                )
            };
            key(a)
                .cmp(&key(b))
                .then_with(|| st(b, "last_ts").cmp(st(a, "last_ts")))
        });
        let mut view = json!({
            "type": "state",
            "id": cid,
            "pid": p["id"],
            "project": p["name"],
            "is_scratch": self.db.is_scratch_workdir(st(&p, "workdir")),
            "directory": p["workdir"],
            "dir_exists": Path::new(st(&p, "workdir")).is_dir(),
            "title": p["title"],
            "conv_pinned": p["conv_pinned"],
            "mode": "parallel",
            "relay": true,
            "extra": p["extra_workdirs"],
            "projects": projects_list,
            "flat_chats": flat_chats,
            "members": members,
            "ids": ids,
            "patch": patch,
            "last": p["last_employee_id"],
            "bound": p["bound_employee_id"],
            "busy": busy,
            "running_ids": self.jobs.running(&cid),
            "steerable_ids": self.jobs.live_steerable(&cid),
            "status": status_str,
            "older": (total - ms.len() as i64).max(0),
            "queue": self.jobs.queued(&cid),
            "requests": self.jobs.requests(),
            "user": cfg["user_name"],
            "user_avatar": user_av,
            "resume": cfg["use_session_resume"],
            "drafts": drafts,
            "full_files": cfg["native_full_files"],
            "notify": cfg["desktop_notify"],
            "simulation": cfg["simulation_mode"],"draft_height":cfg["draft_height"],
            "tray": self.tray,
            "attachments": self.db.home.join("attachments"),
            "data_dir": self.db.home,
            "workspaces_dir": self.db.home.join("workspaces"),
            "quotas": self.quota_cache,
            "quota_loading": self.quota_busy.iter().cloned().collect::<Vec<_>>(),
            "detection": self.detection,
            "remote": mobile["remote"],
            "devices": mobile["devices"],
            "pairs": mobile["pairs"],
            "qr": mobile["qr"],
            "qr_payload": mobile["qr_payload"],
            "pair_code": mobile["pair_code"],
            "lan_url": mobile["lan_url"],
            "wan_url": mobile["wan_url"],
            "wan": mobile["wan"],
            "tunnel_active": mobile["tunnel_active"],
            "tunnel_kind": mobile["tunnel_kind"],
            "tunnel_status": mobile["tunnel_status"],
            "tunnel_error": mobile["tunnel_error"],
            "tunnel_mode": mobile["tunnel_mode"],
        });
        view.as_object_mut()
            .unwrap()
            .extend(self.db.editor_data(&p)?.as_object().unwrap().clone());
        Ok(view)
    }

    pub fn command(&mut self, d: V) -> Result<()> {
        let op = st(&d, "op");
        let arg = st(&d, "arg");
        let cid = d["cid"].as_str().unwrap_or(&self.current).to_owned();
        let p = self.db.context(&cid)?;
        let pid = st(&p, "id").to_owned();
        match op {
            "select" => self.select(arg)?,
            "new" => {
                let target_pid = if arg.is_empty() { pid.as_str() } else { arg };
                let id = self.db.chat(target_pid, "新对话")?;
                self.select(&id)?;
                if self.mobile.on.is_some() {
                    self.mobile.broadcast(json!({
                        "type": "conversation_created",
                        "project_id": target_pid,
                        "conversation_id": id,
                    }));
                }
            }
            "new_scratch" => {
                let id = self.db.new_scratch_chat()?;
                self.select(&id)?;
                if self.mobile.on.is_some()
                    && let Ok(ctx) = self.db.context(&id)
                {
                    self.mobile.broadcast(json!({
                        "type": "conversation_created",
                        "project_id": ctx["id"],
                        "conversation_id": id,
                    }));
                }
            }
            "project" => {
                let path = Path::new(arg);
                let new_pid = self.db.project(
                    path,
                    path.file_name().and_then(|p| p.to_str()).unwrap_or("新项目"),
                )?;
                let ids = self.db.rows(
                    "SELECT id FROM conversations WHERE project_id=? ORDER BY updated_at DESC LIMIT 1",
                    [&new_pid],
                )?;
                let id = if ids.is_empty() {
                    self.db.chat(&new_pid, "新对话")?
                } else {
                    st(&ids[0], "id").into()
                };
                self.select(&id)?;
            }
            "rename" | "rename_conv" => {
                ensure!(!arg.trim().is_empty(), "标题不能为空");
                let target_cid = if op == "rename_conv" && !st(&d, "target").is_empty() {
                    st(&d, "target")
                } else {
                    cid.as_str()
                };
                self.db.conn.execute(
                    "UPDATE conversations SET title=? WHERE id=?",
                    params![arg.trim(), target_cid],
                )?;
                self.db.set_title_source(target_cid, "user");
            }
            "rename_project" => {
                ensure!(!arg.trim().is_empty(), "项目名称不能为空");
                let target_pid = if !st(&d, "pid").is_empty() {
                    st(&d, "pid")
                } else {
                    pid.as_str()
                };
                self.db.conn.execute(
                    "UPDATE projects SET name=?,updated_at=? WHERE id=?",
                    params![arg.trim(), now(), target_pid],
                )?;
            }
            "change_project_dir" => {
                let target_pid = if !st(&d, "pid").is_empty() {
                    st(&d, "pid")
                } else {
                    pid.as_str()
                };
                let dir = arg.trim();
                ensure!(
                    Path::new(dir).is_absolute() && Path::new(dir).is_dir(),
                    "请选择有效的本地目录"
                );
                let bindings = tools::detect_project_bindings(dir);
                self.db.conn.execute(
                    "UPDATE projects SET workdir=?,external_bindings=?,updated_at=? WHERE id=?",
                    params![dir, bindings.to_string(), now(), target_pid],
                )?;
                for row in self.db.rows("SELECT id FROM conversations WHERE project_id=?", [target_pid])? {
                    self.jobs.bump_epoch(st(&row, "id"));
                }
            }
            "add_extra_dir" => {
                let target_pid = if !st(&d, "pid").is_empty() {
                    st(&d, "pid")
                } else {
                    pid.as_str()
                };
                let dir = arg.trim();
                ensure!(Path::new(dir).is_dir(), "无效目录");
                let proj_row = self.db.one("SELECT workdir,extra_workdirs FROM projects WHERE id=?", [target_pid])?;
                ensure!(
                    norm_path_key(dir) != norm_path_key(st(&proj_row, "workdir")),
                    "该目录已是项目主目录"
                );
                let mut values = array(&proj_row, "extra_workdirs");
                if !values.iter().any(|a| norm_path_key(a) == norm_path_key(dir)) {
                    values.push(dir.to_owned());
                    self.db.conn.execute(
                        "UPDATE projects SET extra_workdirs=?,updated_at=? WHERE id=?",
                        params![json!(values).to_string(), now(), target_pid],
                    )?;
                }
            }
            "open_project_dir" => {
                let target_pid = if !arg.is_empty() { arg } else { pid.as_str() };
                if let Ok(pr) = self.db.one("SELECT workdir FROM projects WHERE id=?", [target_pid]) {
                    desktop::open_path(Path::new(st(&pr, "workdir")));
                }
            }
            "pin_project" => {
                let target = if arg.is_empty() { pid.as_str() } else { arg };
                self.db
                    .conn
                    .execute("UPDATE projects SET pinned=NOT pinned WHERE id=?", [target])?;
            }
            "delete_chat" | "delete_project" => {
                let target_cid = if !arg.is_empty() && op == "delete_chat" {
                    arg.to_owned()
                } else {
                    cid.clone()
                };
                let target_pid = if !arg.is_empty() && op == "delete_project" {
                    arg.to_owned()
                } else {
                    pid.clone()
                };
                if op == "delete_chat" {
                    ensure!(!self.jobs.busy(&target_cid), "请先停止该对话中运行中的任务");
                    self.jobs.bump_epoch(&target_cid);
                } else {
                    ensure!(
                        !self.jobs.busy_project(&self.db, &target_pid),
                        "请先停止该项目下运行中的任务"
                    );
                }
                let tx = self.db.conn.unchecked_transaction()?;
                let mut orphan_scratch_dir: Option<String> = None;
                if op == "delete_project" {
                    tx.execute("DELETE FROM projects WHERE id=?", [&target_pid])?;
                } else {
                    let parent_pid: Option<String> = tx
                        .query_row(
                            "SELECT project_id FROM conversations WHERE id=?",
                            [&target_cid],
                            |r| r.get(0),
                        )
                        .ok();
                    tx.execute("DELETE FROM conversations WHERE id=?", [&target_cid])?;
                    if let Some(ppid) = parent_pid {
                        let rem: i64 = tx
                            .query_row(
                                "SELECT count(*) FROM conversations WHERE project_id=?",
                                [&ppid],
                                |r| r.get(0),
                            )
                            .unwrap_or(1);
                        let pdir: String = tx
                            .query_row("SELECT workdir FROM projects WHERE id=?", [&ppid], |r| r.get(0))
                            .unwrap_or_default();
                        if rem == 0 && self.db.is_scratch_workdir(&pdir) {
                            let _ = tx.execute("DELETE FROM projects WHERE id=?", [&ppid]);
                            orphan_scratch_dir = Some(pdir);
                        }
                    }
                }
                if self
                    .db
                    .rows("SELECT id FROM projects LIMIT 1", [])?
                    .is_empty()
                {
                    let root = self.db.home.join("workspaces/general");
                    std::fs::create_dir_all(&root)?;
                    let fallback_pid = id();
                    tx.execute(
                        "INSERT INTO projects(id,name,workdir,pinned,created_at,updated_at)VALUES(?,?,?,1,?,?)",
                        params![fallback_pid, "通用工作台", root.to_string_lossy(), now(), now()],
                    )?;
                }
                tx.commit()?;
                if let Some(sdir) = orphan_scratch_dir {
                    let _ = std::fs::remove_dir(&sdir);
                }
                if self.db.context(&self.current).is_err() {
                    let next_p = self
                        .db
                        .one("SELECT id FROM projects ORDER BY pinned DESC,updated_at DESC LIMIT 1", [])?;
                    let next_pid = st(&next_p, "id").to_owned();
                    let next_c = if let Some(item) = self
                        .db
                        .rows(
                            "SELECT id FROM conversations WHERE project_id=? ORDER BY pinned DESC,updated_at DESC LIMIT 1",
                            [&next_pid],
                        )?
                        .first()
                    {
                        st(item, "id").to_owned()
                    } else {
                        self.db.chat(&next_pid, "新对话")?
                    };
                    self.select(&next_c)?;
                }
            }
            "pin" => {
                let target = if arg.is_empty() { cid.as_str() } else { arg };
                self.db.conn.execute(
                    "UPDATE conversations SET pinned=NOT pinned WHERE id=?",
                    [target],
                )?;
            }
            "collapse" => {
                self.db
                    .conn
                    .execute("UPDATE projects SET collapsed=NOT collapsed WHERE id=?", [arg])?;
            }
            "dispatch" => {
                self.db.conn.execute(
                    "UPDATE projects SET dispatch_mode=CASE dispatch_mode WHEN 'parallel' THEN 'sequential' ELSE 'parallel' END WHERE id=?",
                    [&pid],
                )?;
            }
            "relay" => {
                self.db
                    .conn
                    .execute("UPDATE projects SET auto_relay=NOT auto_relay WHERE id=?", [&pid])?;
            }
            "mute" | "extra" => {
                let key = if op == "mute" {
                    "muted_members"
                } else {
                    "extra_workdirs"
                };
                let mut values = array(&p, key);
                if values.iter().any(|a| {
                    if op == "extra" {
                        norm_path_key(a) == norm_path_key(arg)
                    } else {
                        a == arg
                    }
                }) {
                    values.retain(|a| {
                        if op == "extra" {
                            norm_path_key(a) != norm_path_key(arg)
                        } else {
                            a != arg
                        }
                    });
                } else {
                    if op == "extra" {
                        ensure!(Path::new(arg).is_dir(), "无效目录");
                        ensure!(
                            norm_path_key(arg) != norm_path_key(st(&p, "workdir")),
                            "该目录已是项目主目录"
                        );
                    }
                    values.push(arg.to_owned());
                }
                self.db.conn.execute(
                    &format!("UPDATE projects SET {key}=? WHERE id=?"),
                    params![json!(values).to_string(), pid],
                )?;
            }
            "save_form" => {
                let workdir_changed = self.db.save_form(&d, &pid)?;
                if workdir_changed {
                    self.jobs.bump_epoch(&cid);
                }
                if arg == "new_project"
                    && let Ok(np) = self
                        .db
                        .one("SELECT id FROM projects ORDER BY created_at DESC,rowid DESC LIMIT 1", [])
                {
                    let npid = st(&np, "id").to_owned();
                    let nc = self.db.chat(&npid, "新对话")?;
                    self.select(&nc)?;
                }
                self.window.emit(json!({"type": "saved"}));
            }
            "delete_employee" => {
                self.db.delete_employee(arg)?;
            }
            "setting" => {
                ensure!(
                    matches!(
                        arg,
                        "simulation_mode"
                            | "desktop_notify"
                            | "use_session_resume"
                            | "native_full_files"
                    ),
                    "未知设置"
                );
                ensure!(
                    arg != "simulation_mode" || !self.jobs.any(),
                    "请先等待当前任务结束"
                );
                if arg == "native_full_files" {
                    self.mobile.peers.lock().unwrap().clear();
                }
                toggle(&mut self.db.cfg, arg);
                self.db.save_cfg()?;
            }
            "enable" => {
                self.db
                    .conn
                    .execute("UPDATE employees SET enabled=NOT enabled WHERE id=?", [arg])?;
            }
            "employee" => {
                for (k, col) in [
                    ("model", "model"),
                    ("effort", "reasoning_effort"),
                    ("codex_speed", "codex_speed"),
                    ("role", "role"),
                    ("prompt", "system_prompt"),
                    ("permission", "permission_mode"),
                ] {
                    if let Some(value) = d[k].as_str() {
                        self.db.conn.execute(
                            &format!("UPDATE employees SET {col}=? WHERE id=?"),
                            params![value, arg],
                        )?;
                    }
                }
                // When model changes, reset reasoning_effort if it is no longer valid for the newly selected model
                if let Some(new_model) = d["model"].as_str()
                    && let Ok(emp) = self.db.one("SELECT engine,reasoning_effort FROM employees WHERE id=?", [arg])
                {
                    let cur_eff = st(&emp, "reasoning_effort");
                    if !cur_eff.is_empty() {
                        let eng = st(&emp, "engine");
                        let prof = tools::detect_local_profile_in(eng, &self.db.cfg["engines"][eng], Some(Path::new(st(&p, "workdir"))));
                        let valid = prof.efforts_for_model(new_model);
                        if !valid.iter().any(|x| x == cur_eff) {
                            let _ = self.db.conn.execute(
                                "UPDATE employees SET reasoning_effort='' WHERE id=?",
                                [arg],
                            );
                        }
                    }
                }
                if let Some(path) = d["executable"].as_str() {
                    ensure!(
                        path.is_empty() || Path::new(path).is_file(),
                        "可执行文件不存在"
                    );
                    let e = self
                        .db
                        .one("SELECT engine FROM employees WHERE id=?", [arg])?;
                    self.db.cfg["engines"][st(&e, "engine")]["executable"] = json!(path);
                    self.db.save_cfg()?;
                }
            }
            "older" => self.limit += 80,
            "send" | "retry" => {
                self.jobs.enqueue(&self.db, &cid, &d, &self.tx)?;
                if op == "send" {
                    self.window.emit(json!({"type": "sent", "cid": cid}));
                }
            }
            "answer" => {
                self.jobs.answer(arg, d.clone())?;
                self.mobile
                    .broadcast(json!({"type": "interaction_resolved", "interaction_id": arg}));
            }
            "cancel" | "promote" => {
                self.jobs
                    .queued_action(&self.db, arg, op == "promote", &self.tx)?;
            }
            "stop" => {
                self.jobs.stop(&cid);
                if self.mobile.on.is_some() {
                    self.mobile
                        .broadcast(json!({"type": "batch_done", "conversation_id": cid}));
                }
            }
            "drafts" => {
                self.drafts = d["drafts"].clone();
            }
            "draft_height"=>{
               if let Some(h)=d["height"].as_f64(){self.db.cfg["draft_height"]=json!(h.clamp(54.,640.));self.db.save_cfg()?;}
            }
            "save_bounds" => {
                self.db.cfg["window_bounds"] = d["bounds"].clone();
                let _ = self.db.save_cfg();
            }
            "open_path" => {
                desktop::open_path(Path::new(arg));
            }
            "focus" => {
                self.focused = d["arg"] == true;
                if self.focused {
                    self.db
                        .conn
                        .execute("UPDATE conversations SET unread=0 WHERE id=?", [&cid])?;
                }
            }
            "quota" => {
                let eng = if matches!(arg, "codex" | "antigravity" | "deepseek") {
                    arg.to_owned()
                } else {
                    st(&self.db.one("SELECT engine FROM employees WHERE id=?", [arg])?, "engine").to_owned()
                };
                let open_modal = flag(&d, "modal");
                let force = flag(&d, "force");
                // Clicking a battery shows the cached snapshot without forcing a network query;
                // user clicks the manual refresh icon (`force: true`) when they want fresh data.
                if open_modal && !force && self.quota_cache.get(&eng).is_some_and(|v| v["ok"] == true) {
                    self.window.emit(json!({"type": "result", "key": format!("quota:{eng}"), "result": self.quota_cache[&eng]}));
                } else {
                    self.spawn_quota_refresh(&eng, open_modal);
                }
            }
            "external" | "formula" | "detect" => {
                let tx = self.tx.clone();
                let cfg = self.db.cfg.clone();
                let key = match op {
                    "formula" => format!("formula:{arg}"),
                    _ => op.into(),
                };
                let input = match op {
                    "formula" => {
                        self.db
                            .one("SELECT content FROM messages WHERE id=?", [arg])?["content"]
                            .clone()
                    }
                    "external" => json!({
                        "engine": st(&d, "engine"),
                        "q": arg,
                        "refresh": flag(&d, "refresh"),
                    }),
                    _ => json!(arg),
                };
                let home = self.db.home.clone();
                let op_owned = op.to_owned();
                thread::spawn(move || {
                    let value = match op_owned.as_str() {
                        "detect" => {
                            let _ = tools::probe_dynamic_profiles(&cfg, &home);
                            let _ = tx.send(Event::ProfilesReady);
                            tools::detect_all_engines(&cfg)
                        }
                        _ => tools::query(&key, input, &cfg, &home)
                            .unwrap_or_else(|e| json!({"error": e.to_string()})),
                    };
                    let _ = tx.send(Event::Result(key, value));
                });
            }
            "test_remote" => {
                let origin = {
                    let ts = self.mobile.tunnel.snapshot();
                    if !ts.origin.is_empty() {
                        ts.origin
                    } else {
                        st(&self.db.cfg, "remote_custom_url").to_owned()
                    }
                };
                ensure!(!origin.is_empty(), "尚未开启公网隧道或配置固定地址");
                let ping_path = format!("{}/api/ping", self.mobile.prefix);
                let tx = self.tx.clone();
                thread::spawn(move || {
                    let t0 = Instant::now();
                    let stop = std::sync::atomic::AtomicBool::new(false);
                    let ok = crate::tunnel::verify_tunnel_ping(
                        &origin,
                        &ping_path,
                        Duration::from_secs(8),
                        &stop,
                    );
                    let ms = t0.elapsed().as_millis();
                    let v = if ok {
                        json!({"ok": true, "text": format!("外网连通正常（{ms} ms）：{origin}")})
                    } else {
                        json!({"ok": false, "error": format!("外网地址暂时不可达：{origin}")})
                    };
                    let _ = tx.send(Event::Result("test_remote".into(), v));
                });
            }
            "import" => {
                let cid = tools::import(&self.db, &d["item"])?;
                self.select(&cid)?;
            }
            "mobile" | "qr" | "pair" | "revoke" | "restore_device" | "delete_device"
            | "rename_device" | "tunnel" | "restart_tunnel" | "tunnel_mode" => {
                self.mobile.command(&mut self.db, &d, self.tx.clone())?;
            }
            "hide_window" => {
                self.window.emit(json!({"type": "hide"}));
            }
            "quit" => {
                self.jobs.stop("");
                self.mobile.stop();
                self.quit = true;
                self.window.emit(json!({"type": "hide"}));
            }
            _ => bail!("未识别操作 {op}"),
        }
        if self.mobile.on.is_some()
            && matches!(op, "send" | "retry" | "cancel" | "promote")
        {
            self.mobile.publish_changes(&self.db, &self.jobs, &cid)?;
        }
        if self.mobile.on.is_some()
            && matches!(op, "employee" | "enable" | "delete_employee")
            && let Ok(p) = self.db.context(&self.current)
            && let Ok(emps) = self.db.members(&p)
        {
            self.mobile
                .broadcast(json!({"type": "employees_updated", "employees": emps}));
        }
        Ok(())
    }

    pub(crate) fn process(&mut self, e: Event) -> Result<()> {
        match e {
            Event::Input(v) => self.command(v)?,
            Event::Closed(n) => {
                self.focused = false;
                if self.window.close(n) {
                    self.quit = true;
                }
                self.sent.clear();
                let _ = self.db.conn.execute_batch("PRAGMA shrink_memory;");
            }
            Event::Show => {
                self.window.show_with_bounds(&self.db.assets, &self.db.home, &self.db.cfg["window_bounds"])?;
                self.sent.clear();
                self.draft_init = true;
            }
            Event::ShowConversation(cid) => {
                let _ = self.select(&cid);
                self.window.show_with_bounds(&self.db.assets, &self.db.home, &self.db.cfg["window_bounds"])?;
                self.sent.clear();
                self.draft_init = true;
            }
            Event::TunnelChanged => {
                if self.mobile.on.is_some() {
                    let _ = self.mobile.refresh_qr(&self.db);
                }
            }
            Event::Update(mid, k, v) => {
                if k == "turn_split" {
                    let next_mid = st(&v, "next_mid").to_owned();
                    let sess = st(&v, "session").to_owned();
                    let meta = st(&v, "meta").to_owned();
                    if !next_mid.is_empty()
                        && let Ok(Some((cid, old_msg, new_msg))) =
                            self.jobs.commit_turn_split(&self.db, &mid, &next_mid, &sess, &meta)
                        && self.mobile.on.is_some()
                    {
                        self.mobile.broadcast(json!({
                            "type": "message_done",
                            "conversation_id": cid,
                            "message_id": old_msg["id"],
                            "seq": old_msg["seq"],
                            "message": old_msg,
                            "content": old_msg["content"],
                            "status": "done",
                        }));
                        self.mobile.broadcast(json!({
                            "type": "message_start",
                            "conversation_id": cid,
                            "message": new_msg,
                            "running_employee_ids": self.jobs.running(&cid),
                            "running_employee_names": self.jobs.running_names(&cid),
                        }));
                    }
                    return Ok(());
                }
                if k == "title" {
                    if let Some(cid) = self.jobs.owner(&mid).map(str::to_owned)
                        && let Some(clean) = tools::sanitize_native_title(v.as_str().unwrap_or(""))
                    {
                        self.apply_native_title(&cid, &clean);
                    }
                    return Ok(());
                }
                let actual_mid = self.jobs.resolve_active_mid(&mid).to_owned();
                if let Some(cid) = self.jobs.owner(&actual_mid).map(str::to_owned) {
                    if k == "delta" && self.mobile.on.is_some() {
                        self.mobile.broadcast(json!({
                            "type": "message_delta",
                            "conversation_id": cid,
                            "message_id": actual_mid,
                            "delta": v,
                        }));
                    }
                    if k == "step" && self.mobile.on.is_some() {
                        self.mobile.broadcast(json!({
                            "type": "message_timeline",
                            "conversation_id": cid,
                            "message_id": actual_mid,
                            "event": v,
                        }));
                    }
                }
                if let Some(req) = self.jobs.update(&self.db, &mid, &k, v) {
                    if self.mobile.on.is_some() {
                        self.mobile
                            .broadcast(json!({"type": "interaction_request", "interaction": req}));
                    }
                    if !self.focused && flag(&self.db.cfg, "desktop_notify") {
                        desktop::notify(
                            &format!("{} 请求确认", st(&req, "employee_name")),
                            &format!("{}：{}", st(&req, "conversation_title"), st(&req, "summary")),
                            st(&req, "conversation_id"),
                        );
                    }
                }
            }
            Event::Finish(mid, err) => {
                let fin_info = self.jobs.finish_info(&mid);
                let actual_mid = self.jobs.resolve_active_mid(&mid).to_owned();
                let cid = self.jobs.finish(
                    &self.db,
                    &mid,
                    err,
                    if self.focused { &self.current } else { "" },
                    &self.tx,
                )?;
                if !cid.is_empty() {
                    let message = self.db.one("SELECT * FROM messages WHERE id=?", [&actual_mid])?;
                    let conv = self.db.one("SELECT title,unread FROM conversations WHERE id=?", [&cid])?;
                    // Trigger post-turn native CLI title lookup (if user hasn't manually renamed it)
                    if let Some((eng, sid)) = fin_info {
                        if !sid.is_empty() && self.db.get_title_source(&cid) != "user" {
                            let tx_t = self.tx.clone();
                            let cid_t = cid.clone();
                            let eng_t = eng.clone();
                            thread::spawn(move || {
                                for delay_ms in [300u64, 3500u64] {
                                    thread::sleep(Duration::from_millis(delay_ms));
                                    if let Some(title) = tools::lookup_native_session_title(&eng_t, &sid) {
                                        let _ = tx_t.send(Event::NativeTitle(cid_t, title));
                                        break;
                                    }
                                }
                            });
                        }
                        // Post-turn throttled quota/balance refresh (>= 3 min since last fetch)
                        if matches!(eng.as_str(), "codex" | "antigravity" | "deepseek")
                            && !flag(&self.db.cfg, "simulation_mode")
                        {
                            let age = chrono::Utc::now().timestamp()
                                - self.quota_cache[&eng]["fetched_at"].as_i64().unwrap_or(0);
                            if age >= 180 {
                                self.spawn_quota_refresh(&eng, false);
                            }
                        }
                    }
                    let preview: String = st(&message, "content")
                        .split_whitespace()
                        .collect::<Vec<_>>()
                        .join(" ")
                        .chars()
                        .take(90)
                        .collect();
                    if self.mobile.on.is_some() {
                        self.mobile.broadcast(json!({
                            "type": "message_done",
                            "conversation_id": cid,
                            "message_id": actual_mid,
                            "seq": message["seq"],
                            "unread": conv["unread"],
                            "summary": preview,
                            "message": message,
                            "content": message["content"],
                            "status": message["status"],
                            "running_employee_ids": self.jobs.running(&cid),
                            "running_employee_names": self.jobs.running_names(&cid),
                        }));
                        if !self.jobs.busy(&cid) {
                            self.mobile
                                .broadcast(json!({"type": "batch_done", "conversation_id": cid}));
                        }
                    }
                    if (!self.focused || cid != self.current)
                        && flag(&self.db.cfg, "desktop_notify")
                        && st(&message, "status") != "stopped"
                    {
                        desktop::notify(
                            &format!("{} · {}", st(&message, "sender_name"), st(&conv, "title")),
                            if preview.is_empty() { "已完成回复，点击查看" } else { &preview },
                            &cid,
                        );
                    }
                }
            }
            Event::PollQuota => {
                if !flag(&self.db.cfg, "simulation_mode") {
                    let interval = if self.window.opened { 600i64 } else { 1800i64 };
                    let now_ts = chrono::Utc::now().timestamp();
                    for eng in ["codex", "antigravity", "deepseek"] {
                        let age = now_ts - self.quota_cache[eng]["fetched_at"].as_i64().unwrap_or(0);
                        let recently_tried = self
                            .last_quota_attempt
                            .get(eng)
                            .is_some_and(|t| t.elapsed().as_secs() < 120);
                        if age >= interval && !recently_tried {
                            self.spawn_quota_refresh(eng, false);
                        }
                    }
                }
            }
            Event::QuotaUpdated(eng, val, emit_modal) => {
                self.quota_busy.remove(&eng);
                if val["ok"] == true {
                    self.quota_cache[&eng] = val.clone();
                    tools::save_quota_cache(&self.db.home, &self.quota_cache);
                } else if self.quota_cache.get(&eng).is_none() {
                    self.quota_cache[&eng] = val.clone();
                }
                if emit_modal {
                    self.window
                        .emit(json!({"type": "result", "key": format!("quota:{eng}"), "result": val}));
                }
            }
            Event::ProfilesReady => {
                self.detection = tools::detect_all_engines(&self.db.cfg);
            }
            Event::NativeTitle(cid, title) => {
                self.apply_native_title(&cid, &title);
            }
            Event::Result(key, r) => {
                if key == "detect" {
                    self.detection = r.clone();
                } else {
                    self.window
                        .emit(json!({"type": "result", "key": key, "result": r}));
                }
            }
            Event::Mobile(req, reply) => {
                let response = crate::mobile::handle(self, req)
                    .unwrap_or_else(|e| json!({"http_status": 400, "error": e.to_string()}));
                let _ = reply.send(response);
            }
        }
        Ok(())
    }
    fn apply_native_title(&self, cid: &str, title: &str) {
        if self.db.get_title_source(cid) == "user" {
            return;
        }
        let Ok(cur) = self.db.one("SELECT title FROM conversations WHERE id=?", [cid]) else {
            return;
        };
        if st(&cur, "title") == title {
            return;
        }
        if self
            .db
            .conn
            .execute("UPDATE conversations SET title=? WHERE id=?", params![title, cid])
            .is_ok()
        {
            self.db.set_title_source(cid, "cli");
        }
    }

    fn spawn_quota_refresh(&mut self, eng: &str, emit_modal: bool) {
        if !matches!(eng, "codex" | "antigravity" | "deepseek") || self.quota_busy.contains(eng) {
            return;
        }
        self.quota_busy.insert(eng.to_owned());
        self.last_quota_attempt.insert(eng.to_owned(), Instant::now());
        let tx = self.tx.clone();
        let cfg = self.db.cfg.clone();
        let eng_owned = eng.to_owned();
        thread::spawn(move || {
            let val = tools::quota(&eng_owned, &cfg)
                .unwrap_or_else(|e| json!({"ok": false, "error": e.to_string()}));
            let _ = tx.send(Event::QuotaUpdated(eng_owned, val, emit_modal));
        });
    }
}

fn ensure_embedded_assets(dir: &Path) -> std::path::PathBuf {
    let av = dir.join("avatars");
    let _ = std::fs::create_dir_all(&av);
    const FILES: &[(&str, &[u8])] = &[
        ("app_icon.png", include_bytes!("../assets/app_icon.png")),
        ("avatars/antigravity.png", include_bytes!("../assets/avatars/antigravity.png")),
        ("avatars/claude.png", include_bytes!("../assets/avatars/claude.png")),
        ("avatars/codex.png", include_bytes!("../assets/avatars/codex.png")),
        ("avatars/deepseek.png", include_bytes!("../assets/avatars/deepseek.png")),
    ];
    for (rel, bytes) in FILES {
        let dst = dir.join(rel);
        if !dst.is_file() {
            let _ = std::fs::write(&dst, bytes);
        }
    }
    dir.to_owned()
}

pub fn run() -> Result<()> {
    let exe = env::current_exe()?;
    let base = exe.parent().context("工作台目录不存在")?;
    let args = env::args().collect::<Vec<_>>();
    let stdio = args.iter().any(|a| a == "--stdio");
    let test = args.iter().any(|a| a == "--test-data");
    let root = if base.join("assets").is_dir() {
        base.to_owned()
    } else if base
        .parent()
        .and_then(Path::file_name)
        .is_some_and(|n| n == "target")
        && let Some(p) = base.parent().and_then(Path::parent)
        && p.join("assets").is_dir()
    {
        p.to_owned()
    } else {
        // Standalone single-file executable mode: keep all runtime files alongside the EXE.
        base.to_owned()
    };
    let data = if test {
        root.join(".local/native-test")
    } else {
        root.join("data")
    };
    let (tx, rx) = crossbeam_channel::unbounded();
    let Some(_lock) = desktop::single_instance(&data, tx.clone())? else {
        ensure!(!stdio, "已有后台实例");
        return Ok(());
    };
    let assets_dir = if root.join("assets/app_icon.png").is_file() {
        root.join("assets")
    } else {
        ensure_embedded_assets(&data.join("assets"))
    };
    let parent = root.parent().unwrap_or(&root);
    let project = parent.parent().unwrap_or(parent);
    let orig = if parent.file_name().is_some_and(|v| v == "desktop_gpui")
        && project.join("data/app.db").is_file()
    {
        project.join("data/app.db")
    } else {
        root.join("original/app.db")
    };
    let backup = if test || args.iter().any(|a| a == "--empty") {
        None
    } else {
        Some(orig.as_path())
    };
    let db = Db::open(data, backup, assets_dir)?;
    tools::load_dynamic_profiles_cache(&db.home);
    let quota_cache = tools::load_quota_cache(&db.home);
    let current = db.one(
        "SELECT id FROM conversations ORDER BY (id=(SELECT value FROM settings WHERE key='native_active')) DESC,updated_at DESC,rowid DESC LIMIT 1",
        [],
    )?;
    let tray = !stdio && desktop::tray(tx.clone());
    let detection = tools::detect_all_engines(&db.cfg);
    let mut a = App {
        current: st(&current, "id").into(),
        db,
        tx: tx.clone(),
        jobs: Scheduler::default(),
        window: WindowHost::new(tx.clone(), stdio),
        focused: true,
        tray,
        quit: false,
        mobile: Mobile::default(),
        limit: 80,
        sent: HashMap::new(),
        drafts: json!({}),
        draft_init: true,
        detection,
        quota_cache,
        quota_busy: HashSet::new(),
        last_quota_attempt: HashMap::new(),
    };

    // Background dynamic CLI model probing (`agy models`, `dsh --dump-config-schema`) + periodic quota polling
    if !test && !stdio {
        let tx_p = a.tx.clone();
        let cfg_p = a.db.cfg.clone();
        let home_p = a.db.home.clone();
        thread::spawn(move || {
            if tools::probe_dynamic_profiles(&cfg_p, &home_p) {
                let _ = tx_p.send(Event::ProfilesReady);
            }
        });
        let tx_q = a.tx.clone();
        thread::spawn(move || {
            thread::sleep(Duration::from_secs(4));
            loop {
                if tx_q.send(Event::PollQuota).is_err() {
                    break;
                }
                thread::sleep(Duration::from_secs(60));
            }
        });
    }

    // Auto-start mobile remote service (and tunnel) whenever remote is configured
    // (paired devices, custom URL, SSH target, or previously enabled), unless explicitly turned off by user.
    if !test && !flag(&a.db.cfg, "remote_user_disabled") {
        let has_devices: bool = a
            .db
            .conn
            .query_row(
                "SELECT count(*) FROM trusted_devices WHERE status='trusted'",
                [],
                |r| r.get::<_, i64>(0),
            )
            .unwrap_or(0)
            > 0;
        let has_tunnel_cfg = flag(&a.db.cfg, "remote_tunnel_enabled")
            || !st(&a.db.cfg, "remote_custom_url").trim().is_empty()
            || !st(&a.db.cfg, "remote_ssh_target").trim().is_empty();
        let remote_configured = flag(&a.db.cfg, "remote_enabled") || has_tunnel_cfg || has_devices;
        if remote_configured {
            if a.mobile.start_server(&a.db, a.tx.clone()).is_ok() {
                a.db.cfg["remote_enabled"] = json!(true);
                if has_tunnel_cfg {
                    a.db.cfg["remote_tunnel_enabled"] = json!(true);
                    let _ = a.mobile.start_tunnel(&a.db, a.tx.clone());
                }
                let _ = a.db.save_cfg();
            }
        }
    }

    a.window
        .show_with_bounds(&a.db.assets, &a.db.home, &a.db.cfg["window_bounds"])?;
    let mut dirty = true;
    let mut last = Instant::now() - Duration::from_secs(1);
    while !a.quit || a.jobs.any() {
        if dirty && last.elapsed() >= Duration::from_millis(65) {
            if a.window.opened && !a.quit {
                let snap = a.snapshot()?;
                a.window.emit(snap);
            }
            dirty = false;
            last = Instant::now();
        }
        let ev = if dirty {
            match rx.recv_timeout(Duration::from_millis(65).saturating_sub(last.elapsed())) {
                Ok(v) => v,
                Err(_) => continue,
            }
        } else {
            rx.recv()?
        };
        if let Err(err) = a.process(ev) {
            a.window
                .emit(json!({"type": "error", "error": format!("{err:#}")}));
        }
        dirty = true;
    }
    Ok(())
}

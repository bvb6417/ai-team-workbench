use crate::{
    engines::{self, Control, Turn},
    host::Event,
    storage::*,
    timeline,
};
use anyhow::{Context, Result, ensure};
use crossbeam_channel::Sender;
use rusqlite::params;
use serde_json::{Value as V, json};
use std::{
    collections::{HashMap, HashSet, VecDeque},
    path::Path,
    thread,
    time::Instant,
};

const VOICE_MODE_INSTRUCTION: &str = "【语音播报模式已开启】请使用双轨结构输出：先写 `[语音播报]`（约 120–260 字的自然口语核心结论，无 Markdown 符号或代码），再空一行写 `[完整回复]`（完整图文、公式与代码细节）。";

#[derive(Clone)]
pub struct Work {
    pub id: String,
    pub cid: String,
    pub text: String,
    pub files: Vec<String>,
    pub targets: Vec<String>,
    pub target_names: Vec<String>,
    pub voice_mode: bool,
    pub user_meta: String,
    pub created_at: String,
    depth: u64,
    record: bool,
}

pub struct Running {
    work: Work,
    emp: V,
    control: Sender<Control>,
    ready: bool,
    stopped: bool,
    epoch: u64,
    started_at: Instant,
    session: String,
    latest_steer_msg_id: String,
    content: String,
    meta: String,
    timeline: Vec<V>,
    tool_events: Vec<String>,
    requests: Vec<V>,
    pending_restart: Option<Work>,
}

#[derive(Default)]
pub struct Scheduler {
    active: HashMap<String, Running>,
    rebound: HashMap<String, String>,
    queue: VecDeque<Work>,
    epochs: HashMap<String, u64>,
}

fn engine_aliases(eng: &str) -> &'static [&'static str] {
    match eng {
        "codex" => &["codex", "cdx"],
        "claude" => &["claude", "cld"],
        "antigravity" => &["antigravity", "agy", "gemini"],
        "deepseek" => &["deepseek", "ds", "dsh", "小助手"],
        _ => &[],
    }
}

fn is_mention_boundary(rest: &str) -> bool {
    rest.chars()
        .next()
        .is_none_or(|c| !(c.is_ascii_alphanumeric() || c == '_'))
}

/// Full `@mention` parser matching legacy `orchestrator.parse_mentions`:
/// supports `@all`/`@所有人`/`@全员`/`@全体成员` (case-insensitive), full-width `＠`,
/// employee names containing spaces, and engine short aliases (`@cdx`, `@cld`, `@agy`, `@ds`, `@小助手`).
pub fn parse_mentions(text: &str, emps: &[V]) -> Vec<String> {
    let mut found: Vec<(usize, String)> = Vec::new();
    let mut search_from = 0;
    while search_from < text.len() {
        let slice = &text[search_from..];
        let Some(rel) = slice.find(['@', '＠']) else {
            break;
        };
        let at_pos = search_from + rel;
        let ch = text[at_pos..].chars().next().unwrap();
        let after_pos = at_pos + ch.len_utf8();
        let after = &text[after_pos..];
        let after_lower = after.to_lowercase();

        // 1. Check broadcast keywords first
        let mut matched_all = false;
        for kw in ["全体成员", "所有人", "全员", "all"] {
            if after_lower.starts_with(kw) && is_mention_boundary(&after_lower[kw.len()..]) {
                for e in emps {
                    found.push((at_pos, st(e, "id").to_owned()));
                }
                matched_all = true;
                break;
            }
        }
        if !matched_all {
            // 2. Match exact employee names (longest first, supporting spaces & CJK adjacency)
            let mut by_len: Vec<&V> = emps.iter().collect();
            by_len.sort_by_key(|e| std::cmp::Reverse(st(e, "name").len()));
            let mut hit = None;
            for e in &by_len {
                let ename = st(e, "name");
                if ename.is_empty() {
                    continue;
                }
                let elow = ename.to_lowercase();
                if after_lower.starts_with(&elow) && is_mention_boundary(&after_lower[elow.len()..]) {
                    hit = Some(st(e, "id").to_owned());
                    break;
                }
            }
            // 3. Fallback to unique engine short aliases (longest first, supporting CJK adjacency e.g. ＠小助手算一下)
            if hit.is_none() {
                let mut engine_counts: HashMap<&str, usize> = HashMap::new();
                for e in emps {
                    *engine_counts.entry(st(e, "engine")).or_default() += 1;
                }
                let mut alias_cands: Vec<(&str, String)> = Vec::new();
                for e in emps {
                    let eng = st(e, "engine");
                    if engine_counts.get(eng).copied().unwrap_or(0) == 1 {
                        for &alias in engine_aliases(eng) {
                            alias_cands.push((alias, st(e, "id").to_owned()));
                        }
                    }
                }
                alias_cands.sort_by_key(|(a, _)| std::cmp::Reverse(a.len()));
                for (alias, eid) in alias_cands {
                    if after_lower.starts_with(alias)
                        && is_mention_boundary(&after_lower[alias.len()..])
                    {
                        hit = Some(eid);
                        break;
                    }
                }
            }
            if let Some(eid) = hit {
                found.push((at_pos, eid));
            }
        }
        search_from = after_pos;
    }
    found.sort_by_key(|x| x.0);
    let mut out = Vec::new();
    for (_, eid) in found {
        if !out.contains(&eid) {
            out.push(eid);
        }
    }
    out
}

/// Parse trailing `@同事 任务` relay directives while skipping fenced code blocks
/// and preserving original top-to-bottom order.
pub fn parse_relay_requests(
    content: &str,
    sender_id: &str,
    sender_name: &str,
    emps: &[V],
) -> Vec<(String, String)> {
    // Strip fenced code blocks from consideration
    let mut lines: Vec<&str> = Vec::new();
    let mut in_fence = false;
    for ln in content.lines() {
        let t = ln.trim_start();
        if t.starts_with("```") || t.starts_with("~~~") {
            in_fence = !in_fence;
            continue;
        }
        if !in_fence {
            lines.push(ln);
        }
    }
    // Scan contiguous trailing relay lines from bottom up, then reverse to preserve order
    let mut raw_hits: Vec<(String, String)> = Vec::new();
    for ln in lines.iter().rev() {
        let trimmed = ln.trim();
        if trimmed.is_empty() {
            if raw_hits.is_empty() {
                continue;
            } else {
                break;
            }
        }
        if !trimmed.starts_with(['@', '＠']) {
            break;
        }
        let after = trimmed.trim_start_matches(['@', '＠']);
        let after_low = after.to_lowercase();
        let mut by_len: Vec<&V> = emps
            .iter()
            .filter(|e| st(e, "id") != sender_id)
            .collect();
        by_len.sort_by_key(|e| std::cmp::Reverse(st(e, "name").len()));
        let mut matched: Option<(&V, &str)> = None;
        for e in &by_len {
            let ename = st(e, "name");
            if !ename.is_empty() && after_low.starts_with(&ename.to_lowercase()) {
                let rest = &after[ename.len().min(after.len())..];
                let ok_sep = rest.is_empty()
                    || rest.starts_with(|c: char| c.is_whitespace() || ":：,，".contains(c));
                if ok_sep {
                    matched = Some((e, rest.trim_start_matches(|c: char| c.is_whitespace() || ":：,，".contains(c))));
                    break;
                }
            }
        }
        if matched.is_none() {
            let tok = after
                .split(|c: char| c.is_whitespace() || ":：,，".contains(c))
                .next()
                .unwrap_or("");
            let tok_low = tok.to_lowercase();
            let rest = after[tok.len()..]
                .trim_start_matches(|c: char| c.is_whitespace() || ":：,，".contains(c));
            let cands: Vec<&V> = by_len
                .iter()
                .copied()
                .filter(|e| engine_aliases(st(e, "engine")).contains(&tok_low.as_str()))
                .collect();
            if cands.len() == 1 {
                matched = Some((cands[0], rest));
            }
        }
        let Some((emp, task)) = matched else {
            break;
        };
        let target_id = st(emp, "id").to_owned();
        let target_name = st(emp, "name");
        let task_text = if task.is_empty() {
            format!("{sender_name} → {target_name}：请接力继续处理以上内容。")
        } else {
            format!("{sender_name} → {target_name}：{task}")
        };
        raw_hits.push((target_id, task_text));
    }
    raw_hits.reverse();
    // Deduplicate & merge multiple tasks to the same target in one round
    let mut merged: Vec<(String, String)> = Vec::new();
    for (tid, txt) in raw_hits {
        if let Some((_, existing)) = merged.iter_mut().find(|(id, _)| id == &tid) {
            existing.push('\n');
            existing.push_str(&txt);
        } else {
            merged.push((tid, txt));
        }
    }
    merged
}

impl Scheduler {
    pub fn bump_epoch(&mut self, cid: &str) {
        let e = self.epochs.entry(cid.to_owned()).or_insert(0);
        *e += 1;
    }

    pub fn epoch(&self, cid: &str) -> u64 {
        self.epochs.get(cid).copied().unwrap_or(0)
    }

    pub fn busy(&self, cid: &str) -> bool {
        self.active.values().any(|r| r.work.cid == cid)
    }

    pub fn busy_project(&self, db: &Db, pid: &str) -> bool {
        let cids: HashSet<String> = db
            .rows("SELECT id FROM conversations WHERE project_id=?", [pid])
            .unwrap_or_default()
            .into_iter()
            .map(|r| st(&r, "id").to_owned())
            .collect();
        self.active.values().any(|r| cids.contains(&r.work.cid))
    }

    pub fn owner(&self, mid: &str) -> Option<&str> {
        let actual = self.resolve_mid(mid);
        self.active.get(actual).map(|r| r.work.cid.as_str())
    }

    pub fn running(&self, cid: &str) -> Vec<String> {
        self.active
            .values()
            .filter(|r| r.work.cid == cid)
            .map(|r| st(&r.emp, "id").into())
            .collect()
    }

    pub fn running_names(&self, cid: &str) -> Vec<String> {
        self.active
            .values()
            .filter(|r| r.work.cid == cid)
            .map(|r| st(&r.emp, "name").into())
            .collect()
    }

    pub fn live_steerable(&self, cid: &str) -> Vec<String> {
        self.active
            .values()
            .filter(|r| r.work.cid == cid && r.ready && !r.stopped)
            .map(|r| st(&r.emp, "id").into())
            .collect()
    }

    pub fn status_text(&self, cid: &str) -> String {
        let names = self.running_names(cid);
        if names.is_empty() {
            String::new()
        } else {
            format!("{} 正在回复…", names.join("、"))
        }
    }

    pub fn any(&self) -> bool {
        !self.active.is_empty()
    }

    pub fn stop(&mut self, cid: &str) {
        self.queue.retain(|w| !cid.is_empty() && w.cid != cid);
        for r in self
            .active
            .values_mut()
            .filter(|r| cid.is_empty() || r.work.cid == cid)
        {
            r.stopped = true;
            r.pending_restart = None;
            r.requests.clear();
            let _ = r.control.send(Control::Stop);
        }
    }

    pub fn queued(&self, cid: &str) -> Vec<V> {
        self.queue
            .iter()
            .filter(|q| q.record && q.cid == cid)
            .map(|q| {
                json!({
                    "id": q.id,
                    "text": q.text,
                    "attachments": q.files,
                    "target_ids": q.targets,
                    "targets": q.target_names,
                    "voice_mode": q.voice_mode,
                    "created_at": q.created_at,
                })
            })
            .collect()
    }

    pub fn requests(&self) -> Vec<V> {
        self.active
            .values()
            .flat_map(|r| r.requests.iter().cloned())
            .collect()
    }

    pub fn answer(&mut self, id: &str, d: V) -> Result<()> {
        for r in self.active.values_mut() {
            if let Some(pos) = r
                .requests
                .iter()
                .position(|q| st(q, "id") == id && !id.is_empty())
            {
                let mut payload = d;
                payload["interaction_id"] = json!(id);
                r.control
                    .send(Control::Answer(payload))
                    .map_err(|_| anyhow::anyhow!("任务已结束"))?;
                r.requests.remove(pos);
                return Ok(());
            }
        }
        anyhow::bail!("审批已结束")
    }

    pub fn enqueue(&mut self, db: &Db, cid: &str, d: &V, tx: &Sender<Event>) -> Result<()> {
        let p = db.context(cid)?;
        let mut text = st(d, "arg").trim().to_owned();
        let mut files = array(d, "files");
        let voice_mode = flag(d, "voice_mode");
        let user_meta = st(d, "user_meta").to_owned();
        let mut targets = vec![];
        let emps = db
            .employees()?
            .into_iter()
            .filter(|e| flag(e, "enabled"))
            .collect::<Vec<_>>();

        if d["op"] == "retry" {
            let orig = db.one(
                "SELECT * FROM messages WHERE id=? AND conversation_id=? AND sender_type='agent'",
                params![text, cid],
            )?;
            let sender_id = st(&orig, "sender_id").to_owned();
            ensure!(
                emps.iter().any(|e| st(e, "id") == sender_id),
                "该员工已停用或在当前项目中被静音"
            );
            let user = db
                .one(
                    "SELECT * FROM messages WHERE conversation_id=? AND sender_type='user' AND seq<? ORDER BY seq DESC LIMIT 1",
                    params![cid, orig["seq"].as_i64()],
                )
                .ok();
            if let Some(u) = user {
                text = st(&u, "content").into();
                files = array(&u, "attachments");
            } else {
                text = "请继续处理上一轮任务。".into();
                files = vec![];
            }
            targets.push(sender_id);
        } else {
            targets = parse_mentions(&text, &emps);
            if targets.is_empty() {
                // Precedence: prefer_running (when busy) -> bound_employee_id -> last_employee_id
                let running_now = self.running(cid);
                if !running_now.is_empty() {
                    for rid in running_now {
                        if emps.iter().any(|e| st(e, "id") == rid) && !targets.contains(&rid) {
                            targets.push(rid);
                        }
                    }
                }
                if targets.is_empty() {
                    for key in ["bound_employee_id", "last_employee_id"] {
                        if emps.iter().any(|e| e["id"] == p[key]) {
                            targets.push(st(&p, key).into());
                            break;
                        }
                    }
                }
            }
        }
        ensure!(!text.is_empty() || !files.is_empty(), "消息不能为空");
        if !targets.is_empty() {
            ensure!(Path::new(st(&p, "workdir")).is_dir(), "项目目录不可访问");
        }
        let target_names: Vec<String> = targets
            .iter()
            .filter_map(|tid| {
                emps.iter()
                    .find(|e| st(e, "id") == tid)
                    .map(|e| st(e, "name").to_owned())
            })
            .collect();
        let w = Work {
            id: id(),
            cid: cid.into(),
            text,
            files,
            targets,
            target_names,
            voice_mode,
            user_meta,
            created_at: now(),
            depth: 0,
            record: d["op"] != "retry",
        };
        if self.busy(cid) && d["mode"] == "queue" {
            self.queue.push_back(w);
            return Ok(());
        }
        self.start(db, w, tx)
    }

    pub fn queued_action(
        &mut self,
        db: &Db,
        key: &str,
        run: bool,
        tx: &Sender<Event>,
    ) -> Result<()> {
        let idx = self
            .queue
            .iter()
            .position(|w| w.id == key)
            .context("任务不在队列中")?;
        let mut w = self.queue.remove(idx).unwrap();
        if run {
            if w.user_meta.is_empty() {
                w.user_meta = "排队插话".into();
            }
            self.start(db, w, tx)?;
        }
        Ok(())
    }

    fn build_prompts(
        &self,
        db: &Db,
        cid: &str,
        project: &V,
        emp: &V,
        all: &[V],
        w: &Work,
        session_id: &str,
        cursor_msg_id: &str,
    ) -> Result<(String, String)> {
        let eid = st(emp, "id");
        let ename = st(emp, "name");
        let peers = all
            .iter()
            .filter(|e| e["id"] != *eid)
            .map(|e| st(e, "name"))
            .collect::<Vec<_>>()
            .join("、");
        let max_rounds = project["max_relay_rounds"]
            .as_u64()
            .unwrap_or(2)
            .min(5);
        let relay = if !peers.is_empty() {
            if w.depth < max_rounds {
                format!(
                    "【群内协作】你是{ename}。可接力的同事有：{peers}。需要同事执行任务时，在最终回复末尾单独写一行「@员工全名 具体任务」，多人各写一行。"
                )
            } else {
                "【群内协作】已到本次接力轮数上限，请直接在群内交付结果，不再 @ 其他同事。".into()
            }
        } else {
            format!("【群内协作】你是{ename}。")
        };

        let extras = array(project, "extra_workdirs");
        let extra_section = if extras.is_empty() {
            String::new()
        } else {
            format!("【项目附加目录】{}\n", extras.join("；"))
        };
        let voice_section = if w.voice_mode {
            format!("{VOICE_MODE_INSTRUCTION}\n")
        } else {
            String::new()
        };
        let attach_section = if w.files.is_empty() {
            String::new()
        } else {
            format!("【本轮附件】\n{}\n", w.files.iter().map(|f| format!("- {f}")).collect::<Vec<_>>().join("\n"))
        };
        let sys_prompt = st(emp, "system_prompt").trim();
        let sys_prefix = if sys_prompt.is_empty() {
            String::new()
        } else {
            format!("{sys_prompt}\n")
        };

        let format_history = |msgs: &[V], exclude_self: bool| -> String {
            let mut out = String::new();
            for m in msgs {
                if st(m, "sender_type") == "system" {
                    continue;
                }
                if !matches!(st(m, "status"), "done" | "stopped") {
                    continue;
                }
                if exclude_self && st(m, "sender_id") == eid {
                    continue;
                }
                let body = st(m, "content").trim();
                let atts = array(m, "attachments");
                if body.is_empty() && atts.is_empty() {
                    continue;
                }
                let ts = short_time(st(m, "timestamp"));
                let att_tag = if atts.is_empty() {
                    String::new()
                } else {
                    format!(" [附件: {}]", atts.join(", "))
                };
                out.push_str(&format!("[{ts}] {}: {body}{att_tag}\n", st(m, "sender_name")));
            }
            out
        };

        let full_msgs = db.messages_all(cid)?;
        let full_ctx = format_history(&full_msgs, false);
        let full_prompt = format!(
            "{sys_prefix}【项目名称】{}\n【项目主目录】{}\n{extra_section}【工作文件约定】本项目产出的代码、数据、图表与文档请优先保存至项目主目录，引用本地文件使用 Markdown 链接 `[文件名](绝对路径)`。\n{relay}\n{voice_section}{attach_section}\n【近期对话】\n{full_ctx}\n请结合以上对话直接回复最新一条消息：\n{}",
            st(project, "name"),
            st(project, "workdir"),
            w.text
        );

        let primary_prompt = if !session_id.is_empty() && !cursor_msg_id.is_empty() {
            let delta_msgs = db.messages_since_all(cid, cursor_msg_id)?;
            let delta_ctx = format_history(&delta_msgs, true);
            let relay_tag = if w.depth > 0 {
                format!("【本轮接力任务】\n{}\n", w.text)
            } else {
                String::new()
            };
            format!(
                "{voice_section}{attach_section}{relay_tag}【新增对话】\n{delta_ctx}\n请针对最新消息继续处理：\n{}",
                w.text
            )
        } else {
            full_prompt.clone()
        };

        Ok((primary_prompt, full_prompt))
    }

    fn start(&mut self, db: &Db, mut w: Work, tx: &Sender<Event>) -> Result<()> {
        let cid = w.cid.clone();
        let project = db.context(&cid)?;
        let mut all = db.employees()?;
        all.retain(|e| flag(e, "enabled"));

        let mut user_msg_id = String::new();
        if w.record {
            let user = json!({"id":"user","name":db.cfg["user_name"].as_str().unwrap_or("我"),"engine":""});
            let mut meta_parts = Vec::new();
            if !w.user_meta.is_empty() {
                meta_parts.push(w.user_meta.clone());
            } else if self.busy(&cid) {
                let any_overlap = w.targets.iter().any(|tid| {
                    self.active
                        .values()
                        .any(|r| r.work.cid == cid && st(&r.emp, "id") == tid)
                });
                if any_overlap {
                    let live = w.targets.iter().any(|tid| {
                        self.active
                            .values()
                            .any(|r| r.work.cid == cid && st(&r.emp, "id") == tid && r.ready)
                    });
                    meta_parts.push(if live { "实时插话" } else { "中途插入" }.into());
                } else if !w.targets.is_empty() {
                    meta_parts.push("并行发送".into());
                }
            }
            if w.voice_mode {
                meta_parts.push("🎧 朗读".into());
            }
            user_msg_id = db.add_with_meta(
                &cid,
                "user",
                &user,
                &w.text,
                &json!(w.files),
                "done",
                &meta_parts.join(" · "),
                "",
            )?;
            let title = w
                .text
                .split_whitespace()
                .filter(|s| !s.starts_with(['@', '＠']))
                .collect::<Vec<_>>()
                .join(" ")
                .chars()
                .take(20)
                .collect::<String>();
            if !title.is_empty() {
                let updated = db.conn.execute(
                    "UPDATE conversations SET title=? WHERE id=? AND title IN ('日常协作对话','新对话')",
                    params![title, cid],
                )?;
                if updated > 0 {
                    db.set_title_source(&cid, "first_msg");
                }
            }
            w.record = false;
        }

        // Always run multiple mentioned employees in parallel (sequential dispatch retired).

        // Cross-agent Antigravity brain directory sharing
        let agy_brain_dir = db
            .rows(
                "SELECT s.session_id FROM conversation_sessions s JOIN employees e ON e.id=s.employee_id WHERE s.conversation_id=? AND e.engine='antigravity' LIMIT 1",
                [&cid],
            )
            .ok()
            .and_then(|rows| rows.first().map(|r| st(r, "session_id").to_owned()))
            .and_then(|sid| crate::tools::find_agy_brain_dir(&sid))
            .map(|p| p.to_string_lossy().to_string());

        for eid in &w.targets {
            let Some(emp) = all.iter().find(|e| e["id"] == *eid) else {
                continue;
            };
            // Check if THIS exact employee is already running in this conversation
            if let Some(old_mid) = self
                .active
                .iter()
                .find(|(_, v)| v.work.cid == cid && v.emp["id"] == *eid)
                .map(|(k, _)| k.clone())
            {
                let can_live = self.active.get(&old_mid).is_some_and(|r| {
                    let eng = st(&r.emp, "engine");
                    let imgs_ok = w.files.is_empty() || matches!(eng, "codex" | "antigravity");
                    r.ready && !r.stopped && imgs_ok
                });
                if can_live {
                    let steer_text = format!("【中途插入指令】\n{}", w.text);
                    if let Some(r) = self.active.get_mut(&old_mid) {
                        if !user_msg_id.is_empty() {
                            r.latest_steer_msg_id = user_msg_id.clone();
                        }
                        if r.control
                            .send(Control::Steer(steer_text, w.files.clone()))
                            .is_ok()
                        {
                            continue;
                        }
                    }
                }
                // Restart-steer: stop THIS employee only and attach `pending_restart` directly
                // (never deadlocks even if another colleague is still running in parallel!)
                let mut next = w.clone();
                next.id = id();
                next.targets = vec![eid.clone()];
                next.target_names = vec![st(emp, "name").to_owned()];
                if let Some(r) = self.active.get_mut(&old_mid) {
                    r.stopped = true;
                    r.pending_restart = Some(next);
                    let _ = r.control.send(Control::Stop);
                }
                continue;
            }

            let (session, cursor) = db.session_with_cursor(&cid, eid)?;
            let (prompt, fallback_prompt) =
                self.build_prompts(db, &cid, &project, emp, &all, &w, &session, &cursor)?;
            let mut proj_for_turn = project.clone();
            if st(emp, "engine") != "antigravity"
                && let Some(ref brain) = agy_brain_dir
            {
                let mut ex = array(&proj_for_turn, "extra_workdirs");
                if !ex.iter().any(|x| norm_path_key(x) == norm_path_key(brain)) {
                    ex.push(brain.clone());
                    proj_for_turn["extra_workdirs"] = json!(ex);
                }
            }
            let mid = db.add(&cid, "agent", emp, "", &json!([]), "streaming")?;
            db.conn.execute(
                "UPDATE conversations SET last_employee_id=? WHERE id=?",
                params![eid, cid],
            )?;
            let (control, rx) = crossbeam_channel::unbounded();
            let epoch = self.epoch(&cid);
            self.active.insert(
                mid.clone(),
                Running {
                    emp: emp.clone(),
                    work: w.clone(),
                    control,
                    ready: false,
                    stopped: false,
                    epoch,
                    started_at: Instant::now(),
                    latest_steer_msg_id: String::new(),
                    content: String::new(),
                    meta: String::new(),
                    timeline: vec![],
                    tool_events: vec![],
                    session: session.clone(),
                    requests: vec![],
                    pending_restart: None,
                },
            );
            let t = Turn {
                home: db.home.clone(),
                employee: emp.clone(),
                project: proj_for_turn,
                cfg: db.cfg.clone(),
                files: w.files.clone(),
                session,
                prompt,
                fallback_prompt,
                mid,
            };
            let out = tx.clone();
            thread::spawn(move || engines::run(t, rx, out));
        }
        Ok(())
    }

    /// Commit an engine-confirmed FIFO turn split: finalize old bubble as `done`,
    /// insert the new streaming bubble AFTER the user's steer message, and re-key `active`.
    pub fn commit_turn_split(
        &mut self,
        db: &Db,
        old_mid: &str,
        new_mid: &str,
        session: &str,
        meta: &str,
    ) -> Result<Option<(String, V, V)>> {
        let actual_old = self.resolve_mid(old_mid).to_owned();
        let Some(mut r) = self.active.remove(&actual_old) else {
            return Ok(None);
        };
        let cid = r.work.cid.clone();
        let mut prev_tl = std::mem::take(&mut r.timeline);
        timeline::finalize_timeline(&mut prev_tl, false);
        let mut prev_content = std::mem::take(&mut r.content);
        if prev_content.trim().is_empty() {
            prev_content = "（已在处理中途接收实时插话）".into();
        }
        let prev_tools = std::mem::take(&mut r.tool_events);
        let prev_meta = if !meta.is_empty() {
            meta.to_owned()
        } else {
            std::mem::take(&mut r.meta)
        };
        db.conn.execute(
            "UPDATE messages SET content=?,status='done',timeline=?,tool_events=?,meta=? WHERE id=?",
            params![
                prev_content,
                json!(prev_tl).to_string(),
                json!(prev_tools).to_string(),
                prev_meta,
                actual_old
            ],
        )?;
        if !session.is_empty() {
            r.session = session.to_owned();
        }
        if !r.session.is_empty() && !r.latest_steer_msg_id.is_empty() {
            let _ = db.set_session(&cid, st(&r.emp, "id"), &r.session, &r.latest_steer_msg_id);
        }
        db.add_with_id(new_mid, &cid, "agent", &r.emp, "", &json!([]), "streaming", "", "")?;
        let old_msg = db.one("SELECT * FROM messages WHERE id=?", [&actual_old])?;
        let new_msg = db.one("SELECT * FROM messages WHERE id=?", [new_mid])?;
        r.meta.clear();
        r.started_at = Instant::now();
        self.rebound.insert(actual_old, new_mid.to_owned());
        self.active.insert(new_mid.to_owned(), r);
        Ok(Some((cid, old_msg, new_msg)))
    }

    fn resolve_mid<'a>(&'a self, mut mid: &'a str) -> &'a str {
        for _ in 0..16 {
            if let Some(next) = self.rebound.get(mid) {
                mid = next.as_str();
            } else {
                break;
            }
        }
        mid
    }

    pub fn update(&mut self, db: &Db, mid: &str, kind: &str, v: V) -> Option<V> {
        let actual_mid = self.resolve_mid(mid).to_owned();
        let r = self.active.get_mut(&actual_mid)?;
        match kind {
            "delta" => {
                r.content.push_str(v.as_str().unwrap_or(""));
                None
            }
            "replace" => {
                r.content = v.as_str().unwrap_or("").to_owned();
                None
            }
            "meta" => {
                r.meta = v.as_str().unwrap_or("").to_owned();
                None
            }
            "step" => {
                timeline::apply_timeline_event(&mut r.timeline, &v);
                let lbl = if !st(&v, "title").is_empty() {
                    st(&v, "title")
                } else {
                    st(&v, "name")
                };
                if !lbl.is_empty() && r.tool_events.last().map(String::as_str) != Some(lbl) {
                    r.tool_events.push(lbl.to_owned());
                }
                None
            }
            "session" => {
                let s = v.as_str().unwrap_or("");
                if !s.is_empty() {
                    r.session = s.into();
                }
                None
            }
            "ready" => {
                r.ready = v == true;
                None
            }
            "request" if !r.stopped => {
                let conv_title = db
                    .context(&r.work.cid)
                    .map(|p| st(&p, "title").to_owned())
                    .unwrap_or_default();
                let rid = if !st(&v, "id").is_empty() {
                    st(&v, "id").to_owned()
                } else {
                    id()
                };
                let kind_s = if !st(&v, "kind").is_empty() {
                    st(&v, "kind")
                } else {
                    "approval"
                };
                let title = if !st(&v, "title").is_empty() {
                    st(&v, "title")
                } else if kind_s == "question" {
                    "需要你的回答"
                } else {
                    "请求执行权限"
                };
                let options = if v["options"].as_array().is_some_and(|a| !a.is_empty()) {
                    v["options"].clone()
                } else {
                    json!([
                        {"id":"allow","kind":"allow","label":"允许本次","description":""},
                        {"id":"deny","kind":"deny","label":"拒绝","description":""}
                    ])
                };
                let questions = if v["questions"].is_array() {
                    json!(timeline::normalize_questions(&v["questions"]))
                } else {
                    json!([])
                };
                let req = json!({
                    "id": rid,
                    "conversation_id": r.work.cid,
                    "conversation_title": conv_title,
                    "employee_id": r.emp["id"],
                    "employee_name": r.emp["name"],
                    "engine": r.emp["engine"],
                    "kind": kind_s,
                    "title": title,
                    "tool_name": st(&v, "tool_name"),
                    "summary": st(&v, "summary"),
                    "detail": st(&v, "detail"),
                    "questions": questions,
                    "options": options,
                });
                r.requests.push(req.clone());
                Some(req)
            }
            _ => None,
        }
    }

    pub fn overlay(&self, msg: &mut V) {
        if let Some(r) = self.active.get(st(msg, "id")) {
            msg["content"] = json!(r.content);
            msg["timeline"] = json!(r.timeline);
            msg["tool_events"] = json!(r.tool_events);
            msg["elapsed_secs"] = json!(r.started_at.elapsed().as_secs_f32());
            if !r.meta.is_empty() {
                msg["meta"] = json!(r.meta);
            }
        }
    }

    pub fn resolve_active_mid<'a>(&'a self, mid: &'a str) -> &'a str {
        self.resolve_mid(mid)
    }

    pub fn finish_info(&self, mid: &str) -> Option<(String, String)> {
        let actual = self.resolve_mid(mid);
        self.active
            .get(actual)
            .map(|r| (st(&r.emp, "engine").to_owned(), r.session.clone()))
    }

    pub fn finish(
        &mut self,
        db: &Db,
        mid: &str,
        error: Option<String>,
        viewing: &str,
        tx: &Sender<Event>,
    ) -> Result<String> {
        let actual_mid = self.resolve_mid(mid).to_owned();
        self.rebound.retain(|k, v| k != mid && v != &actual_mid);
        let Some(mut r) = self.active.remove(&actual_mid) else {
            return Ok(String::new());
        };
        let mid = actual_mid.as_str();
        let cid = r.work.cid;
        let status = if r.stopped {
            "stopped"
        } else if error.is_some() {
            "error"
        } else {
            "done"
        };
        timeline::finalize_timeline(&mut r.timeline, status == "error");
        if status == "stopped" {
            if r.content.trim().is_empty() {
                r.content = "（已停止生成）".into();
            }
        } else if let Some(e) = error {
            if !r.content.is_empty() {
                r.content.push('\n');
            }
            r.content.push_str(&e);
        }
        db.conn.execute(
            "UPDATE messages SET content=?,status=?,timeline=?,tool_events=?,meta=? WHERE id=?",
            params![
                r.content,
                status,
                json!(r.timeline).to_string(),
                json!(r.tool_events).to_string(),
                r.meta,
                mid
            ],
        )?;
        let stale_epoch = self.epoch(&cid) != r.epoch;
        if !flag(&db.cfg, "simulation_mode") && !stale_epoch && !r.session.is_empty() {
            let cursor = if status == "done" && !r.content.trim().is_empty() {
                mid
            } else {
                ""
            };
            db.set_session(&cid, st(&r.emp, "id"), &r.session, cursor)?;
        }
        db.conn.execute(
            "UPDATE conversations SET updated_at=?,unread=unread+? WHERE id=?",
            params![now(), i32::from(viewing != cid && !r.stopped), cid],
        )?;
        let _ = db.conn.execute(
            "UPDATE projects SET updated_at=? WHERE id=(SELECT project_id FROM conversations WHERE id=?)",
            params![now(), cid],
        );

        // Immediately launch per-employee pending restart (fixes multi-agent restart-steer deadlock!)
        if let Some(restart_work) = r.pending_restart.take() {
            let _ = self.start(db, restart_work, tx);
            return Ok(cid);
        }

        if let Ok(p) = db.context(&cid) {
            let max_rounds = p["max_relay_rounds"].as_u64().unwrap_or(2).min(5);
            if status == "done" && r.work.depth < max_rounds {
                let active_emps: Vec<V> = db
                    .employees()?
                    .into_iter()
                    .filter(|e| flag(e, "enabled"))
                    .collect();
                let relays = parse_relay_requests(
                    &r.content,
                    st(&r.emp, "id"),
                    st(&r.emp, "name"),
                    &active_emps,
                );
                for (target_id, task_text) in relays {
                    let tname = active_emps
                        .iter()
                        .find(|e| st(e, "id") == target_id)
                        .map(|e| st(e, "name").to_owned())
                        .unwrap_or_default();
                    self.queue.push_back(Work {
                        id: id(),
                        cid: cid.clone(),
                        text: task_text,
                        files: vec![],
                        targets: vec![target_id],
                        target_names: vec![tname],
                        voice_mode: r.work.voice_mode,
                        user_meta: String::new(),
                        created_at: now(),
                        depth: r.work.depth + 1,
                        record: false,
                    });
                }
            }
        }
        while !self.busy(&cid) {
            let Some(i) = self.queue.iter().position(|w| w.cid == cid) else {
                break;
            };
            let w = self.queue.remove(i).unwrap();
            self.start(db, w, tx)?;
        }
        Ok(cid)
    }
}

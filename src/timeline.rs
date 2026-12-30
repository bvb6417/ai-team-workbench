//! Unified process timeline model (thinking + tool cards + interleaved text)
//! and interactive question normalization, matching legacy Python & Android UI schema.
use crate::storage::*;
use serde_json::{Value as V, json};

pub fn is_image_file(raw: &str) -> bool {
    let p = crate::tools::clean_link_path(raw);
    Path::new(&p)
        .extension()
        .and_then(|e| e.to_str())
        .is_some_and(|e| {
            matches!(
                e.to_ascii_lowercase().as_str(),
                "png" | "jpg" | "jpeg" | "webp" | "gif" | "bmp"
            )
        })
}

pub fn detect_step_image(tool_name: &str, tool_input: &V, detail: &str) -> Option<String> {
    let low = tool_name.trim().to_ascii_lowercase();
    let is_read_or_img = matches!(
        low.as_str(),
        "read"
            | "read_file"
            | "view_file"
            | "cat"
            | "imageview"
            | "image_view"
            | "imagegeneration"
            | "image_generation"
            | "generate_image"
            | "view_image"
    ) || low.contains("image");
    for k in ["image_path", "file_path", "path", "Path", "AbsolutePath", "output_path", "dest"] {
        if let Some(s) = tool_input[k].as_str() {
            let cleaned = crate::tools::clean_link_path(s);
            if !cleaned.is_empty() && is_image_file(&cleaned) {
                return Some(cleaned);
            }
        }
    }
    if is_read_or_img {
        let cleaned = crate::tools::clean_link_path(detail);
        if !cleaned.is_empty() && is_image_file(&cleaned) {
            return Some(cleaned);
        }
    }
    None
}

pub fn extract_timeline_images(timeline: &[V]) -> Vec<String> {
    let mut out = Vec::new();
    for seg in timeline {
        if seg["kind"] != "tool" {
            continue;
        }
        let img = st(seg, "image_path");
        let cand = if !img.is_empty() {
            Some(img.to_owned())
        } else {
            detect_step_image(st(seg, "name"), &json!({}), st(seg, "detail"))
        };
        if let Some(p) = cand
            && !out.iter().any(|x: &String| norm_path_key(x) == norm_path_key(&p))
        {
            out.push(p);
        }
    }
    out
}

fn classify_tool_category(title: &str, name: &str) -> &'static str {
    let low = name.trim().to_ascii_lowercase();
    if title.starts_with("查阅")
        || title.starts_with("读取")
        || title.starts_with("检索代码")
        || matches!(
            low.as_str(),
            "read" | "read_file" | "view_file" | "grep" | "grep_search" | "glob" | "list_dir" | "find_by_name" | "cat"
        )
    {
        return "查阅文件";
    }
    if title.starts_with("运行命令")
        || matches!(
            low.as_str(),
            "bash" | "shell" | "run_command" | "commandexecution" | "command_execution" | "exec_command" | "terminal"
        )
    {
        return "运行命令";
    }
    if title.starts_with("修改")
        || title.starts_with("编辑")
        || matches!(
            low.as_str(),
            "edit" | "write" | "write_file" | "edit_file" | "filechange" | "file_change" | "apply_patch" | "replace_file_content" | "multi_replace_file_content"
        )
    {
        return "编辑文件";
    }
    if title.starts_with("检索网络")
        || matches!(low.as_str(), "websearch" | "search_web" | "web_search" | "read_url_content" | "webfetch")
    {
        return "联网搜索";
    }
    if low.contains("image") || title.contains("生图") {
        return "处理图片";
    }
    if low.contains("ask") || low.contains("question") || low.contains("elicitation") {
        return "询问确认";
    }
    "调用工具"
}

pub fn format_duration(secs: f32) -> String {
    if secs < 1.0 {
        if secs >= 0.1 {
            format!("{secs:.1}s")
        } else {
            "<1s".into()
        }
    } else {
        let total = secs.round() as u64;
        if total < 60 {
            format!("{total}s")
        } else if total < 3600 {
            let m = total / 60;
            let s = total % 60;
            if s > 0 { format!("{m}m {s}s") } else { format!("{m}m") }
        } else {
            let h = total / 3600;
            let m = (total % 3600) / 60;
            if m > 0 { format!("{h}h {m}m") } else { format!("{h}h") }
        }
    }
}

pub fn parse_meta_seconds(meta: &str) -> Option<f32> {
    for tok in meta.split(|c: char| c.is_whitespace() || c == '·') {
        if let Some(num) = tok.strip_suffix('s')
            && let Ok(v) = num.parse::<f32>()
            && v.is_finite()
            && v >= 0.0
        {
            return Some(v);
        }
    }
    None
}

/// Build Codex/AGY-style process fold header summary and whether it is still in the live phase.
pub fn summarize_process(
    timeline: &[V],
    elapsed_secs: Option<f32>,
    streaming: bool,
    has_final_output: bool,
) -> (String, bool) {
    let mut n_tools = 0usize;
    let mut n_done = 0usize;
    let mut n_err = 0usize;
    let mut think_chars = 0usize;
    let mut has_live_think = false;
    let mut has_running_tool = false;
    let mut cats: Vec<&'static str> = Vec::new();
    for seg in timeline {
        if seg["kind"] == "thinking" {
            think_chars += st(seg, "text").trim().chars().count();
            if !flag(seg, "done") {
                has_live_think = true;
            }
        } else {
            n_tools += 1;
            let s = st(seg, "status");
            if s == "running" {
                has_running_tool = true;
            } else {
                n_done += 1;
            }
            if s == "error" {
                n_err += 1;
            }
            let cat = classify_tool_category(st(seg, "title"), st(seg, "name"));
            if !cats.contains(&cat) {
                cats.push(cat);
            }
        }
    }
    let dur = elapsed_secs.map(format_duration).unwrap_or_default();
    let is_live = streaming && !has_final_output;
    let mut parts = Vec::new();
    if is_live {
        if has_running_tool {
            parts.push(if n_tools > 1 {
                format!("正在执行（{n_done}/{n_tools} 步）")
            } else {
                "正在执行…".into()
            });
        } else if has_live_think {
            parts.push("思考中…".into());
            if n_tools > 0 {
                parts.push(format!("已完成 {n_tools} 步"));
            } else if think_chars > 0 {
                parts.push(format!("{think_chars} 字"));
            }
        } else {
            parts.push(if n_tools > 0 {
                format!("处理中 · {n_tools} 步")
            } else {
                "思考中…".into()
            });
        }
        if !dur.is_empty() {
            parts.push(format!("已进行 {dur}"));
        }
        if !cats.is_empty() {
            parts.push(cats.iter().take(3).copied().collect::<Vec<_>>().join("、"));
        }
        return (parts.join(" · "), true);
    }

    if n_tools > 0 {
        if !dur.is_empty() {
            parts.push(format!("已工作 {dur}"));
        }
        let step_lbl = if n_err > 0 {
            format!("{n_tools} 步（{n_err} 项异常）")
        } else {
            format!("{n_tools} 步")
        };
        parts.push(step_lbl);
        if !cats.is_empty() {
            parts.push(cats.iter().take(3).copied().collect::<Vec<_>>().join("、"));
        }
    } else {
        if !dur.is_empty() {
            parts.push(format!("已思考 {dur}"));
        } else {
            parts.push("思考过程".into());
        }
        if think_chars > 0 {
            parts.push(format!("{think_chars} 字"));
        }
    }
    (parts.join(" · "), false)
}

use std::path::Path;

pub fn format_tool_step(tool_name: &str, tool_input: &V, fallback_title: &str) -> (String, String) {
    let raw = tool_name.trim();
    let low = raw.to_lowercase();
    let get_s = |keys: &[&str]| -> String {
        for k in keys {
            if let Some(s) = tool_input[*k].as_str()
                && !s.trim().is_empty()
            {
                return s.trim().to_owned();
            }
        }
        String::new()
    };
    let short_path = |p: &str| -> String {
        std::path::Path::new(p)
            .file_name()
            .and_then(|s| s.to_str())
            .unwrap_or(p)
            .to_owned()
    };

    if matches!(
        low.as_str(),
        "bash" | "shell" | "run_command" | "commandexecution" | "exec_command" | "terminal"
    ) {
        let cmd = get_s(&["command", "cmd", "CommandLine", "script"]);
        let first = cmd.lines().next().unwrap_or("").trim();
        let title = if first.is_empty() {
            "运行命令".to_owned()
        } else {
            format!("运行命令：{}", first.chars().take(60).collect::<String>())
        };
        return (title, cmd);
    }
    if matches!(
        low.as_str(),
        "read" | "read_file" | "view_file" | "cat" | "imageview"
    ) {
        let p = get_s(&["file_path", "path", "Path", "AbsolutePath"]);
        let title = if p.is_empty() {
            "查阅文件".to_owned()
        } else {
            format!("查阅 {}", short_path(&p))
        };
        return (title, p);
    }
    if matches!(
        low.as_str(),
        "edit" | "write" | "write_file" | "edit_file" | "filechange" | "apply_patch" | "replace_file_content" | "multi_replace_file_content"
    ) {
        let p = get_s(&["file_path", "path", "Path", "TargetFile"]);
        let title = if p.is_empty() {
            "修改文件".to_owned()
        } else {
            format!("修改 {}", short_path(&p))
        };
        return (title, p);
    }
    if matches!(
        low.as_str(),
        "grep" | "grep_search" | "glob" | "find_by_name" | "list_dir" | "search"
    ) {
        let q = get_s(&["pattern", "query", "Query", "path", "SearchPath"]);
        let title = if q.is_empty() {
            "检索代码".to_owned()
        } else {
            format!("检索 {}", q.chars().take(48).collect::<String>())
        };
        return (title, q);
    }
    if matches!(low.as_str(), "websearch" | "search_web" | "web_search" | "read_url_content") {
        let q = get_s(&["query", "url", "Url"]);
        let title = if q.is_empty() {
            "检索网络".to_owned()
        } else {
            format!("检索 {}", q.chars().take(48).collect::<String>())
        };
        return (title, q);
    }
    if low.contains("ask") || low.contains("question") || low.contains("elicitation") {
        return ("等待用户回答".into(), fallback_title.to_owned());
    }
    let title = if !fallback_title.trim().is_empty() {
        fallback_title.trim().to_owned()
    } else if !raw.is_empty() {
        format!("调用 {raw}")
    } else {
        "执行工具".to_owned()
    };
    let detail = if tool_input.is_object() && !tool_input.as_object().unwrap().is_empty() {
        tool_input.to_string().chars().take(360).collect()
    } else {
        String::new()
    };
    (title, detail)
}

/// Apply one structured timeline event in-place (compatible with Android `applyTimelineEvent`!).
pub fn apply_timeline_event(timeline: &mut Vec<V>, ev: &V) -> bool {
    let op = st(ev, "op");
    let id = st(ev, "id");
    match op {
        "thinking_delta" => {
            let delta = st(ev, "delta");
            if delta.is_empty() {
                return false;
            }
            if let Some(last) = timeline.last_mut()
                && last["kind"] == "thinking"
                && (id.is_empty() || st(last, "id") == id)
                && !flag(last, "done")
            {
                let mut cur = st(last, "text").to_owned();
                cur.push_str(delta);
                last["text"] = json!(cur);
                return true;
            }
            timeline.push(json!({
                "kind": "thinking",
                "id": if id.is_empty() { crate::storage::id() } else { id.to_owned() },
                "text": delta,
                "done": false,
            }));
            true
        }
        "thinking_done" => {
            if let Some(item) = timeline
                .iter_mut()
                .rev()
                .find(|x| x["kind"] == "thinking" && (id.is_empty() || st(x, "id") == id))
            {
                item["done"] = json!(true);
                return true;
            }
            false
        }
        "tool_start" => {
            let name = st(ev, "name");
            let title = if !st(ev, "title").is_empty() {
                st(ev, "title")
            } else {
                name
            };
            let detail = st(ev, "detail");
            let img_path = if !st(ev, "image_path").is_empty() {
                st(ev, "image_path").to_owned()
            } else {
                detect_step_image(name, &json!({}), detail).unwrap_or_default()
            };
            if !id.is_empty()
                && let Some(item) = timeline
                    .iter_mut()
                    .rev()
                    .find(|x| x["kind"] == "tool" && st(x, "id") == id)
            {
                if !title.is_empty() {
                    item["title"] = json!(title);
                }
                if !detail.is_empty() {
                    item["detail"] = json!(detail);
                }
                if !img_path.is_empty() {
                    item["image_path"] = json!(img_path);
                }
                return true;
            }
            let mut obj = json!({
                "kind": "tool",
                "id": if id.is_empty() { crate::storage::id() } else { id.to_owned() },
                "name": name,
                "title": title,
                "detail": detail,
                "status": "running",
                "output": "",
            });
            if !img_path.is_empty() {
                obj["image_path"] = json!(img_path);
            }
            timeline.push(obj);
            true
        }
        "tool_update" => {
            let status = st(ev, "status");
            let title = st(ev, "title");
            let detail = st(ev, "detail");
            let output = st(ev, "output");
            let img_path = if !st(ev, "image_path").is_empty() {
                st(ev, "image_path").to_owned()
            } else {
                detect_step_image(st(ev, "name"), &json!({}), detail).unwrap_or_default()
            };
            if let Some(item) = timeline
                .iter_mut()
                .rev()
                .find(|x| x["kind"] == "tool" && (id.is_empty() || st(x, "id") == id))
            {
                if !status.is_empty() {
                    item["status"] = json!(status);
                }
                if !title.is_empty() {
                    item["title"] = json!(title);
                }
                if !detail.is_empty() {
                    item["detail"] = json!(detail);
                }
                if !output.is_empty() {
                    item["output"] = json!(output);
                }
                if !img_path.is_empty() {
                    item["image_path"] = json!(img_path);
                } else if st(item, "image_path").is_empty()
                    && let Some(det_img) = detect_step_image(st(item, "name"), &json!({}), st(item, "detail"))
                {
                    item["image_path"] = json!(det_img);
                }
                return true;
            }
            if !title.is_empty() || !st(ev, "name").is_empty() {
                let mut obj = json!({
                    "kind": "tool",
                    "id": if id.is_empty() { crate::storage::id() } else { id.to_owned() },
                    "name": st(ev, "name"),
                    "title": if !title.is_empty() { title } else { st(ev, "name") },
                    "detail": detail,
                    "status": if status.is_empty() { "done" } else { status },
                    "output": output,
                });
                if !img_path.is_empty() {
                    obj["image_path"] = json!(img_path);
                }
                timeline.push(obj);
                return true;
            }
            false
        }
        "text_delta" => {
            // Keep timeline lightweight; main content carries text.
            false
        }
        _ => {
            // Legacy flat step {"name", "detail", "status"}
            if !st(ev, "name").is_empty() || !st(ev, "title").is_empty() {
                timeline.push(json!({
                    "kind": "tool",
                    "id": crate::storage::id(),
                    "name": st(ev, "name"),
                    "title": if !st(ev, "title").is_empty() { st(ev, "title") } else { st(ev, "name") },
                    "detail": st(ev, "detail"),
                    "status": if !st(ev, "status").is_empty() { st(ev, "status") } else { "done" },
                    "output": st(ev, "output"),
                }));
                return true;
            }
            false
        }
    }
}

pub fn finalize_timeline(timeline: &mut [V], failed: bool) {
    for item in timeline.iter_mut() {
        if item["kind"] == "thinking" {
            item["done"] = json!(true);
        } else if item["kind"] == "tool" && item["status"] == "running" {
            item["status"] = json!(if failed { "error" } else { "done" });
        }
    }
}

/// Normalize interactive questions from Codex (`requestUserInput`), Claude (`AskUserQuestion`),
/// Antigravity (`ask_question` / `elicitation/create`), and DeepSeek (`dsh_bridge`).
pub fn normalize_questions(raw: &V) -> Vec<V> {
    let mut out = Vec::new();
    for (idx, q) in raw.as_array().into_iter().flatten().enumerate() {
        let qid = {
            let s = st(q, "id");
            if s.is_empty() {
                format!("q_{idx}")
            } else {
                s.to_owned()
            }
        };
        let question = {
            let s = st(q, "question");
            if !s.is_empty() {
                s.to_owned()
            } else {
                let h = st(q, "header");
                if !h.is_empty() {
                    h.to_owned()
                } else {
                    st(q, "prompt").to_owned()
                }
            }
        };
        let header = {
            let h = st(q, "header");
            if h.is_empty() {
                format!("问题 {}", idx + 1)
            } else {
                h.to_owned()
            }
        };
        let mut opts = Vec::new();
        for o in q["options"].as_array().into_iter().flatten() {
            if let Some(s) = o.as_str() {
                opts.push(json!({"label": s, "description": ""}));
            } else if o.is_object() {
                let lbl = if !st(o, "label").is_empty() {
                    st(o, "label")
                } else {
                    st(o, "title")
                };
                if !lbl.is_empty() {
                    opts.push(json!({"label": lbl, "description": st(o, "description")}));
                }
            }
        }
        let multi = flag(q, "multi_select") || flag(q, "multiSelect");
        let is_secret = flag(q, "is_secret") || flag(q, "isSecret");
        let allow_other = flag(q, "allow_other")
            || flag(q, "isOther")
            || flag(q, "allowOther")
            || opts.is_empty()
            || !q.get("allow_other").is_some_and(|v| v == &V::Bool(false));
        out.push(json!({
            "id": qid,
            "header": header,
            "question": question,
            "detail": st(q, "detail"),
            "options": opts,
            "multi_select": multi,
            "is_secret": is_secret,
            "allow_other": allow_other,
        }));
    }
    out
}

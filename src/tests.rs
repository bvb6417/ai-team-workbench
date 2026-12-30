use crate::{desktop::WindowHost, host::*, math, mobile, scheduler, storage::*};
use base64::{Engine as _, engine::general_purpose::STANDARD};
use crossbeam_channel::Receiver;
use p256::{
    ecdsa::{Signature, SigningKey, signature::Signer},
    pkcs8::{EncodePublicKey, LineEnding},
};
use serde_json::json;
use sha2::{Digest, Sha256};
use std::{
    io::{BufRead, BufReader, Write},
    net::TcpStream,
    path::Path,
    time::Duration,
};

fn fixture(root: &Path) -> (App, Receiver<Event>) {
    let mut db = Db::open(root.to_owned(), None, root.to_owned()).unwrap();
    db.cfg["simulation_mode"] = json!(true);
    db.cfg["remote_port"] = json!(0);
    let current = st(
        &db.one("SELECT id FROM conversations LIMIT 1", []).unwrap(),
        "id",
    )
    .into();
    let (tx, rx) = crossbeam_channel::unbounded();
    (
        App {
            db,
            jobs: Default::default(),
            current,
            tx: tx.clone(),
            window: WindowHost::new(tx, false),
            focused: true,
            tray: false,
            quit: false,
            limit: 80,
            drafts: json!({}),
            sent: Default::default(),
            draft_init: true,
            mobile: Default::default(),
            detection: json!({"ready": 0, "total": 4, "engines": {}}),
            quota_cache: json!({}),
            quota_busy: Default::default(),
            last_quota_attempt: Default::default(),
        },
        rx,
    )
}

fn finish(a: &mut App, rx: &Receiver<Event>) {
    while a.jobs.any() {
        let e = rx.recv_timeout(Duration::from_secs(5)).unwrap();
        a.process(e).unwrap();
    }
}

#[test]
fn routing_queue_cancel_retry() {
    let root = tempfile::tempdir().unwrap();
    let (mut a, rx) = fixture(root.path());
    a.command(json!({"op": "dispatch"})).unwrap();
    a.command(json!({"op": "send", "arg": "@Claude @Codex 第一轮"}))
        .unwrap();
    assert_eq!(a.jobs.running(&a.current).len(), 2);
    a.command(json!({"op": "send", "arg": "@DeepSeek 第二轮", "mode": "queue"}))
        .unwrap();
    assert_eq!(a.jobs.queued(&a.current).len(), 1);
    finish(&mut a, &rx);
    let messages = a.db.messages(&a.current, 100).unwrap();
    // 1 welcome system + 1 user + 2 agent + 1 user + 1 agent = 6
    assert_eq!(messages.len(), 6);
    assert!(messages.iter().all(|m| m["status"] == "done"));
    a.command(json!({"op": "retry", "arg": messages.last().unwrap()["id"]}))
        .unwrap();
    a.command(json!({"op": "stop"})).unwrap();
    finish(&mut a, &rx);
    assert_eq!(
        a.db.messages(&a.current, 1).unwrap()[0]["status"],
        "stopped"
    );
}

#[test]
fn mentions_and_relay_parsing() {
    let emps = vec![
        json!({"id": "emp_agy", "name": "Antigravity", "engine": "antigravity"}),
        json!({"id": "emp_codex", "name": "Codex", "engine": "codex"}),
        json!({"id": "emp_claude", "name": "Claude", "engine": "claude"}),
        json!({"id": "emp_deepseek", "name": "DeepSeek", "engine": "deepseek"}),
    ];
    assert_eq!(
        scheduler::parse_mentions("@cdx 核查一下，再让＠小助手算一下", &emps),
        vec!["emp_codex", "emp_deepseek"]
    );
    assert_eq!(scheduler::parse_mentions("@ALL 汇报进度", &emps).len(), 4);
    // Code fence should NOT trigger auto-relay, and multi-line relay order must be preserved
    let reply = "结论如下：\n```txt\n@Codex 代码块里的不算\n```\n已完成。\n@Codex 先跑测试\n@Claude 再审稿\n";
    let relays = scheduler::parse_relay_requests(reply, "emp_agy", "Antigravity", &emps);
    assert_eq!(relays.len(), 2);
    assert_eq!(relays[0].0, "emp_codex");
    assert_eq!(relays[1].0, "emp_claude");
    let code_only = "说明：\n```\n@Codex inside fence\n```";
    assert!(scheduler::parse_relay_requests(code_only, "emp_agy", "Antigravity", &emps).is_empty());
}

#[test]
fn database_import_migration_and_paging() {
    let root = tempfile::tempdir().unwrap();
    let (mut a, _) = fixture(root.path());
    for i in 0..150 {
        a.command(json!({"op": "send", "arg": format!("消息 {i}")}))
            .unwrap();
    }
    let v = a.snapshot().unwrap();
    assert_eq!(v["older"], 71);
    assert_eq!(v["patch"].as_array().unwrap().len(), 80);
    assert_eq!(a.snapshot().unwrap()["patch"], json!([]));
    a.command(json!({"op": "older"})).unwrap();
    assert_eq!(a.snapshot().unwrap()["patch"].as_array().unwrap().len(), 71);

    let source = root.path().join("app.db");
    let copy = Db::open(root.path().join("copy"), Some(&source), root.path().to_owned()).unwrap();
    assert_eq!(copy.messages(&a.current, 200).unwrap().len(), 151);
    assert!(!flag(&copy.cfg, "remote_enabled"));
    a.command(json!({"op": "send", "arg": "独立新消息"})).unwrap();
    assert_eq!(copy.messages(&a.current, 200).unwrap().len(), 151);

    // Verify legacy schema migration adds missing columns cleanly
    let legacy_dir = root.path().join("legacy");
    std::fs::create_dir_all(&legacy_dir).unwrap();
    {
        let conn = rusqlite::Connection::open(legacy_dir.join("app.db")).unwrap();
        conn.execute_batch(
            "CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
             CREATE TABLE employees(id TEXT PRIMARY KEY, sort_order INTEGER DEFAULT 0, name TEXT NOT NULL, role TEXT DEFAULT '', engine TEXT NOT NULL, color TEXT DEFAULT '#000', initials TEXT DEFAULT 'AI', system_prompt TEXT DEFAULT '', model TEXT DEFAULT '', enabled INTEGER DEFAULT 1);
             CREATE TABLE projects(id TEXT PRIMARY KEY, name TEXT NOT NULL, workdir TEXT NOT NULL, description TEXT DEFAULT '', dispatch_mode TEXT DEFAULT 'sequential', default_target TEXT DEFAULT 'sticky_last', auto_relay INTEGER DEFAULT 1, max_relay_rounds INTEGER DEFAULT 2, pinned INTEGER DEFAULT 0, collapsed INTEGER DEFAULT 0, muted_members TEXT DEFAULT '[]', created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
             CREATE TABLE conversations(id TEXT PRIMARY KEY, project_id TEXT NOT NULL, title TEXT NOT NULL, pinned INTEGER DEFAULT 0, unread INTEGER DEFAULT 0, last_employee_id TEXT DEFAULT '', created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
             CREATE TABLE conversation_sessions(conversation_id TEXT NOT NULL, employee_id TEXT NOT NULL, session_id TEXT NOT NULL, updated_at TEXT NOT NULL, PRIMARY KEY(conversation_id, employee_id));
             CREATE TABLE messages(seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE NOT NULL, conversation_id TEXT NOT NULL, sender_type TEXT NOT NULL, sender_id TEXT NOT NULL, sender_name TEXT NOT NULL, engine TEXT DEFAULT '', content TEXT DEFAULT '', timestamp TEXT NOT NULL, status TEXT DEFAULT 'done', tool_events TEXT DEFAULT '[]', meta TEXT DEFAULT '', simulated INTEGER DEFAULT 0, attachments TEXT DEFAULT '[]');",
        )
        .unwrap();
    }
    let migrated = Db::open(legacy_dir, None, root.path().to_owned()).unwrap();
    assert!(migrated.employees().unwrap().len() >= 4);
}

#[test]
fn phone_pair_signature_replay_revocation_and_flushed_sse() {
    let root = tempfile::tempdir().unwrap();
    let (mut a, rx) = fixture(root.path());
    a.command(json!({"op": "mobile"})).unwrap();
    let key = SigningKey::random(&mut p256::elliptic_curve::rand_core::OsRng);
    let pubkey = key
        .verifying_key()
        .to_public_key_pem(LineEnding::LF)
        .unwrap();
    let sign = |s: &str| {
        let sig: Signature = key.sign(s.as_bytes());
        STANDARD.encode(sig.to_der().as_bytes())
    };
    let code = a.mobile.code.clone();
    let req = json!({
        "method": "POST",
        "prefix": a.mobile.prefix,
        "route": "api/pair/request",
        "ip": "127.0.0.1",
        "body": {
            "pair_code": code,
            "signature": sign(&format!("PAIR\n{code}\nandroid")),
            "device": {"android_id": "android", "device_name": "模拟设备", "brand": "Pixel", "model": "9", "os_version": "15"},
            "public_key_pem": pubkey
        }
    });
    let pair = mobile::handle(&mut a, req).unwrap();
    assert_eq!(pair["status"], "pending");

    let ts = chrono::Utc::now().timestamp();
    let hash = format!("{:x}", Sha256::digest([]));
    let make = |method: &str, route: &str, nonce: &str| {
        json!({
            "device": pair["device_id"],
            "ts": ts.to_string(),
            "method": method,
            "nonce": nonce,
            "route": route,
            "hash": hash,
            "sig": sign(&format!("{method}\n{route}\n{ts}\n{nonce}\n{hash}"))
        })
    };
    // Unapproved device returns DEVICE_UNKNOWN
    assert_eq!(
        a.mobile.auth(&make("GET", "api/bootstrap", "n0"), &a.db).err().unwrap().code,
        "DEVICE_UNKNOWN"
    );
    a.command(json!({"op": "pair", "arg": pair["req_id"], "approve": true}))
        .unwrap();
    // GET tolerates identical retry within 20s (matching OkHttp/Cloudflare retry behavior!)
    let g1 = make("GET", "api/bootstrap", "get1");
    assert!(a.mobile.auth(&g1, &a.db).is_ok());
    assert!(a.mobile.auth(&g1, &a.db).is_ok());
    // POST strictly rejects nonce replay!
    let p1 = make("POST", "api/conversations/x/stop", "post1");
    assert!(a.mobile.auth(&p1, &a.db).is_ok());
    assert_eq!(
        a.mobile.auth(&p1, &a.db).err().unwrap().code,
        "NONCE_REPLAY"
    );

    // Live TCP test of zero-buffering flushed chunked SSE on our custom http_srv!
    let port = a.mobile.port;
    let prefix = a.mobile.prefix.clone();
    let dev_id = pair["device_id"].as_str().unwrap().to_owned();
    let sse_nonce = "sse_live_1";
    let sse_sig = sign(&format!("GET\napi/stream\n{ts}\n{sse_nonce}\n{hash}"));
    let client_handle = std::thread::spawn(move || {
        let mut s = TcpStream::connect(("127.0.0.1", port)).unwrap();
        s.set_read_timeout(Some(Duration::from_secs(3))).unwrap();
        let req_str = format!(
            "GET {prefix}/api/stream HTTP/1.1\r\nHost: 127.0.0.1\r\nX-Device-Id: {dev_id}\r\nX-Timestamp: {ts}\r\nX-Nonce: {sse_nonce}\r\nX-Signature: {sse_sig}\r\n\r\n"
        );
        s.write_all(req_str.as_bytes()).unwrap();
        s.flush().unwrap();
        let mut reader = BufReader::new(s);
        let mut seen_pad = false;
        let mut seen_sync = false;
        let mut seen_delta = false;
        for _ in 0..40 {
            let mut line = String::new();
            if reader.read_line(&mut line).unwrap_or(0) == 0 {
                break;
            }
            if line.starts_with(": connected ") && line.len() > 2000 {
                seen_pad = true;
            }
            if line.contains("interaction_sync") {
                seen_sync = true;
            }
            if line.contains("hello-sse-flush") {
                seen_delta = true;
                break;
            }
        }
        (seen_pad, seen_sync, seen_delta)
    });

    // Pump the Event::Mobile from TCP server into App, then broadcast a live delta
    let ev = rx.recv_timeout(Duration::from_secs(3)).unwrap();
    a.process(ev).unwrap();
    std::thread::sleep(Duration::from_millis(80));
    a.mobile
        .broadcast(json!({"type": "message_delta", "delta": "hello-sse-flush"}));
    let (seen_pad, seen_sync, seen_delta) = client_handle.join().unwrap();
    assert!(seen_pad, "2KB proxy anti-buffering pad must arrive immediately");
    assert!(seen_sync, "interaction_sync must flush immediately");
    assert!(seen_delta, "live message_delta must flush immediately without 8KB stall");

    // Revocation returns exact string code DEVICE_REVOKED
    a.command(json!({"op": "revoke", "arg": pair["device_id"]}))
        .unwrap();
    assert_eq!(
        a.mobile.auth(&make("GET", "api/bootstrap", "n2"), &a.db).err().unwrap().code,
        "DEVICE_REVOKED"
    );
    a.command(json!({"op": "mobile"})).unwrap();
}

#[test]
fn transfer_isolation() {
    let root = tempfile::tempdir().unwrap();
    let (a, _) = fixture(root.path());
    let mut transfer = crate::transfer::Transfers::default();
    let init = transfer
        .update(
            &a.db,
            &a.current,
            "init",
            &json!({"device": "d", "body": {"name": "../../report.txt", "size": 4}}),
        )
        .unwrap();
    let chunk = json!({"device": "d", "body": {"upload_id": init["upload_id"], "offset": 0, "data": STANDARD.encode("text")}});
    assert!(transfer.update(&a.db, "other", "chunk", &chunk).is_err());
    transfer.update(&a.db, &a.current, "chunk", &chunk).unwrap();
    let done = transfer
        .update(
            &a.db,
            &a.current,
            "finish",
            &json!({"device": "d", "body": {"upload_id": init["upload_id"], "sha256": format!("{:x}", Sha256::digest(b"text"))}}),
        )
        .unwrap();
    assert!(Path::new(st(&done, "path")).starts_with(a.db.home.join("attachments")));
    assert_eq!(std::fs::read(st(&done, "path")).unwrap(), b"text");
    assert!(crate::transfer::file(&a.db, &json!({"path": root.path().join("app.db")})).is_err());
}

#[test]
fn math_2d_inline_display_and_code_fences() {
    let root = tempfile::tempdir().unwrap();
    // Currency guard: $50 and $100 must NOT be parsed as math
    assert!(math::parts("价格约 $50 到 $100 之间").is_empty());
    assert!(math::parts("```python\nx = $a + b$\n```").is_empty());

    let text = "行内 $Q = \\frac{\\pi D^2}{4} v$，其中 $D = 1.2\\,\\text{m}$，多行：\n$$f(x) = \\begin{cases} \\sqrt{x^2 + 1}, & x \\ge 0 \\\\ \\text{流量 } 0, & x < 0 \\end{cases}$$\n结束";
    let parts = math::parts(text);
    assert!(parts.iter().any(|p| p["display"] == false && p["math"].is_string()));
    assert!(parts.iter().any(|p| p["display"] == true && p["math"].is_string()));
    assert!(
        parts.iter().any(|p| p["inline_unicode"] == true && p["text"].as_str().unwrap_or("").contains("D = 1.2 m")),
        "simple inline math should preserve Unicode text + raw LaTeX for Word MathML copy"
    );
    let data = math::render(text, root.path()).unwrap();
    let unified = math::build_unified_markdown(data.as_array().unwrap());
    assert!(unified.contains("](ai-math-inline:"));
    if cfg!(windows) {
        assert!(unified.contains("![ai-math-display:"));
        let rendered: Vec<&serde_json::Value> = data
            .as_array()
            .unwrap()
            .iter()
            .filter(|p| p["image"].is_string())
            .collect();
        assert_eq!(rendered.len(), 2, "both 2D inline frac and display cases+sqrt+CJK must render to PNG");
        for p in &rendered {
            assert!(Path::new(p["image"].as_str().unwrap()).is_file());
        }
        let cases_h = rendered[1]["height"].as_f64().unwrap_or(0.0);
        assert!(cases_h > 42.0, "2-row cases formula must stack vertically, got height {cases_h}");
    }
}

#[test]
fn native_cli_protocols() {
    let root = tempfile::tempdir().unwrap();
    let (mut a, rx) = fixture(root.path());
    let path = root.path().join(if cfg!(windows) {
        "fixture.exe"
    } else {
        "fixture"
    });
    let compiler = std::process::Command::new("rustc")
        .args(["--edition=2024", "fixtures/fake_cli.rs", "-o"])
        .arg(&path)
        .status()
        .unwrap();
    assert!(compiler.success());
    a.db.cfg["simulation_mode"] = json!(false);
    for k in ["codex", "claude", "deepseek", "antigravity"] {
        a.db.cfg["engines"][k]["executable"] = json!(path);
    }
    // Use `default` permission for Codex so approval prompt flow is exercised!
    a.command(json!({"op": "employee", "arg": "emp_codex", "permission": "default"}))
        .unwrap();
    for _ in 0..2 {
        a.command(json!({"op": "send", "arg": "@Codex test"})).unwrap();
        while a.jobs.requests().is_empty() {
            let ev = rx.recv_timeout(Duration::from_secs(4)).unwrap();
            a.process(ev).unwrap();
        }
        let req = a.jobs.requests()[0].clone();
        a.command(json!({"op": "send", "arg": "@Codex add"})).unwrap();
        a.command(json!({"op": "answer", "arg": req["id"], "option_id": "decline"}))
            .unwrap();
        while a.jobs.requests().is_empty() {
            let ev = rx.recv_timeout(Duration::from_secs(4)).unwrap();
            a.process(ev).unwrap();
        }
        let req = a.jobs.requests()[0].clone();
        a.command(json!({"op": "answer", "arg": req["id"], "answers": {"q1": ["chosen"]}}))
            .unwrap();
        finish(&mut a, &rx);
        assert_eq!(
            a.db.session(&a.current, "emp_codex").unwrap(),
            "test-session"
        );
        let msgs = a.db.messages(&a.current, 6).unwrap();
        // Verify strict chronological bubble order after live steer:
        // [user: @Codex test] -> [agent: partial ] -> [user: @Codex add] -> [agent: steered finished]
        let tail: Vec<(&str, &str)> = msgs
            .iter()
            .rev()
            .take(4)
            .collect::<Vec<_>>()
            .into_iter()
            .rev()
            .map(|m| (st(m, "sender_type"), st(m, "content")))
            .collect();
        assert_eq!(tail[0], ("user", "@Codex test"));
        assert_eq!(tail[1].0, "agent");
        assert!(tail[1].1.contains("partial"));
        assert_eq!(tail[2], ("user", "@Codex add"));
        assert_eq!(tail[3].0, "agent");
        assert!(tail[3].1.contains("steered finished"));
    }
    for (engine, text) in [("Claude", "CL"), ("DeepSeek", "DS"), ("Antigravity", "AG")] {
        a.command(json!({"op": "send", "arg": format!("@{engine} test")}))
            .unwrap();
        finish(&mut a, &rx);
        let m = a.db.messages(&a.current, 1).unwrap();
        assert_eq!(m[0]["content"], text);
        if engine == "Antigravity" {
            let tl = m[0]["timeline"].as_array().unwrap();
            assert!(
                tl.iter().any(|s| st(s, "title").contains("阶段进展：Working on build")),
                "intermediate Antigravity output must be archived into timeline, got: {tl:?}"
            );
        }
    }
}
#[test]
fn selection_anchor_stays_on_its_line(){
 use gpui::{px,point};
 let at=|x:f32,y:f32|point(px(x),px(y));
 let from=at(60.,13.);
 for end_x in [98.,48.,27.,0.]{
     for end_y in [21.,33.,44.]{
         let to=at(end_x,end_y);
         let selected=|x:f32,y:f32,a,b|gpui_component::text::selected_glyph(at(x,y),px(10.),a,b,px(20.));
         for x in 0..12{
             let pos=x as f32*10.;
             assert_eq!(selected(pos,0.,from,to),pos>=60.);
             assert_eq!(selected(pos,0.,to,from),pos>=60.);
             if end_y<40.{assert_eq!(selected(pos,20.,from,to),pos+5.<end_x)}
             else{assert!(selected(pos,20.,from,to))}
         }
     }
 }
}
#[test]
fn claude_profile_selectable_and_dynamic_efforts() {
    let root = tempfile::tempdir().unwrap();
    let (mut a, _) = fixture(root.path());
    let info = a.snapshot().unwrap();
    let employee = info["members"]
        .as_array()
        .unwrap()
        .iter()
        .find(|v| v["engine"] == "claude")
        .unwrap();
    let eid = employee["id"].as_str().unwrap().to_owned();
    assert!(!employee["models"].as_array().unwrap().is_empty());
    // Selecting a model and effort succeeds cleanly (no longer locked out)
    a.command(json!({"op": "employee", "arg": eid, "effort": "high"}))
        .unwrap();
    let info2 = a.snapshot().unwrap();
    let emp2 = info2["members"]
        .as_array()
        .unwrap()
        .iter()
        .find(|v| v["engine"] == "claude")
        .unwrap();
    assert_eq!(emp2["configured_effort"], "high");
    // Clearing back to empty follows local CLI default
    a.command(json!({"op": "employee", "arg": eid, "model": "", "effort": ""}))
        .unwrap();
    let info3 = a.snapshot().unwrap();
    let emp3 = info3["members"]
        .as_array()
        .unwrap()
        .iter()
        .find(|v| v["engine"] == "claude")
        .unwrap();
    assert_eq!(emp3["configured_model"], "");
    assert_eq!(emp3["configured_effort"], "");
}

#[test]
fn native_title_sanitization_and_user_lock() {
    assert_eq!(
        crate::tools::sanitize_native_title("分析2027年水力计算"),
        Some("分析2027年水力计算".into())
    );
    assert_eq!(
        crate::tools::sanitize_native_title("【项目名称】AI员工群\n..."),
        None
    );
    assert_eq!(crate::tools::sanitize_native_title("日常协作对话"), None);
    let root = tempfile::tempdir().unwrap();
    let (mut a, _) = fixture(root.path());
    let cid = a.current.clone();
    a.command(json!({"op": "rename_conv", "target": cid, "arg": "手动命名会话"}))
        .unwrap();
    assert_eq!(a.db.get_title_source(&cid), "user");
    // CLI native title must NOT overwrite a manual user rename
    a.process(Event::NativeTitle(cid.clone(), "CLI自动标题".into()))
        .unwrap();
    let row = a.db.one("SELECT title FROM conversations WHERE id=?", [&cid]).unwrap();
    assert_eq!(st(&row, "title"), "手动命名会话");
}

#[test]
fn no_context_truncation_in_db_all() {
    let root = tempfile::tempdir().unwrap();
    let (mut a, _) = fixture(root.path());
    let long_body = "甲".repeat(3200);
    for i in 0..30 {
        a.command(json!({"op": "send", "arg": format!("{i}:{long_body}")}))
            .unwrap();
    }
    let all = a.db.messages_all(&a.current).unwrap();
    assert!(all.len() >= 31);
    assert!(st(all.last().unwrap(), "content").chars().count() > 3200);
}
#[test]
fn windows_markdown_file_links_preserve_dot_and_underscore_paths() {
    let md = r"见 [调度报告](C:\Work\demo\.local\test\调度报告.txt) 与 [附件](E:\a\_b\c d.png#L10)";
    let norm = crate::tools::normalize_md_links(md);
    assert!(norm.contains("file:///C:/Work/demo/.local/test/调度报告.txt"));
    let p1 = crate::tools::clean_link_path("file:///C:/Work/demo/.local/test/调度报告.txt");
    assert_eq!(p1, r"C:\Work\demo\.local\test\调度报告.txt");
    let p2 = crate::tools::clean_link_path("file:///E:/a/_b/c%20d.png#L10");
    assert_eq!(p2, r"E:\a\_b\c d.png");
    // Forward-slash Windows paths & percent-encoded paths (without file:///) emitted by CLIs
    let p3 = crate::tools::clean_link_path("D:/Workspace/orders/order-001-示例文件夹");
    assert_eq!(p3, r"D:\Workspace\orders\order-001-示例文件夹");
    let p4 = crate::tools::clean_link_path("D:/Cache/Video/2026-12/clip%285%29.mp4");
    assert_eq!(p4, r"D:\Cache\Video\2026-12\clip(5).mp4");
}

#[test]
fn quota_short_window_tags_and_store_step_folds() {
    assert_eq!(crate::tools::short_window_tag("5 小时"), "5h");
    assert_eq!(crate::tools::short_window_tag("每周"), "7d");
    assert_eq!(crate::tools::short_window_tag("120 分钟"), "2h");
    assert_eq!(crate::tools::short_window_tag("账户总余额"), "余");

    let mut st = crate::state::Store::default();
    st.expanded.insert("m1".into());
    st.expanded_steps.insert("m1:th:0".into());
    st.expanded_steps.insert("m2:tl:1".into());
    st.expanded_live_all.insert("m1".into());
    st.expanded_live_all.insert("m2".into());
    st.apply(json!({"ids": ["m1"], "patch": [{"id": "m1", "content": "hi"}]}));
    assert!(st.expanded.contains("m1"));
    assert!(st.expanded_steps.contains("m1:th:0"));
    assert!(!st.expanded_steps.contains("m2:tl:1"));
    assert!(st.expanded_live_all.contains("m1"));
    assert!(!st.expanded_live_all.contains("m2"));
}

#[test]
fn mathml_and_cf_html_offsets_for_word_and_excel() {
    let ml = crate::math::latex_to_mathml(r"\Delta H = \frac{a \cdot \Delta v}{g} + \sqrt{x^2 + y_1}", true);
    assert!(ml.starts_with(r#"<math xmlns="http://www.w3.org/1998/Math/MathML" display="block">"#));
    assert!(ml.contains("<mfrac>"));
    assert!(ml.contains("<msqrt>"));
    assert!(ml.contains("<msup>"));
    assert!(ml.contains("<msub>"));
    assert!(ml.contains("Δ"));
    assert!(ml.ends_with("</math>"));

    let frag = format!("<p>水锤压力公式：{ml}</p>");
    let bytes = crate::ui::native::build_cf_html(&frag);
    let s = String::from_utf8(bytes).unwrap();
    let parse_off = |key: &str| -> usize {
        let rest = s.split_once(key).unwrap().1;
        rest.lines().next().unwrap().trim().parse().unwrap()
    };
    let sh = parse_off("StartHTML:");
    let eh = parse_off("EndHTML:");
    let sf = parse_off("StartFragment:");
    let ef = parse_off("EndFragment:");
    assert_eq!(eh, s.len());
    assert!(s[sh..].starts_with("<!DOCTYPE html>"));
    assert_eq!(&s[sf..ef], frag);
}

#[test]
fn scratch_workspace_isolation_and_cleanup() {
    let root = tempfile::tempdir().unwrap();
    let (mut a, _) = fixture(root.path());
    a.command(json!({"op": "new_scratch"})).unwrap();
    let snap1 = a.snapshot().unwrap();
    assert_eq!(snap1["is_scratch"], true);
    let dir1 = st(&snap1, "directory").to_owned();
    let cid1 = st(&snap1, "id").to_owned();
    assert!(std::path::Path::new(&dir1).is_dir());
    assert!(a.db.is_scratch_workdir(&dir1));

    a.command(json!({"op": "new_scratch"})).unwrap();
    let snap2 = a.snapshot().unwrap();
    let dir2 = st(&snap2, "directory").to_owned();
    assert_ne!(dir1, dir2, "each scratch chat must have its own isolated folder");
    assert!(snap2["flat_chats"].as_array().unwrap().len() >= 3);

    // Deleting scratch conversation removes empty scratch folder & orphan project
    a.command(json!({"op": "delete_chat", "arg": cid1})).unwrap();
    assert!(!std::path::Path::new(&dir1).exists());
}

#[cfg(windows)]
#[test]
fn windows_shell_icons_extract_valid_bgra_for_extensions_and_dirs() {
    for key in [".rs", ".txt", ".png", "__dir__"] {
        let got = crate::ui::native::win::shell_icon_bgra(key);
        assert!(got.is_some(), "expected native Windows shell icon for {key}");
        let (w, h, bgra) = got.unwrap();
        assert!(w >= 16 && h >= 16);
        assert_eq!(bgra.len(), (w * h * 4) as usize);
        assert!(bgra.chunks_exact(4).any(|px| px[3] > 0), "icon {key} must have visible pixels");
    }
}

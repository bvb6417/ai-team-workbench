//! Protocol fixture only. Never contacts a model.
use std::io::{self, BufRead, Read, Write};
fn emit(line: &str) {
    println!("{line}");
}
fn extract_id(line: &str) -> Option<i64> {
    let pos = line.find("\"id\":")?;
    let rest = &line[pos + 5..];
    let digits: String = rest
        .chars()
        .skip_while(|c| c.is_whitespace())
        .take_while(|c| c.is_ascii_digit())
        .collect();
    digits.parse().ok()
}
fn post_hook(port: u16, path: &str, body: &str) {
    if let Ok(mut s) = std::net::TcpStream::connect(("127.0.0.1", port)) {
        let req = format!(
            "POST {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
            body.len()
        );
        let _ = s.write_all(req.as_bytes());
        let _ = s.flush();
        let mut resp = [0u8; 512];
        let _ = s.read(&mut resp);
    }
}
fn run_claude_conpty_fixture(args: &[String]) {
    let settings_path = args
        .windows(2)
        .find(|w| w[0] == "--settings")
        .map(|w| w[1].clone())
        .unwrap_or_default();
    let sid = args
        .windows(2)
        .find(|w| w[0] == "--session-id" || w[0] == "--resume")
        .map(|w| w[1].clone())
        .unwrap_or_else(|| "claude-session".into());
    let settings_raw = std::fs::read_to_string(&settings_path).unwrap_or_default();
    let after_host = settings_raw.split("127.0.0.1:").nth(1).unwrap_or("");
    let port: u16 = after_host
        .split('/')
        .next()
        .and_then(|s| s.parse().ok())
        .unwrap_or(0);
    let hook_path = after_host
        .find('/')
        .map(|i| {
            let tail = &after_host[i..];
            tail.split('"').next().unwrap_or("/hook").to_owned()
        })
        .unwrap_or_else(|| "/hook".into());
    // Signal prompt ready to ConPTY
    print!("Claude Code\r\n❯ \r\n");
    let _ = io::stdout().flush();
    // Wait for submitted prompt ending with CR
    let mut stdin = io::stdin();
    let mut buf = [0u8; 256];
    let mut got_cr = false;
    while !got_cr {
        match stdin.read(&mut buf) {
            Ok(0) | Err(_) => break,
            Ok(n) => {
                if buf[..n].contains(&b'\r') || buf[..n].contains(&b'\n') {
                    got_cr = true;
                }
            }
        }
    }
    let tp = std::env::temp_dir().join(format!("claude-fake-{sid}.jsonl"));
    let _ = std::fs::write(
        &tp,
        "{\"type\":\"assistant\",\"uuid\":\"u1\",\"message\":{\"content\":[{\"type\":\"text\",\"text\":\"CL\"}]}}\n",
    );
    let tp_esc = tp.to_string_lossy().replace('\\', "\\\\");
    if port > 0 {
        post_hook(
            port,
            &hook_path,
            &format!(r#"{{"hook_event_name":"UserPromptSubmit","session_id":"{sid}","transcript_path":"{tp_esc}"}}"#),
        );
        post_hook(
            port,
            &hook_path,
            &format!(r#"{{"hook_event_name":"Stop","session_id":"{sid}","transcript_path":"{tp_esc}","last_assistant_message":"CL"}}"#),
        );
    }
    // Brief settle so `/exit` write succeeds cleanly
    std::thread::sleep(std::time::Duration::from_millis(350));
}
fn main() {
    let args = std::env::args().skip(1).collect::<Vec<_>>();
    if args.first().map(String::as_str) == Some("app-server") {
        for l in io::stdin().lock().lines().map_while(Result::ok) {
            if l.contains("\"initialize\"") {
                emit(r#"{"id":1,"result":{}}"#)
            }
            if l.contains("thread/start") {
                emit(r#"{"id":2,"result":{"thread":{"id":"test-session"}}}"#)
            }
            if l.contains("thread/resume") && l.contains("test-session") {
                emit(r#"{"id":2,"result":{"thread":{"id":"test-session"}}}"#)
            }
            if l.contains("turn/start") {
                emit(r#"{"id":3,"result":{"turn":{"id":"t"}}}"#);
                emit(r#"{"method":"item/agentMessage/delta","params":{"itemId":"m1","delta":"partial "}}"#);
                emit(r#"{"method":"item/commandExecution/requestApproval","id":42,"params":{"command":"mock only"}}"#);
            }
            if l.contains("turn/steer") {
                let rid = extract_id(&l).unwrap_or(11);
                emit(&format!(r#"{{"id":{rid},"result":{{}}}}"#));
                emit(r#"{"method":"item/agentMessage/delta","params":{"itemId":"m2","delta":"steered "}}"#);
            }
            if l.contains("\"decision\":\"decline\"") {
                emit(r#"{"method":"item/tool/requestUserInput","id":44,"params":{"questions":[{"id":"q1","question":"choose"}]}}"#);
            }
            if l.contains("chosen") {
                emit(r#"{"method":"item/agentMessage/delta","params":{"itemId":"m2","delta":"finished"}}"#);
                emit(r#"{"method":"turn/completed","params":{"turn":{"status":"completed"}}}"#);
                break;
            }
        }
    } else if args.iter().any(|x| x == "headless") {
        emit(r#"{"type":"text","text":"DS","sessionId":"deep"}"#)
    } else if args.iter().any(|x| x == "--settings") {
        run_claude_conpty_fixture(&args);
    } else if args.iter().any(|x| x == "--verbose") {
        emit(r#"{"type":"system","session_id":"claude-session"}"#);
        emit(r#"{"type":"stream_event","event":{"type":"content_block_delta","delta":{"text":"CL"}}}"#);
        emit(r#"{"type":"assistant","message":{"content":[{"text":"CL"}]}}"#);
        emit(r#"{"type":"result","result":"CL"}"#);
    } else {
        // Simulate intermediate Antigravity status message before a tool step, followed by final answer "AG".
        // Verifies intermediate progress text is moved into the collapsible timeline and NOT kept in final content!
        emit(r#"{"event":"step_update","step_update":{"conversation_id":"ag-session","step_type":"agent_response","text_delta":"Working on build..."}}"#);
        emit(r#"{"event":"step_update","step_update":{"conversation_id":"ag-session","step_type":"run_command"}}"#);
        emit(r#"{"event":"step_update","step_update":{"conversation_id":"ag-session","step_type":"agent_response","text_delta":"AG"}}"#);
    }
}

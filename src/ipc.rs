use serde_json::Value;
use std::io::{self, BufRead, Write};
pub fn read() -> async_channel::Receiver<Value> {
    let (tx, rx) = async_channel::bounded(32);
    std::thread::spawn(move || {
        for line in io::stdin().lock().lines().map_while(Result::ok) {
            match serde_json::from_str(&line) {
                Ok(v) => {
                    if tx.send_blocking(v).is_err() {
                        return;
                    }
                }
                Err(e) => eprintln!("invalid event: {e}"),
            }
        }
    });
    rx
}
pub fn send(v: Value) {
    let mut out = io::stdout().lock();
    if writeln!(out, "{v}").and_then(|_| out.flush()).is_err() {
        eprintln!("desktop connection closed")
    }
}

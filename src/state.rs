use serde_json::Value;
use std::collections::{HashMap, HashSet};
pub fn s(v: &Value, k: &str) -> String {
    v[k].as_str().unwrap_or_default().to_owned()
}
pub fn yes(v: &Value, k: &str) -> bool {
    v[k].as_bool().unwrap_or(false)
}
pub fn rows<'a>(v: &'a Value, k: &str) -> &'a [Value] {
    v[k].as_array().map(Vec::as_slice).unwrap_or_default()
}
#[derive(Default)]
pub struct Store {
    pub info: Value,
    pub messages: HashMap<String, Value>,
    pub expanded: HashSet<String>,
    pub expanded_steps: HashSet<String>,
    pub expanded_live_all: HashSet<String>,
    pub drafts: HashMap<String, (String, Vec<String>)>,
    pub files: Vec<String>,
    pub result: Value,
}
impl Store {
    pub fn apply(&mut self, mut data: Value) {
        let ids: HashSet<&str> = rows(&data, "ids")
            .iter()
            .filter_map(Value::as_str)
            .collect();
        self.messages.retain(|k, _| ids.contains(k.as_str()));
        self.expanded.retain(|k| ids.contains(k.as_str()));
        self.expanded_live_all.retain(|k| ids.contains(k.as_str()));
        self.expanded_steps.retain(|k| {
            k.split(':')
                .next()
                .is_some_and(|mid| ids.contains(mid))
        });
        if let Value::Array(entries) = data["patch"].take() {
            for entry in entries {
                self.messages.insert(s(&entry, "id"), entry);
            }
        }
        self.info = data;
    }
}
#[test]
fn only_visible_messages_survive() {
    let mut a = Store::default();
    a.apply(serde_json::json!({"ids":["1"],"patch":[{"id":"1","content":"ok"}]}));
    a.apply(serde_json::json!({"ids":["1"],"patch":[]}));
    assert_eq!(a.messages["1"]["content"], "ok");
    a.apply(serde_json::json!({"ids":[],"patch":[]}));
    assert!(a.messages.is_empty());
}

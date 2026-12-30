//! Read-only local discovery (Codex/Claude/Antigravity/DeepSeek profiles & external history),
//! structured quota reporting, project bindings, and rich link extraction.
use crate::{engines, storage::*};
use anyhow::{Context, Result, bail, ensure};
use base64::{Engine as _, engine::general_purpose::STANDARD};
use regex::Regex;
use rusqlite::{Connection, OpenFlags, params};
use serde_json::{Value as V, json};
use std::{
    collections::{BTreeMap, HashMap, HashSet},
    env, fs,
    io::{BufRead, BufReader, Read, Seek, SeekFrom, Write},
    path::{Path, PathBuf},
    process::Stdio,
    sync::{Mutex, OnceLock},
    thread,
    time::{Duration, Instant, UNIX_EPOCH},
};

#[derive(Debug, Clone, Default)]
pub struct LocalProfile {
    pub default_model: String,
    pub models: Vec<String>,
    pub default_effort: String,
    pub efforts: Vec<String>,
    pub model_efforts: HashMap<String, Vec<String>>,
    pub model_fast: HashMap<String, bool>,
    pub supports_fast: bool,
}

impl LocalProfile {
    pub fn efforts_for_model(&self, model: &str) -> Vec<String> {
        let m = model.trim();
        let target = if m.is_empty() || m == "默认" {
            self.default_model.as_str()
        } else {
            m
        };
        if !target.is_empty() {
            if let Some(list) = self.model_efforts.get(target) {
                return list.clone();
            }
            // Match stripped base ID (e.g. `provider/org/claude-sonnet-4[1m]` -> `claude-sonnet-4`)
            let base = target
                .rsplit('/')
                .next()
                .unwrap_or(target)
                .split('[')
                .next()
                .unwrap_or(target);
            if let Some(list) = self.model_efforts.get(base) {
                return list.clone();
            }
        }
        self.efforts.clone()
    }

    pub fn supports_fast_for(&self, model: &str) -> bool {
        let m = model.trim();
        let target = if m.is_empty() || m == "默认" {
            self.default_model.as_str()
        } else {
            m
        };
        if !target.is_empty() {
            if let Some(&v) = self.model_fast.get(target) {
                return v;
            }
            let base = target
                .rsplit('/')
                .next()
                .unwrap_or(target)
                .split('[')
                .next()
                .unwrap_or(target);
            if let Some(&v) = self.model_fast.get(base) {
                return v;
            }
        }
        self.supports_fast
    }
}

#[derive(Debug, Clone, Default)]
struct DynamicProbeCache {
    agy_models: Vec<String>,
    dsh_models: Vec<String>,
}

static DYNAMIC_CACHE: OnceLock<Mutex<DynamicProbeCache>> = OnceLock::new();

fn dynamic_cache() -> &'static Mutex<DynamicProbeCache> {
    DYNAMIC_CACHE.get_or_init(|| Mutex::new(DynamicProbeCache::default()))
}

pub fn load_dynamic_profiles_cache(home: &Path) {
    let p = home.join("harness_profiles.json");
    let Ok(bytes) = fs::read(p) else {
        return;
    };
    let Ok(v) = serde_json::from_slice::<V>(&bytes) else {
        return;
    };
    let mut guard = dynamic_cache().lock().unwrap();
    let agy = array(&v, "agy_models");
    if !agy.is_empty() {
        guard.agy_models = agy;
    }
    let dsh = array(&v, "dsh_models");
    if !dsh.is_empty() {
        guard.dsh_models = dsh;
    }
}

fn probe_agy_models_live(cfg: &V) -> Vec<String> {
    let Ok(mut c) = engines::cli("antigravity", cfg) else {
        return vec![];
    };
    c.arg("models").stdout(Stdio::piped()).stderr(Stdio::null());
    let Ok(mut child) = c.spawn() else {
        return vec![];
    };
    let out = child.stdout.take().unwrap();
    let (tx, rx) = std::sync::mpsc::channel();
    thread::spawn(move || {
        let mut models = Vec::new();
        for line in BufReader::new(out).lines().map_while(Result::ok) {
            let t = line.trim();
            if t.is_empty() {
                continue;
            }
            let low = t.to_ascii_lowercase();
            if low.starts_with("fetching") || low.starts_with("warning") || low.starts_with("error") {
                continue;
            }
            let slug = t.split('\t').next().unwrap_or("").split_whitespace().next().unwrap_or("").trim();
            if !slug.is_empty()
                && slug.chars().all(|ch| ch.is_ascii_alphanumeric() || matches!(ch, '.' | '_' | '-'))
                && !models.iter().any(|m: &String| m == slug)
            {
                models.push(slug.to_owned());
            }
        }
        let _ = tx.send(models);
    });
    let res = rx.recv_timeout(Duration::from_secs(20)).unwrap_or_default();
    let _ = child.kill();
    let _ = child.wait();
    res
}

fn extract_dsh_schema_models(v: &V, out: &mut Vec<String>) {
    match v {
        V::Object(map) => {
            if let Some(arr) = map
                .get("models")
                .and_then(|m| m.get("default"))
                .and_then(V::as_array)
            {
                for item in arr {
                    let mid = st(item, "id").trim();
                    if !mid.is_empty() && !out.iter().any(|x| x == mid) {
                        out.push(mid.to_owned());
                    }
                }
            }
            for child in map.values() {
                extract_dsh_schema_models(child, out);
            }
        }
        V::Array(arr) => {
            for child in arr {
                extract_dsh_schema_models(child, out);
            }
        }
        _ => {}
    }
}

fn probe_dsh_models_live(cfg: &V) -> Vec<String> {
    let Ok(mut c) = engines::cli("deepseek", cfg) else {
        return vec![];
    };
    c.args(["--profile", "headless", "--dump-config-schema"])
        .stdout(Stdio::piped())
        .stderr(Stdio::null());
    let Ok(mut child) = c.spawn() else {
        return vec![];
    };
    let out = child.stdout.take().unwrap();
    let (tx, rx) = std::sync::mpsc::channel();
    thread::spawn(move || {
        let mut raw = String::new();
        let _ = BufReader::new(out).read_to_string(&mut raw);
        let mut models = Vec::new();
        if let Ok(sc) = serde_json::from_str::<V>(&raw) {
            extract_dsh_schema_models(&sc, &mut models);
        }
        let _ = tx.send(models);
    });
    let res = rx.recv_timeout(Duration::from_secs(20)).unwrap_or_default();
    let _ = child.kill();
    let _ = child.wait();
    res
}

static PROFILE_MEM_CACHE: OnceLock<Mutex<HashMap<(String, String), (Instant, LocalProfile)>>> =
    OnceLock::new();

pub fn invalidate_profile_cache() {
    if let Some(m) = PROFILE_MEM_CACHE.get() {
        m.lock().unwrap().clear();
    }
}

/// Probe live model lists from `agy models` and `dsh --dump-config-schema`, updating memory + disk cache.
pub fn probe_dynamic_profiles(cfg: &V, home: &Path) -> bool {
    let cfg1 = cfg.clone();
    let cfg2 = cfg.clone();
    let h1 = thread::spawn(move || probe_agy_models_live(&cfg1));
    let h2 = thread::spawn(move || probe_dsh_models_live(&cfg2));
    let agy = h1.join().unwrap_or_default();
    let dsh = h2.join().unwrap_or_default();
    let mut changed = false;
    let snap = {
        let mut g = dynamic_cache().lock().unwrap();
        if !agy.is_empty() && g.agy_models != agy {
            g.agy_models = agy;
            changed = true;
        }
        if !dsh.is_empty() && g.dsh_models != dsh {
            g.dsh_models = dsh;
            changed = true;
        }
        json!({
            "agy_models": g.agy_models,
            "dsh_models": g.dsh_models,
            "updated_at": now(),
        })
    };
    let _ = fs::write(home.join("harness_profiles.json"), snap.to_string());
    invalidate_profile_cache();
    changed
}

fn codex_home() -> PathBuf {
    env::var_os("CODEX_HOME")
        .map(PathBuf::from)
        .unwrap_or_else(|| engines::home().join(".codex"))
}

fn claude_home() -> PathBuf {
    env::var_os("CLAUDE_CONFIG_DIR")
        .map(PathBuf::from)
        .unwrap_or_else(|| engines::home().join(".claude"))
}

fn dsh_home() -> PathBuf {
    engines::home().join(".dsh")
}

pub fn find_agy_brain_dir(session_id: &str) -> Option<PathBuf> {
    let sid = session_id.trim();
    if sid.is_empty() {
        return None;
    }
    let home = engines::home();
    for root in [
        home.join(".gemini/antigravity-cli/brain"),
        home.join(".gemini/antigravity/brain"),
    ] {
        let cand = root.join(sid);
        if cand.is_dir() {
            return Some(cand);
        }
    }
    None
}

/// Read real Claude Code models, defaults, and per-model effort capabilities from disk
/// (`~/.claude/settings.json`, project `.claude/settings*.json`, and `~/.claude/cache/model-catalog/*-cc.json`).
pub fn claude_profile(workdir: Option<&Path>) -> LocalProfile {
    let mut prof = LocalProfile::default();
    let mut values = serde_json::json!({});
    let mut paths = vec![claude_home().join("settings.json")];
    if let Some(root) = workdir {
        paths.extend([
            root.join(".claude/settings.json"),
            root.join(".claude/settings.local.json"),
        ]);
    }
    let mut model_settings = serde_json::Map::new();
    let mut picker_models: Vec<String> = Vec::new();
    let mut env_caps = String::new();
    for path in paths {
        if let Ok(data) = fs::read(path)
            && let Ok(root) = serde_json::from_slice::<V>(&data)
        {
            for key in ["model", "effortLevel"] {
                if root[key].is_string() {
                    values[key] = root[key].clone();
                }
            }
            for key in [
                "ANTHROPIC_MODEL",
                "CLAUDE_CODE_EFFORT_LEVEL",
                "ANTHROPIC_DEFAULT_OPUS_MODEL",
                "ANTHROPIC_DEFAULT_SONNET_MODEL",
                "ANTHROPIC_DEFAULT_HAIKU_MODEL",
                "CLAUDE_CODE_MODEL_CAPABILITIES",
            ] {
                if root["env"][key].is_string() {
                    values[key] = root["env"][key].clone();
                }
            }
            if let Some(c) = root["env"]["CLAUDE_CODE_MODEL_CAPABILITIES"].as_str()
                && !c.trim().is_empty()
            {
                env_caps = c.trim().to_owned();
            }
            if let Some(opts) = root["modelPicker"]["options"].as_array() {
                for opt in opts {
                    let s = opt
                        .as_str()
                        .or_else(|| opt["model"].as_str())
                        .or_else(|| opt["value"].as_str())
                        .or_else(|| opt["id"].as_str())
                        .unwrap_or("")
                        .trim();
                    if !s.is_empty() && !picker_models.iter().any(|x| x == s) {
                        picker_models.push(s.to_owned());
                    }
                }
            }
            if let Some(ms) = root["modelSettings"].as_object() {
                for (k, v) in ms {
                    model_settings.insert(k.clone(), v.clone());
                }
            }
        }
    }
    let value = |key: &str| {
        env::var(key)
            .ok()
            .filter(|s| !s.is_empty())
            .unwrap_or_else(|| st(&values, key).to_owned())
    };
    let mut model = value("ANTHROPIC_MODEL");
    if model.is_empty() {
        model = st(&values, "model").to_owned();
    }
    let alias = match model.to_ascii_lowercase().as_str() {
        "opus" => Some("ANTHROPIC_DEFAULT_OPUS_MODEL"),
        "sonnet" => Some("ANTHROPIC_DEFAULT_SONNET_MODEL"),
        "haiku" => Some("ANTHROPIC_DEFAULT_HAIKU_MODEL"),
        _ => None,
    };
    if let Some(k) = alias {
        let target = value(k);
        if !target.is_empty() {
            model = target;
        }
    }
    prof.default_model = model.clone();
    prof.default_effort = value("CLAUDE_CODE_EFFORT_LEVEL");
    if prof.default_effort.is_empty() {
        prof.default_effort = st(&values, "effortLevel").into();
    }
    if prof.default_effort.is_empty() && !model.is_empty() {
        let base = model
            .rsplit('/')
            .next()
            .unwrap_or(&model)
            .split('[')
            .next()
            .unwrap_or(&model);
        if let Some(eff) = model_settings
            .get(&model)
            .or_else(|| model_settings.get(base))
            .and_then(|v| v["effortLevel"].as_str())
        {
            prof.default_effort = eff.to_owned();
        }
    }

    // Parse CLAUDE_CODE_MODEL_CAPABILITIES (e.g. `claude-sonnet-4=effort,max_effort;...`)
    let caps_raw = env::var("CLAUDE_CODE_MODEL_CAPABILITIES")
        .ok()
        .filter(|s| !s.is_empty())
        .unwrap_or(env_caps);
    for seg in caps_raw.split(';') {
        let Some((mid_raw, caps_str)) = seg.split_once('=') else {
            continue;
        };
        let mid = mid_raw.trim();
        if mid.is_empty() {
            continue;
        }
        let tokens: HashSet<&str> = caps_str.split(',').map(str::trim).collect();
        let mut levels = Vec::new();
        if tokens.contains("effort") {
            levels.extend(["low", "medium", "high"].into_iter().map(str::to_owned));
        }
        if tokens.contains("xhigh_effort") {
            levels.push("xhigh".into());
        }
        if tokens.contains("max_effort") {
            levels.push("max".into());
        }
        if !levels.is_empty() {
            prof.model_efforts.insert(mid.to_owned(), levels.clone());
            let base = mid.rsplit('/').next().unwrap_or(mid).split('[').next().unwrap_or(mid);
            prof.model_efforts.entry(base.to_owned()).or_insert(levels);
        }
    }

    // Add default model + picker options first (reflects user's real configured provider/gateway models!)
    for m in std::iter::once(model.clone()).chain(picker_models) {
        if !m.is_empty() && !prof.models.iter().any(|x| x == &m) {
            prof.models.push(m);
        }
    }

    // Read cached Claude Code model catalog (`*-cc.json`, fallback `*-ccd.json`)
    let mc_dir = claude_home().join("cache/model-catalog");
    if let Ok(rd) = fs::read_dir(&mc_dir) {
        let mut cc_files: Vec<PathBuf> = Vec::new();
        let mut ccd_files: Vec<PathBuf> = Vec::new();
        for ent in rd.flatten() {
            let p = ent.path();
            let name = p.file_name().and_then(|s| s.to_str()).unwrap_or("");
            if name.ends_with("-cc.json") {
                cc_files.push(p);
            } else if name.ends_with("-ccd.json") {
                ccd_files.push(p);
            }
        }
        let sort_newest = |v: &mut Vec<PathBuf>| {
            v.sort_by_cached_key(|p| std::cmp::Reverse(p.metadata().and_then(|m| m.modified()).ok()));
        };
        sort_newest(&mut cc_files);
        sort_newest(&mut ccd_files);
        for mf in cc_files.into_iter().take(1).chain(ccd_files.into_iter().take(1)) {
            let Ok(bytes) = fs::read(&mf) else { continue };
            let Ok(cdata) = serde_json::from_slice::<V>(&bytes) else { continue };
            let Some(raw_models) = cdata["catalog"]["config"]["models"].as_array() else {
                continue;
            };
            for item in raw_models {
                let mid = st(item, "id").trim();
                if mid.is_empty() {
                    continue;
                }
                if !prof.models.iter().any(|x| x == mid) {
                    prof.models.push(mid.to_owned());
                }
                let mut levels: Vec<String> = Vec::new();
                if let Some(arr) = item["runtime"]["effort_levels"].as_array() {
                    for lv in arr {
                        if let Some(s) = lv.as_str()
                            && !s.is_empty()
                            && !levels.iter().any(|x| x == s)
                        {
                            levels.push(s.to_owned());
                        }
                    }
                } else if let Some(arr) = item["thinking"]["effort_options"].as_array() {
                    for opt in arr {
                        let s = st(opt, "id");
                        if !s.is_empty() && !levels.iter().any(|x| x == s) {
                            levels.push(s.to_owned());
                        }
                    }
                }
                let thinking_none = item["thinking"]["type"] == "none";
                if thinking_none {
                    prof.model_efforts.insert(mid.to_owned(), vec![]);
                } else if !levels.is_empty() {
                    for lv in &levels {
                        if !prof.efforts.iter().any(|x| x == lv) {
                            prof.efforts.push(lv.clone());
                        }
                    }
                    prof.model_efforts.entry(mid.to_owned()).or_insert(levels);
                }
                if item["fast_mode"].is_object() {
                    prof.model_fast.insert(mid.to_owned(), true);
                }
                if prof.default_effort.is_empty()
                    && mid == prof.default_model
                    && let Some(de) = item["runtime"]["default_effort"].as_str()
                {
                    prof.default_effort = de.to_owned();
                }
            }
            if !prof.models.is_empty() {
                break;
            }
        }
    }
    // Map standard short aliases (`opus`, `sonnet`, `haiku`) to their target efforts if present
    for (short_a, env_k) in [
        ("opus", "ANTHROPIC_DEFAULT_OPUS_MODEL"),
        ("sonnet", "ANTHROPIC_DEFAULT_SONNET_MODEL"),
        ("haiku", "ANTHROPIC_DEFAULT_HAIKU_MODEL"),
    ] {
        let target = value(env_k);
        if !target.is_empty() {
            let effs = prof.efforts_for_model(&target);
            if !effs.is_empty() {
                prof.model_efforts.entry(short_a.into()).or_insert(effs);
            }
        }
    }
    if prof.efforts.is_empty() {
        prof.efforts = vec!["low".into(), "medium".into(), "high".into(), "xhigh".into(), "max".into()];
    }
    prof
}

pub fn detect_local_profile(engine: &str, cfg: &V) -> LocalProfile {
    detect_local_profile_in(engine, cfg, None)
}

pub fn detect_local_profile_in(engine: &str, cfg: &V, workdir: Option<&Path>) -> LocalProfile {
    let cache_key = (
        engine.to_owned(),
        format!(
            "{}|{}",
            workdir.map(|p| p.to_string_lossy().to_string()).unwrap_or_default(),
            st(cfg, "default_model")
        ),
    );
    let cache = PROFILE_MEM_CACHE.get_or_init(|| Mutex::new(HashMap::new()));
    if let Some((ts, prof)) = cache.lock().unwrap().get(&cache_key)
        && ts.elapsed().as_secs() < 30
    {
        return prof.clone();
    }
    let prof = detect_local_profile_in_uncached(engine, cfg, workdir);
    cache.lock().unwrap().insert(cache_key, (Instant::now(), prof.clone()));
    prof
}

fn detect_local_profile_in_uncached(engine: &str, cfg: &V, workdir: Option<&Path>) -> LocalProfile {
    let mut prof = LocalProfile::default();
    match engine {
        "codex" => {
            let ch = codex_home();
            if let Ok(raw) = fs::read_to_string(ch.join("config.toml"))
                && let Ok(val) = raw.parse::<toml::Value>()
            {
                if let Some(m) = val.get("model").and_then(toml::Value::as_str) {
                    prof.default_model = m.to_owned();
                }
                if let Some(e) = val.get("model_reasoning_effort").and_then(toml::Value::as_str) {
                    prof.default_effort = e.to_owned();
                }
            }
            for fname in ["models_cache.json", "model_catalog.json"] {
                if let Ok(bytes) = fs::read(ch.join(fname))
                    && let Ok(root) = serde_json::from_slice::<V>(&bytes)
                {
                    for item in root["models"].as_array().into_iter().flatten() {
                        if item["visibility"] == "hide" {
                            continue;
                        }
                        let slug = st(item, "slug");
                        if slug.is_empty() {
                            continue;
                        }
                        if !prof.models.iter().any(|m| m == slug) {
                            prof.models.push(slug.to_owned());
                        }
                        let fast = item["additional_speed_tiers"]
                            .as_array()
                            .is_some_and(|a| !a.is_empty())
                            || item["service_tiers"]
                                .as_array()
                                .is_some_and(|a| a.iter().any(|x| x == "priority" || x == "fast"));
                        prof.model_fast.insert(slug.to_owned(), fast);
                        if fast {
                            prof.supports_fast = true;
                        }
                        if let Some(arr) = item["supported_reasoning_levels"].as_array() {
                            let mut levels = Vec::new();
                            for lv in arr {
                                let name = lv
                                    .as_str()
                                    .or_else(|| lv["effort"].as_str())
                                    .unwrap_or("")
                                    .trim();
                                if !name.is_empty() && !levels.iter().any(|x| x == name) {
                                    levels.push(name.to_owned());
                                }
                                if !name.is_empty() && !prof.efforts.iter().any(|x| x == name) {
                                    prof.efforts.push(name.to_owned());
                                }
                            }
                            if !levels.is_empty() {
                                prof.model_efforts.insert(slug.to_owned(), levels);
                            }
                        }
                        if prof.default_effort.is_empty()
                            && slug == prof.default_model
                            && let Some(de) = item["default_reasoning_level"].as_str()
                        {
                            prof.default_effort = de.to_owned();
                        }
                    }
                    if !prof.models.is_empty() {
                        break;
                    }
                }
            }
            if prof.efforts.is_empty() {
                prof.efforts = vec!["low".into(), "medium".into(), "high".into(), "xhigh".into()];
            }
        }
        "claude" => {
            prof = claude_profile(workdir);
        }
        "antigravity" => {
            let home = engines::home();
            for p in [
                home.join(".gemini/antigravity-cli/settings.json"),
                home.join(".gemini/settings.json"),
            ] {
                if let Ok(bytes) = fs::read(&p)
                    && let Ok(root) = serde_json::from_slice::<V>(&bytes)
                {
                    let m = root["model"]
                        .as_str()
                        .or_else(|| root["model"]["name"].as_str())
                        .or_else(|| root["defaultModel"].as_str())
                        .unwrap_or("");
                    if !m.is_empty() && prof.default_model.is_empty() {
                        prof.default_model = m.to_owned();
                    }
                    if let Some(e) = root["effort"].as_str()
                        && !e.is_empty()
                        && prof.default_effort.is_empty()
                    {
                        prof.default_effort = e.to_ascii_lowercase();
                    }
                }
            }
            let cached = dynamic_cache().lock().unwrap().agy_models.clone();
            for m in cached {
                if !prof.models.iter().any(|x| x == &m) {
                    prof.models.push(m);
                }
            }
            prof.efforts = vec![
                "none".into(),
                "low".into(),
                "medium".into(),
                "high".into(),
                "xhigh".into(),
                "max".into(),
            ];
        }
        "deepseek" => {
            let (m, eff) = read_dsh_patch_defaults();
            prof.default_model = m;
            prof.default_effort = eff;
            let cached = dynamic_cache().lock().unwrap().dsh_models.clone();
            for item in cached {
                if !prof.models.iter().any(|x| x == &item) {
                    prof.models.push(item);
                }
            }
            if prof.models.is_empty() {
                for fallback in ["deepseek-chat", "deepseek-reasoner"] {
                    prof.models.push(fallback.into());
                }
            }
            prof.efforts = vec!["off".into(), "low".into(), "high".into(), "max".into()];
            for m_id in &prof.models {
                prof.model_efforts.insert(m_id.clone(), prof.efforts.clone());
            }
        }
        _ => {}
    }
    let dm = st(cfg, "default_model");
    if !dm.is_empty() && !prof.models.iter().any(|x| x == dm) {
        prof.models.insert(0, dm.to_owned());
    }
    prof
}

pub fn read_dsh_patch_defaults() -> (String, String) {
    let home = dsh_home();
    let mut model = String::new();
    let mut effort = String::new();
    for profile in ["desktop", "headless"] {
        let p = home.join("profiles").join(profile).join("cordis.patch.yml");
        let Ok(raw) = fs::read_to_string(&p) else {
            continue;
        };
        let mut in_default = false;
        for line in raw.lines() {
            let t = line.trim();
            if t.starts_with("- id:") {
                in_default = t.contains("agent-default-model");
                continue;
            }
            if !in_default {
                continue;
            }
            if let Some(rest) = t.strip_prefix("model:")
                && model.is_empty()
            {
                model = rest.trim().trim_matches('"').trim_matches('\'').to_owned();
            } else if let Some(rest) = t.strip_prefix("reasoningEffort:")
                && effort.is_empty()
            {
                effort = rest.trim().trim_matches('"').trim_matches('\'').to_owned();
            }
        }
        if !model.is_empty() {
            break;
        }
    }
    (model, effort)
}

pub fn detect_all_engines(cfg: &V) -> V {
    let mut map = serde_json::Map::new();
    let mut ready = 0usize;
    let mut total = 0usize;
    for eng in ["antigravity", "codex", "claude", "deepseek"] {
        total += 1;
        let ecfg = &cfg["engines"][eng];
        let prof = detect_local_profile(eng, ecfg);
        let found = engines::find(eng, cfg).ok();
        let available = found.is_some();
        if available {
            ready += 1;
        }
        let status = if available {
            match eng {
                "codex" => "Codex 就绪",
                "antigravity" => "AGY 就绪",
                "claude" => "Claude 就绪",
                "deepseek" => "DeepSeek 就绪",
                _ => "就绪",
            }
        } else {
            "未检测到 CLI"
        };
        map.insert(
            eng.into(),
            json!({
                "available": available,
                "executable": found.map(|p| p.to_string_lossy().to_string()).unwrap_or_default(),
                "status": status,
                "default_model": prof.default_model,
                "default_effort": prof.default_effort,
            }),
        );
    }
    json!({"ready": ready, "total": total, "engines": map})
}

// =========================================================================
// External History Discovery & Transcript Loading (Codex + Claude + AGY)
// =========================================================================

fn open_ro(path: &Path) -> Option<Connection> {
    if !path.is_file() {
        return None;
    }
    Connection::open_with_flags(
        path,
        OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX,
    )
    .ok()
}

fn norm_win_path(raw: &str) -> String {
    let mut s = raw.trim().trim_matches('"').trim_matches('\'').to_owned();
    if s.is_empty() {
        return s;
    }
    if let Some(rest) = s.strip_prefix(r"\\?\UNC\") {
        s = format!(r"\\{rest}");
    } else if let Some(rest) = s.strip_prefix(r"\\?\") {
        s = rest.to_owned();
    }
    if s.to_lowercase().starts_with("file://")
        && let Ok(u) = url::Url::parse(&s)
    {
        if let Ok(p) = u.to_file_path() {
            s = p.to_string_lossy().to_string();
        } else {
            let mut p = url::form_urlencoded::parse(format!("p={}", u.path()).as_bytes())
                .next()
                .map(|x| x.1.into_owned())
                .unwrap_or_else(|| u.path().to_owned());
            if p.len() >= 3 && p.starts_with('/') && p.as_bytes()[2] == b':' {
                p.remove(0);
            }
            s = p;
        }
    }
    if cfg!(windows) {
        s = s.replace('/', "\\");
        while s.len() > 3 && s.ends_with('\\') {
            s.pop();
        }
        if s.len() >= 2 && s.as_bytes()[1] == b':' {
            let mut chars = s.chars();
            if let Some(c) = chars.next() {
                s = format!("{}{}", c.to_ascii_uppercase(), chars.as_str());
            }
        }
    }
    s
}

fn fmt_unix(val: f64) -> (String, f64) {
    if val <= 0. {
        return (String::new(), 0.);
    }
    let sec = if val > 1e15 {
        val / 1e9
    } else if val > 1e12 {
        val / 1e3
    } else {
        val
    };
    let Some(dt) = chrono::DateTime::from_timestamp(sec as i64, 0) else {
        return (String::new(), 0.);
    };
    let local = dt.with_timezone(&chrono::Local);
    (local.format("%Y-%m-%d %H:%M:%S").to_string(), sec)
}

fn parse_iso_ts(raw: &str) -> (String, f64) {
    let s = raw.trim();
    if s.is_empty() || s.starts_with("0001-01-01") {
        return (String::new(), 0.);
    }
    if let Ok(dt) = chrono::DateTime::parse_from_rfc3339(s) {
        let local = dt.with_timezone(&chrono::Local);
        return (
            local.format("%Y-%m-%d %H:%M:%S").to_string(),
            dt.timestamp() as f64,
        );
    }
    if let Ok(ndt) = chrono::NaiveDateTime::parse_from_str(&s[..s.len().min(19)], "%Y-%m-%d %H:%M:%S") {
        return (
            ndt.format("%Y-%m-%d %H:%M:%S").to_string(),
            ndt.and_utc().timestamp() as f64,
        );
    }
    (String::new(), 0.)
}

fn clean_prompt_title(raw: &str, fallback: &str) -> String {
    let mut text = raw.trim().to_owned();
    if text.is_empty() {
        return fallback.to_owned();
    }
    if let Some(rest) = text.strip_prefix("<USER_REQUEST>") {
        text = rest.trim().to_owned();
    }
    if let Some(rest) = text.strip_suffix("</USER_REQUEST>") {
        text = rest.trim().to_owned();
    }
    if let Some((_, tail)) = text.split_once("【近期对话】") {
        let mut picked = String::new();
        for ln in tail.lines() {
            let s = ln.trim();
            if s.is_empty()
                || s.starts_with("（更早的")
                || s.starts_with("请结合以上")
                || s.starts_with("请针对")
            {
                continue;
            }
            if let Some(idx) = s.find(']') {
                let after = s[idx + 1..].trim();
                if let Some((who, body)) = after.split_once(':').or_else(|| after.split_once('：')) {
                    let b = body.trim();
                    if matches!(b, "（已停止生成）" | "（无回复内容）") || b.starts_with('⚠') {
                        continue;
                    }
                    if matches!(who.trim(), "我" | "User" | "用户") {
                        picked = b.to_owned();
                        break;
                    }
                    if picked.is_empty() {
                        picked = b.to_owned();
                    }
                }
            }
        }
        if !picked.is_empty() {
            text = picked;
        }
    } else if text.starts_with("【项目主目录】") || text.starts_with("【项目名称】") {
        text = text
            .lines()
            .map(str::trim)
            .find(|l| !l.is_empty() && !l.starts_with('【'))
            .unwrap_or(fallback)
            .to_owned();
    }
    let flat = text.split_whitespace().collect::<Vec<_>>().join(" ");
    if flat.is_empty() || matches!(flat.as_str(), "（已停止生成）" | "（无回复内容）") {
        return fallback.to_owned();
    }
    let mut out: String = flat.chars().take(60).collect();
    if flat.chars().count() > 60 {
        out.push('…');
    }
    out
}

fn clean_user_body(raw: &str) -> String {
    let mut s = raw.trim();
    if let Some(r) = s.strip_prefix("<USER_REQUEST>") {
        s = r.trim();
    }
    if let Some(r) = s.strip_suffix("</USER_REQUEST>") {
        s = r.trim();
    }
    s.to_owned()
}

fn is_codex_system_injection(text: &str) -> bool {
    let t = text.trim_start();
    [
        "# AGENTS.md",
        "<INSTRUCTIONS>",
        "<environment_context>",
        "<skills_instructions>",
        "<permissions instructions>",
        "<multi_agent_role>",
        "<collaboration_mode>",
        "<turn_aborted>",
    ]
    .iter()
    .any(|p| t.starts_with(p))
}

fn decode_workspace_uris(raw: &str) -> Vec<String> {
    let s = raw.trim();
    if s.is_empty() {
        return vec![];
    }
    let mut out = Vec::new();
    if let Ok(arr) = serde_json::from_str::<Vec<String>>(s) {
        for u in arr {
            let p = norm_win_path(&u);
            if !p.is_empty() && !out.contains(&p) {
                out.push(p);
            }
        }
        return out;
    }
    let p = norm_win_path(s);
    if !p.is_empty() {
        out.push(p);
    }
    out
}

#[derive(Clone)]
struct ExtItem {
    source: String,
    engine: String,
    source_label: String,
    external_id: String,
    title: String,
    preview: String,
    project_id: String,
    project_name: String,
    workdir: String,
    extra_workdirs: Vec<String>,
    updated_at: String,
    updated_ts: f64,
    native_resumable: bool,
    model: String,
    rollout_path: String,
}

impl ExtItem {
    fn to_json(&self) -> V {
        json!({
            "source": self.source,
            "engine": self.engine,
            "source_label": self.source_label,
            "external_id": self.external_id,
            "title": self.title,
            "preview": self.preview,
            "project_id": self.project_id,
            "project_name": self.project_name,
            "workdir": self.workdir,
            "extra_workdirs": self.extra_workdirs,
            "updated_at": self.updated_at,
            "time_short": short_time(&self.updated_at),
            "native_resumable": self.native_resumable,
            "model": self.model,
        })
    }
}

fn load_codex_maps() -> (
    HashMap<String, (String, Vec<String>)>,
    HashMap<String, String>,
    HashMap<String, String>,
    HashMap<String, String>,
) {
    let ch = codex_home();
    let mut proj_by_id: HashMap<String, (String, Vec<String>)> = HashMap::new();
    let mut proj_by_root: HashMap<String, String> = HashMap::new();
    let mut thread_to_proj: HashMap<String, String> = HashMap::new();
    let mut thread_titles: HashMap<String, String> = HashMap::new();

    if let Some(conn) = open_ro(&ch.join("state_5.sqlite")) {
        if let Ok(mut q) = conn.prepare("SELECT id,name FROM projects")
            && let Ok(rows) = q.query_map([], |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1).unwrap_or_default())))
        {
            for (pid, name) in rows.flatten() {
                if !pid.is_empty() {
                    proj_by_id.insert(pid, (name, vec![]));
                }
            }
        }
        if let Ok(mut q) = conn.prepare("SELECT project_id,path FROM project_roots ORDER BY position ASC")
            && let Ok(rows) = q.query_map([], |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1).unwrap_or_default())))
        {
            for (pid, raw_p) in rows.flatten() {
                let p = norm_win_path(&raw_p);
                if let Some(entry) = proj_by_id.get_mut(&pid)
                    && !p.is_empty()
                {
                    if !entry.1.contains(&p) {
                        entry.1.push(p.clone());
                    }
                    proj_by_root.entry(norm_path_key(&p)).or_insert(pid);
                }
            }
        }
    }
    if let Ok(raw) = fs::read_to_string(ch.join(".codex-global-state.json"))
        && let Ok(data) = serde_json::from_str::<V>(&raw)
    {
        if let Some(lps) = data["local-projects"].as_object() {
            for (pid, info) in lps {
                let roots: Vec<String> = info["rootPaths"]
                    .as_array()
                    .into_iter()
                    .flatten()
                    .filter_map(V::as_str)
                    .map(norm_win_path)
                    .filter(|s| !s.is_empty())
                    .collect();
                let name = st(info, "name").trim().to_owned();
                let entry = proj_by_id
                    .entry(pid.clone())
                    .or_insert_with(|| (name.clone(), vec![]));
                if entry.0.is_empty() {
                    entry.0 = name;
                }
                for rt in roots {
                    if !entry.1.contains(&rt) {
                        entry.1.push(rt.clone());
                    }
                    proj_by_root.entry(norm_path_key(&rt)).or_insert(pid.clone());
                }
            }
        }
        if let Some(tpa) = data["thread-project-assignments"].as_object() {
            for (tid, info) in tpa {
                let pid = st(info, "projectId");
                if !pid.is_empty() {
                    thread_to_proj.insert(tid.clone(), pid.to_owned());
                }
            }
        }
        if let Some(tt) = data["thread-titles"]["titles"]
            .as_object()
            .or_else(|| data["thread-titles"].as_object())
        {
            for (tid, tv) in tt {
                if let Some(s) = tv.as_str()
                    && !s.trim().is_empty()
                {
                    thread_titles.insert(tid.clone(), s.trim().to_owned());
                }
            }
        }
    }
    (proj_by_id, proj_by_root, thread_to_proj, thread_titles)
}

fn scan_codex(limit: usize) -> Vec<ExtItem> {
    let ch = codex_home();
    if !ch.is_dir() {
        return vec![];
    }
    let (proj_by_id, proj_by_root, thread_to_proj, thread_titles) = load_codex_maps();
    let mut items = Vec::new();
    if let Some(conn) = open_ro(&ch.join("state_5.sqlite")) {
        let mut cols = HashSet::new();
        if let Ok(mut q) = conn.prepare("PRAGMA table_info(threads)")
            && let Ok(rows) = q.query_map([], |r| r.get::<_, String>(1))
        {
            for c in rows.flatten() {
                cols.insert(c);
            }
        }
        let mut sel = vec![
            "id",
            "rollout_path",
            "updated_at",
            "source",
            "cwd",
            "title",
            "archived",
        ];
        for opt in ["first_user_message", "preview", "name", "project_id", "model"] {
            if cols.contains(opt) {
                sel.push(opt);
            }
        }
        let sql = format!(
            "SELECT {} FROM threads WHERE archived=0 AND source NOT LIKE '%subagent%' ORDER BY updated_at DESC LIMIT ?",
            sel.join(",")
        );
        if let Ok(mut q) = conn.prepare(&sql) {
            let names: Vec<String> = q.column_names().into_iter().map(str::to_string).collect();
            if let Ok(mut rs) = q.query([limit as i64]) {
                while let Ok(Some(r)) = rs.next() {
                    let get_s = |col: &str| -> String {
                        names
                            .iter()
                            .position(|c| c == col)
                            .and_then(|i| r.get::<_, Option<String>>(i).ok().flatten())
                            .unwrap_or_default()
                    };
                    let tid = get_s("id");
                    if tid.is_empty() {
                        continue;
                    }
                    let raw_src = get_s("source").to_lowercase();
                    let is_cli = matches!(raw_src.as_str(), "exec" | "cli" | "tui");
                    let cwd = norm_win_path(&get_s("cwd"));
                    let mut pid = get_s("project_id");
                    if pid.is_empty() {
                        pid = thread_to_proj.get(&tid).cloned().unwrap_or_default();
                    }
                    if pid.is_empty() && !cwd.is_empty() {
                        pid = proj_by_root.get(&norm_path_key(&cwd)).cloned().unwrap_or_default();
                    }
                    let pinfo = proj_by_id.get(&pid);
                    let pname = pinfo
                        .map(|x| x.0.clone())
                        .filter(|s| !s.is_empty())
                        .unwrap_or_else(|| {
                            Path::new(&cwd)
                                .file_name()
                                .and_then(|s| s.to_str())
                                .unwrap_or("Codex 默认")
                                .to_owned()
                        });
                    let mut extra_dirs = vec![];
                    if let Some((_, roots)) = pinfo {
                        for rt in roots {
                            if norm_path_key(rt) != norm_path_key(&cwd) {
                                extra_dirs.push(rt.clone());
                            }
                        }
                    }
                    let raw_title = thread_titles
                        .get(&tid)
                        .cloned()
                        .filter(|s| !s.is_empty())
                        .or_else(|| {
                            let n = get_s("name");
                            (!n.is_empty()).then_some(n)
                        })
                        .unwrap_or_else(|| get_s("title"));
                    let raw_first = get_s("first_user_message");
                    let raw_prev = get_s("preview");
                    let fallback = format!("Codex {}", &tid[..tid.len().min(8)]);
                    let title = clean_prompt_title(
                        if !raw_title.is_empty() {
                            &raw_title
                        } else if !raw_first.is_empty() {
                            &raw_first
                        } else {
                            &raw_prev
                        },
                        &fallback,
                    );
                    let preview = clean_prompt_title(
                        if !raw_prev.is_empty() {
                            &raw_prev
                        } else if !raw_first.is_empty() {
                            &raw_first
                        } else {
                            &raw_title
                        },
                        "",
                    );
                    let updated_num = names
                        .iter()
                        .position(|c| c == "updated_at")
                        .and_then(|i| {
                            r.get::<_, f64>(i)
                                .ok()
                                .or_else(|| r.get::<_, i64>(i).ok().map(|v| v as f64))
                        })
                        .unwrap_or(0.);
                    let (ts_str, ts_val) = fmt_unix(updated_num);
                    items.push(ExtItem {
                        source: if is_cli { "codex_cli" } else { "codex_app" }.into(),
                        engine: "codex".into(),
                        source_label: if is_cli { "Codex CLI" } else { "Codex App" }.into(),
                        external_id: tid,
                        title,
                        preview,
                        project_id: pid,
                        project_name: pname,
                        workdir: cwd,
                        extra_workdirs: extra_dirs,
                        updated_at: ts_str,
                        updated_ts: ts_val,
                        native_resumable: true,
                        model: get_s("model"),
                        rollout_path: norm_win_path(&get_s("rollout_path")),
                    });
                }
            }
        }
    }
    if !items.is_empty() {
        return items;
    }
    // Fallback to scanning ~/.codex/sessions if state_5.sqlite absent
    let mut files = vec![];
    list_jsonl(&ch.join("sessions"), 4, &mut files);
    files.sort_by_cached_key(|p| std::cmp::Reverse(p.metadata().and_then(|m| m.modified()).ok()));
    for path in files.into_iter().take(limit) {
        if let Some(it) = peek_codex_jsonl(&path) {
            items.push(it);
        }
    }
    items
}

fn list_jsonl(root: &Path, levels: u8, out: &mut Vec<PathBuf>) {
    if levels == 0 {
        return;
    }
    if let Ok(items) = fs::read_dir(root) {
        for it in items.flatten() {
            let Ok(kind) = it.file_type() else { continue };
            if kind.is_dir() {
                list_jsonl(&it.path(), levels - 1, out);
            } else if kind.is_file() && it.path().extension().is_some_and(|v| v == "jsonl") {
                out.push(it.path());
            }
        }
    }
}

fn peek_codex_jsonl(path: &Path) -> Option<ExtItem> {
    let mut cwd = String::new();
    let mut sid = String::new();
    let mut title = String::new();
    for line in BufReader::new(fs::File::open(path).ok()?)
        .lines()
        .take(64)
        .map_while(Result::ok)
    {
        let Ok(v) = serde_json::from_str::<V>(&line) else {
            continue;
        };
        let p = &v["payload"];
        if v["type"] == "session_meta" {
            cwd = norm_win_path(st(p, "cwd"));
            sid = st(p, "id").to_owned();
        }
        if v["type"] == "response_item" && p["type"] == "message" && st(p, "role") == "user" {
            let txt = extract_content_text(&p["content"]);
            if !txt.is_empty() && !is_codex_system_injection(&txt) && title.is_empty() {
                title = clean_prompt_title(&txt, "Codex 对话");
                break;
            }
        }
    }
    if sid.is_empty() || title.is_empty() {
        return None;
    }
    let mtime = path
        .metadata()
        .ok()
        .and_then(|m| m.modified().ok())
        .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.);
    let (ts_str, ts_val) = fmt_unix(mtime);
    let pname = Path::new(&cwd)
        .file_name()
        .and_then(|s| s.to_str())
        .unwrap_or("Codex CLI")
        .to_owned();
    Some(ExtItem {
        source: "codex_cli".into(),
        engine: "codex".into(),
        source_label: "Codex CLI".into(),
        external_id: sid,
        title: title.clone(),
        preview: title,
        project_id: String::new(),
        project_name: pname,
        workdir: cwd,
        extra_workdirs: vec![],
        updated_at: ts_str,
        updated_ts: ts_val,
        native_resumable: true,
        model: String::new(),
        rollout_path: path.to_string_lossy().to_string(),
    })
}

fn extract_content_text(v: &V) -> String {
    if let Some(s) = v.as_str() {
        return s.trim().to_owned();
    }
    v.as_array()
        .into_iter()
        .flatten()
        .filter_map(|blk| {
            if let Some(s) = blk.as_str() {
                Some(s.trim().to_owned())
            } else if matches!(st(blk, "type"), "text" | "input_text" | "output_text") {
                let t = st(blk, "text").trim();
                (!t.is_empty()).then(|| t.to_owned())
            } else {
                None
            }
        })
        .collect::<Vec<_>>()
        .join("\n")
}

fn scan_claude(limit: usize) -> Vec<ExtItem> {
    let ch = claude_home();
    if !ch.is_dir() {
        return vec![];
    }
    // 1. Desktop local_ session metadata
    let mut desktop_meta: HashMap<String, (String, String, f64)> = HashMap::new();
    if let Some(appdata) = env::var_os("APPDATA") {
        let root = PathBuf::from(appdata).join("Claude/claude-code-sessions");
        let mut stack = vec![root];
        while let Some(dir) = stack.pop() {
            if let Ok(rd) = fs::read_dir(&dir) {
                for ent in rd.flatten() {
                    let p = ent.path();
                    if p.is_dir() {
                        stack.push(p);
                    } else if p
                        .file_name()
                        .and_then(|n| n.to_str())
                        .is_some_and(|n| n.starts_with("local_") && n.ends_with(".json"))
                        && let Ok(raw) = fs::read_to_string(&p)
                        && let Ok(obj) = serde_json::from_str::<V>(&raw)
                    {
                        let sid = st(&obj, "cliSessionId").trim().to_owned();
                        if !sid.is_empty() {
                            let cwd = norm_win_path(
                                if !st(&obj, "cwd").is_empty() {
                                    st(&obj, "cwd")
                                } else {
                                    st(&obj, "originCwd")
                                },
                            );
                            let title = if !st(&obj, "title").is_empty() {
                                st(&obj, "title")
                            } else {
                                st(&obj, "name")
                            }
                            .trim()
                            .to_owned();
                            let ts = obj["lastActivityAt"]
                                .as_f64()
                                .or_else(|| obj["lastFocusedAt"].as_f64())
                                .or_else(|| obj["createdAt"].as_f64())
                                .unwrap_or(0.);
                            desktop_meta.insert(sid, (cwd, title, ts));
                        }
                    }
                }
            }
        }
    }
    // 2. history.jsonl
    let mut hist_meta: HashMap<String, (String, String, String, f64)> = HashMap::new();
    if let Ok(file) = fs::File::open(ch.join("history.jsonl")) {
        for line in BufReader::new(file).lines().map_while(Result::ok) {
            let Ok(obj) = serde_json::from_str::<V>(&line) else {
                continue;
            };
            let sid = st(&obj, "sessionId").trim().to_owned();
            if sid.is_empty() {
                continue;
            }
            let disp = st(&obj, "display").trim().to_owned();
            let proj = norm_win_path(st(&obj, "project"));
            let ts = obj["timestamp"].as_f64().unwrap_or(0.);
            let entry = hist_meta
                .entry(sid)
                .or_insert_with(|| (String::new(), String::new(), String::new(), 0.));
            if !disp.is_empty() && !disp.starts_with('/') {
                if entry.0.is_empty() {
                    entry.0 = disp.clone();
                }
                entry.1 = disp;
            }
            if entry.2.is_empty() && !proj.is_empty() {
                entry.2 = proj;
            }
            if ts > entry.3 {
                entry.3 = ts;
            }
        }
    }
    // 3. ~/.claude/projects/*/*.jsonl
    let mut candidates = vec![];
    if let Ok(rd) = fs::read_dir(ch.join("projects")) {
        for pf in rd.flatten() {
            if !pf.path().is_dir() {
                continue;
            }
            if let Ok(files) = fs::read_dir(pf.path()) {
                for jf in files.flatten() {
                    let p = jf.path();
                    if p.extension().is_some_and(|e| e == "jsonl")
                        && let Ok(md) = p.metadata()
                        && md.len() >= 120
                    {
                        let mt = md
                            .modified()
                            .ok()
                            .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
                            .map(|d| d.as_secs_f64())
                            .unwrap_or(0.);
                        candidates.push((mt, p));
                    }
                }
            }
        }
    }
    candidates.sort_by(|a, b| b.0.partial_cmp(&a.0).unwrap_or(std::cmp::Ordering::Equal));
    let mut items = Vec::new();
    let mut seen = HashSet::new();
    for (mtime, jf) in candidates.into_iter().take(limit * 2) {
        let sid = jf
            .file_stem()
            .and_then(|s| s.to_str())
            .unwrap_or("")
            .to_owned();
        if sid.is_empty() || !seen.insert(sid.clone()) {
            continue;
        }
        let dm = desktop_meta.get(&sid);
        let hm = hist_meta.get(&sid);
        let mut cwd = dm
            .map(|x| x.0.clone())
            .filter(|s| !s.is_empty())
            .or_else(|| hm.map(|x| x.2.clone()).filter(|s| !s.is_empty()))
            .unwrap_or_default();
        let mut title = dm
            .map(|x| x.1.clone())
            .filter(|s| !s.is_empty())
            .or_else(|| hm.map(|x| x.0.clone()).filter(|s| !s.is_empty()))
            .unwrap_or_default();
        let preview = hm.map(|x| x.1.clone()).unwrap_or_default();
        let mut model = String::new();
        if (cwd.is_empty() || title.is_empty())
            && let Ok(f) = fs::File::open(&jf)
        {
            for line in BufReader::new(f).lines().take(36).map_while(Result::ok) {
                let Ok(obj) = serde_json::from_str::<V>(&line) else {
                    continue;
                };
                if cwd.is_empty() {
                    if let Some(wd) = obj["attachment"]["snapshot"]["workingDirectory"].as_str() {
                        cwd = norm_win_path(wd);
                    } else if let Some(c) = obj["cwd"].as_str() {
                        cwd = norm_win_path(c);
                    }
                }
                if model.is_empty() && obj["attachment"]["type"] == "model" {
                    model = st(&obj["attachment"]["identity"], "modelId").to_owned();
                }
                if title.is_empty() && obj["type"] == "user" && !flag(&obj, "isMeta") {
                    let txt = extract_content_text(&obj["message"]["content"]);
                    if !txt.is_empty() && !txt.starts_with("<command-") {
                        title = txt;
                    }
                }
                if !cwd.is_empty() && !title.is_empty() {
                    break;
                }
            }
        }
        if title.is_empty() && preview.is_empty() {
            continue;
        }
        if cwd.to_lowercase().contains("\\scratch-workspaces\\") && dm.is_none() {
            continue;
        }
        let is_desktop = dm.is_some();
        let dm_ts = dm
            .map(|x| if x.2 > 1e12 { x.2 / 1000. } else { x.2 })
            .unwrap_or(0.);
        let (ts_str, ts_val) = fmt_unix(mtime.max(dm_ts));
        let pname = Path::new(&cwd)
            .file_name()
            .and_then(|s| s.to_str())
            .or_else(|| jf.parent().and_then(|p| p.file_name()).and_then(|s| s.to_str()))
            .unwrap_or("Claude")
            .to_owned();
        let fallback = format!("Claude {}", &sid[..sid.len().min(8)]);
        items.push(ExtItem {
            source: if is_desktop { "claude_app" } else { "claude_cli" }.into(),
            engine: "claude".into(),
            source_label: if is_desktop { "Claude App" } else { "Claude CLI" }.into(),
            external_id: sid,
            title: clean_prompt_title(if !title.is_empty() { &title } else { &preview }, &fallback),
            preview: clean_prompt_title(if !preview.is_empty() { &preview } else { &title }, ""),
            project_id: jf
                .parent()
                .and_then(|p| p.file_name())
                .and_then(|s| s.to_str())
                .unwrap_or("")
                .to_owned(),
            project_name: pname,
            workdir: cwd,
            extra_workdirs: vec![],
            updated_at: ts_str,
            updated_ts: ts_val,
            native_resumable: true,
            model,
            rollout_path: jf.to_string_lossy().to_string(),
        });
        if items.len() >= limit {
            break;
        }
    }
    items
}

fn scan_one_agy_db(
    db_path: &Path,
    source: &str,
    source_label: &str,
    native_resumable: bool,
    limit: usize,
) -> Vec<ExtItem> {
    let Some(conn) = open_ro(db_path) else {
        return vec![];
    };
    let mut fts_meta: HashMap<String, (String, String, i64)> = HashMap::new();
    let mut fts_first_user: HashMap<String, String> = HashMap::new();
    if let Ok(mut q) = conn.prepare("SELECT c0,c7,c10,c12 FROM conversations_fts_content WHERE c1=-1")
        && let Ok(rows) = q.query_map([], |r| {
            Ok((
                r.get::<_, String>(0).unwrap_or_default(),
                r.get::<_, i64>(1).unwrap_or(0),
                r.get::<_, String>(2).unwrap_or_default(),
                r.get::<_, String>(3).unwrap_or_default(),
            ))
        })
    {
        for (cid, arch, ftitle, fproj) in rows.flatten() {
            if !cid.is_empty() {
                fts_meta.insert(cid, (ftitle, fproj, arch));
            }
        }
    }
    if let Ok(mut q) = conn.prepare("SELECT c0,c13 FROM conversations_fts_content WHERE c1=0")
        && let Ok(rows) = q.query_map([], |r| {
            Ok((
                r.get::<_, String>(0).unwrap_or_default(),
                r.get::<_, String>(1).unwrap_or_default(),
            ))
        })
    {
        for (cid, u0) in rows.flatten() {
            if !cid.is_empty() && !u0.is_empty() {
                fts_first_user.insert(cid, u0.chars().take(1200).collect());
            }
        }
    }

    let mut items = Vec::new();
    let sql = "SELECT conversation_id,title,preview,step_count,last_modified_time,workspace_uris,project_id \
               FROM conversation_summaries \
               WHERE (parent_conversation_id='' OR parent_conversation_id IS NULL) AND step_count>0 \
               ORDER BY last_modified_time DESC LIMIT ?";
    if let Ok(mut q) = conn.prepare(sql)
        && let Ok(mut rs) = q.query([(limit * 2) as i64])
    {
        while let Ok(Some(r)) = rs.next() {
            let cid = r.get::<_, String>(0).unwrap_or_default().trim().to_owned();
            if cid.is_empty() {
                continue;
            }
            let (ftitle, fproj, archived) = fts_meta.get(&cid).cloned().unwrap_or_default();
            if archived != 0 {
                continue;
            }
            let raw_title = r.get::<_, String>(1).unwrap_or_default();
            let raw_prev = r.get::<_, String>(2).unwrap_or_default();
            let raw_lmt = r.get::<_, String>(4).unwrap_or_default();
            let raw_uris = r.get::<_, String>(5).unwrap_or_default();
            let pid = r.get::<_, String>(6).unwrap_or_default().trim().to_owned();
            let uris = decode_workspace_uris(&raw_uris);
            let workdir = uris.first().cloned().unwrap_or_default();
            let extra_dirs = if uris.len() > 1 {
                uris[1..].to_vec()
            } else {
                vec![]
            };
            let pname = if !fproj.trim().is_empty() && fproj.trim() != "CLI Project" {
                fproj.trim().to_owned()
            } else if !workdir.is_empty() {
                Path::new(&workdir)
                    .file_name()
                    .and_then(|s| s.to_str())
                    .unwrap_or(&workdir)
                    .to_owned()
            } else if matches!(pid.as_str(), "" | "outside-of-project" | "default-cli-project") {
                "Antigravity 独立对话".into()
            } else {
                pid.chars().take(12).collect()
            };
            let raw_t = if !raw_title.trim().is_empty() {
                raw_title.trim()
            } else {
                ftitle.trim()
            };
            let u0 = fts_first_user.get(&cid).map(String::as_str).unwrap_or("");
            let fb = format!("Antigravity {}", &cid[..cid.len().min(8)]);
            let title = if (raw_t.is_empty() || raw_t.starts_with("【项目主目录】")) && !u0.is_empty() {
                clean_prompt_title(u0, &clean_prompt_title(raw_t, &fb))
            } else {
                clean_prompt_title(
                    if !raw_t.is_empty() {
                        raw_t
                    } else if !raw_prev.is_empty() {
                        &raw_prev
                    } else {
                        u0
                    },
                    &fb,
                )
            };
            let preview = clean_prompt_title(
                if !raw_prev.is_empty() {
                    &raw_prev
                } else if !u0.is_empty() {
                    u0
                } else {
                    raw_t
                },
                "",
            );
            let (mut ts_str, mut ts_val) = parse_iso_ts(&raw_lmt);
            if ts_str.is_empty()
                && let Some(parent) = db_path.parent()
                && let Ok(md) = fs::metadata(parent.join("conversations").join(format!("{cid}.db")))
                && let Ok(mt) = md.modified()
                && let Ok(dur) = mt.duration_since(UNIX_EPOCH)
            {
                let (s, v) = fmt_unix(dur.as_secs_f64());
                ts_str = s;
                ts_val = v;
            }
            items.push(ExtItem {
                source: source.into(),
                engine: "antigravity".into(),
                source_label: source_label.into(),
                external_id: cid,
                title,
                preview,
                project_id: if matches!(pid.as_str(), "default-cli-project" | "outside-of-project") {
                    String::new()
                } else {
                    pid
                },
                project_name: pname,
                workdir,
                extra_workdirs: extra_dirs,
                updated_at: ts_str,
                updated_ts: ts_val,
                native_resumable,
                model: String::new(),
                rollout_path: String::new(),
            });
            if items.len() >= limit {
                break;
            }
        }
    }
    items
}

fn scan_antigravity(limit: usize) -> Vec<ExtItem> {
    let home = engines::home();
    let cli_root = home.join(".gemini/antigravity-cli");
    let app_root = home.join(".gemini/antigravity");
    let mut cli_ids = HashSet::new();
    if let Ok(rd) = fs::read_dir(cli_root.join("conversations")) {
        for ent in rd.flatten() {
            if ent.path().extension().is_some_and(|e| e == "db")
                && let Some(stem) = ent.path().file_stem().and_then(|s| s.to_str())
            {
                cli_ids.insert(stem.to_owned());
            }
        }
    }
    let mut merged = scan_one_agy_db(
        &cli_root.join("conversation_summaries.db"),
        "antigravity_cli",
        "Antigravity CLI",
        true,
        limit,
    );
    let seen: HashSet<String> = merged.iter().map(|x| x.external_id.clone()).collect();
    for mut it in scan_one_agy_db(
        &app_root.join("conversation_summaries.db"),
        "antigravity_app",
        "Antigravity App",
        false,
        limit,
    ) {
        if seen.contains(&it.external_id) {
            continue;
        }
        if cli_ids.contains(&it.external_id) {
            it.source = "antigravity_cli".into();
            it.source_label = "Antigravity CLI".into();
            it.native_resumable = true;
        }
        merged.push(it);
    }
    merged.sort_by(|a, b| {
        b.updated_ts
            .partial_cmp(&a.updated_ts)
            .unwrap_or(std::cmp::Ordering::Equal)
    });
    merged.truncate(limit);
    merged
}

struct ExtCache {
    at: Instant,
    items: Vec<ExtItem>,
}

static EXT_CACHE: OnceLock<Mutex<Option<ExtCache>>> = OnceLock::new();

fn cached_external(force_refresh: bool) -> Vec<ExtItem> {
    let lock = EXT_CACHE.get_or_init(|| Mutex::new(None));
    if !force_refresh
        && let Ok(guard) = lock.lock()
        && let Some(c) = guard.as_ref()
        && c.at.elapsed().as_secs() < 12
    {
        return c.items.clone();
    }
    let mut all = Vec::new();
    all.extend(scan_codex(90));
    all.extend(scan_antigravity(90));
    all.extend(scan_claude(90));
    all.sort_by(|a, b| {
        b.updated_ts
            .partial_cmp(&a.updated_ts)
            .unwrap_or(std::cmp::Ordering::Equal)
    });
    if let Ok(mut guard) = lock.lock() {
        *guard = Some(ExtCache {
            at: Instant::now(),
            items: all.clone(),
        });
    }
    all
}

pub fn external_list(engine: &str, q: &str, force_refresh: bool) -> V {
    let eng = engine.trim().to_lowercase();
    let ql = q.trim().to_lowercase();
    let items = cached_external(force_refresh);
    let mut groups: BTreeMap<String, (f64, V)> = BTreeMap::new();
    let mut total = 0usize;
    for it in items {
        if !eng.is_empty() && eng != "all" && it.engine != eng && it.source != eng {
            continue;
        }
        if !ql.is_empty() {
            let hay = format!(
                "{} {} {} {} {}",
                it.title, it.project_name, it.workdir, it.preview, it.source_label
            )
            .to_lowercase();
            if !hay.contains(&ql) {
                continue;
            }
        }
        let wk = norm_path_key(&it.workdir);
        let gkey = format!(
            "{}|{}",
            it.engine,
            if !wk.is_empty() {
                wk
            } else if !it.project_id.is_empty() {
                it.project_id.clone()
            } else {
                it.project_name.clone()
            }
        );
        let entry = groups.entry(gkey.clone()).or_insert_with(|| {
            (
                it.updated_ts,
                json!({
                    "key": gkey,
                    "engine": it.engine,
                    "project_id": it.project_id,
                    "name": if it.project_name.is_empty() { "未分组项目" } else { &it.project_name },
                    "workdir": it.workdir,
                    "extra_workdirs": it.extra_workdirs,
                    "conversations": [],
                }),
            )
        });
        if it.updated_ts > entry.0 {
            entry.0 = it.updated_ts;
        }
        entry.1["conversations"]
            .as_array_mut()
            .unwrap()
            .push(it.to_json());
        total += 1;
        if total >= 120 {
            break;
        }
    }
    let mut ordered: Vec<(f64, V)> = groups.into_values().collect();
    ordered.sort_by(|a, b| b.0.partial_cmp(&a.0).unwrap_or(std::cmp::Ordering::Equal));
    let projects: Vec<V> = ordered.into_iter().map(|(_, v)| v).collect();
    json!({"ok": true, "projects": projects, "total": total})
}

fn load_codex_transcript(sid: &str, rollout_hint: &str, limit: usize) -> Vec<(String, String, String)> {
    let mut rollout = (!rollout_hint.is_empty())
        .then(|| PathBuf::from(rollout_hint))
        .filter(|p| p.is_file());
    let ch = codex_home();
    if rollout.is_none()
        && let Some(conn) = open_ro(&ch.join("state_5.sqlite"))
        && let Ok(rp) = conn.query_row("SELECT rollout_path FROM threads WHERE id=?", [sid], |r| {
            r.get::<_, String>(0)
        })
    {
        let p = PathBuf::from(norm_win_path(&rp));
        if p.is_file() {
            rollout = Some(p);
        }
    }
    if rollout.is_none() {
        let mut all = vec![];
        list_jsonl(&ch.join("sessions"), 4, &mut all);
        rollout = all
            .into_iter()
            .find(|p| p.to_string_lossy().contains(sid));
    }
    let Some(path) = rollout else { return vec![] };
    let Ok(f) = fs::File::open(path) else {
        return vec![];
    };
    let mut msgs = Vec::new();
    for line in BufReader::new(f).lines().map_while(Result::ok) {
        let Ok(obj) = serde_json::from_str::<V>(&line) else {
            continue;
        };
        let p = &obj["payload"];
        if obj["type"] == "response_item" && p["type"] == "message" {
            let role = st(p, "role");
            if !matches!(role, "user" | "assistant") {
                continue;
            }
            let text = extract_content_text(&p["content"]);
            if text.is_empty() || (role == "user" && is_codex_system_injection(&text)) {
                continue;
            }
            let (ts, _) = parse_iso_ts(st(&obj, "timestamp"));
            let body = if role == "user" {
                clean_user_body(&text)
            } else {
                text
            };
            msgs.push((if role == "user" { "user" } else { "agent" }.into(), body, ts));
        }
    }
    if msgs.len() > limit {
        msgs.drain(..msgs.len() - limit);
    }
    msgs
}

fn load_claude_transcript(sid: &str, rollout_hint: &str, limit: usize) -> Vec<(String, String, String)> {
    let mut target = (!rollout_hint.is_empty())
        .then(|| PathBuf::from(rollout_hint))
        .filter(|p| p.is_file());
    if target.is_none() {
        let mut all = vec![];
        list_jsonl(&claude_home().join("projects"), 2, &mut all);
        target = all
            .into_iter()
            .find(|p| p.file_stem().and_then(|s| s.to_str()) == Some(sid));
    }
    let Some(path) = target else { return vec![] };
    let Ok(f) = fs::File::open(path) else {
        return vec![];
    };
    let mut msgs: Vec<(String, String, String)> = Vec::new();
    for line in BufReader::new(f).lines().map_while(Result::ok) {
        let Ok(obj) = serde_json::from_str::<V>(&line) else {
            continue;
        };
        let otype = st(&obj, "type");
        if !matches!(otype, "user" | "assistant") || flag(&obj, "isMeta") || flag(&obj, "isSidechain")
        {
            continue;
        }
        let msg = &obj["message"];
        if otype == "assistant"
            && st(msg, "model") == "<synthetic>"
            && !flag(&obj, "isApiErrorMessage")
        {
            continue;
        }
        let text = extract_content_text(&msg["content"]);
        if text.is_empty() {
            continue;
        }
        if otype == "assistant" && text.trim() == "No response requested." {
            continue;
        }
        if otype == "user"
            && (text.starts_with("<command-") || text.starts_with("<local-command-"))
        {
            continue;
        }
        let (ts, _) = parse_iso_ts(st(&obj, "timestamp"));
        let sender = if otype == "user" { "user" } else { "agent" };
        if sender == "agent"
            && let Some(last) = msgs.last_mut()
            && last.0 == "agent"
        {
            if last.1 != text {
                last.1 = format!("{}\n\n{text}", last.1);
                if !ts.is_empty() {
                    last.2 = ts;
                }
            }
            continue;
        }
        msgs.push((sender.into(), text, ts));
    }
    if msgs.len() > limit {
        msgs.drain(..msgs.len() - limit);
    }
    msgs
}

fn load_agy_transcript(sid: &str, prefer_cli: bool, limit: usize) -> Vec<(String, String, String)> {
    let home = engines::home();
    let roots = if prefer_cli {
        [
            home.join(".gemini/antigravity-cli"),
            home.join(".gemini/antigravity"),
        ]
    } else {
        [
            home.join(".gemini/antigravity"),
            home.join(".gemini/antigravity-cli"),
        ]
    };
    let mut msgs: Vec<(String, String, String)> = Vec::new();
    for root in &roots {
        for fname in ["transcript_full.jsonl", "transcript.jsonl"] {
            let p = root
                .join("brain")
                .join(sid)
                .join(".system_generated/logs")
                .join(fname);
            if let Ok(f) = fs::File::open(&p) {
                for line in BufReader::new(f).lines().map_while(Result::ok) {
                    let Ok(obj) = serde_json::from_str::<V>(&line) else {
                        continue;
                    };
                    let (ts, _) = parse_iso_ts(st(&obj, "created_at"));
                    match st(&obj, "type") {
                        "USER_INPUT" if st(&obj, "source") == "USER_EXPLICIT" => {
                            let txt = clean_user_body(st(&obj, "content"));
                            if !txt.is_empty() {
                                msgs.push(("user".into(), txt, ts));
                            }
                        }
                        "PLANNER_RESPONSE" => {
                            let txt = st(&obj, "content").trim().to_owned();
                            if !txt.is_empty() {
                                if let Some(last) = msgs.last_mut()
                                    && last.0 == "agent"
                                {
                                    last.1 = format!("{}\n\n{txt}", last.1);
                                    if !ts.is_empty() {
                                        last.2 = ts;
                                    }
                                } else {
                                    msgs.push(("agent".into(), txt, ts));
                                }
                            }
                        }
                        _ => {}
                    }
                }
                if !msgs.is_empty() {
                    if msgs.len() > limit {
                        msgs.drain(..msgs.len() - limit);
                    }
                    return msgs;
                }
            }
        }
    }
    // FTS fallback
    for root in &roots {
        if let Some(conn) = open_ro(&root.join("conversation_summaries.db"))
            && let Ok(mut q) = conn.prepare(
                "SELECT c13,c14 FROM conversations_fts_content WHERE c0=? AND c1>=0 ORDER BY c1 ASC",
            )
            && let Ok(rows) = q.query_map([sid], |r| {
                Ok((
                    r.get::<_, String>(0).unwrap_or_default(),
                    r.get::<_, String>(1).unwrap_or_default(),
                ))
            })
        {
            for (u, a) in rows.flatten() {
                let uc = clean_user_body(&u);
                if !uc.is_empty() {
                    msgs.push(("user".into(), uc, String::new()));
                }
                let ac = a.trim().to_owned();
                if !ac.is_empty() {
                    msgs.push(("agent".into(), ac, String::new()));
                }
            }
            if !msgs.is_empty() {
                break;
            }
        }
    }
    if msgs.len() > limit {
        msgs.drain(..msgs.len() - limit);
    }
    msgs
}

pub fn import(db: &Db, item: &V) -> Result<String> {
    let sid = st(item, "external_id");
    ensure!(!sid.is_empty(), "缺少会话 ID");
    if let Ok(c) = db.one("SELECT id FROM conversations WHERE external_id=?", [sid]) {
        return Ok(st(&c, "id").into());
    }
    if let Ok(c) = db.one(
        "SELECT conversation_id AS id FROM conversation_sessions WHERE session_id=? LIMIT 1",
        [sid],
    ) {
        return Ok(st(&c, "id").into());
    }
    let found = cached_external(false)
        .into_iter()
        .find(|x| x.external_id == sid)
        .or_else(|| {
            cached_external(true)
                .into_iter()
                .find(|x| x.external_id == sid)
        });
    let engine = found
        .as_ref()
        .map(|x| x.engine.as_str())
        .unwrap_or_else(|| st(item, "engine"));
    let source = found
        .as_ref()
        .map(|x| x.source.as_str())
        .unwrap_or_else(|| st(item, "source"));
    let title = found
        .as_ref()
        .map(|x| x.title.as_str())
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| {
            let t = st(item, "title");
            if t.is_empty() { "外部对话" } else { t }
        });
    let workdir_raw = found
        .as_ref()
        .map(|x| x.workdir.as_str())
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| st(item, "workdir"));
    let rollout = found
        .as_ref()
        .map(|x| x.rollout_path.as_str())
        .unwrap_or("");
    let native_resumable = found
        .as_ref()
        .map(|x| x.native_resumable)
        .unwrap_or(flag(item, "native_resumable"));

    let history = match engine {
        "codex" => load_codex_transcript(sid, rollout, 120),
        "claude" => load_claude_transcript(sid, rollout, 120),
        "antigravity" => load_agy_transcript(sid, source == "antigravity_cli", 120),
        _ => bail!("暂不支持导入该引擎的历史对话"),
    };

    let work_path = if !workdir_raw.is_empty() && Path::new(workdir_raw).is_dir() {
        PathBuf::from(workdir_raw)
    } else {
        let fb = PathBuf::from(st(&db.cfg, "default_workdir"));
        let dir = if fb.is_dir() {
            fb
        } else {
            db.home.join("workspaces/general")
        };
        fs::create_dir_all(&dir)?;
        dir
    };
    let pname = found
        .as_ref()
        .map(|x| x.project_name.as_str())
        .filter(|s| !s.is_empty())
        .or_else(|| work_path.file_name().and_then(|s| s.to_str()))
        .unwrap_or("外部会话");
    let pid = db.project(&work_path, pname)?;
    if let Some(ref f) = found
        && !f.extra_workdirs.is_empty()
    {
        let p = db.one("SELECT extra_workdirs FROM projects WHERE id=?", [&pid])?;
        let mut cur = array(&p, "extra_workdirs");
        for d in &f.extra_workdirs {
            if Path::new(d).is_dir() && !cur.iter().any(|x| norm_path_key(x) == norm_path_key(d)) {
                cur.push(d.clone());
            }
        }
        let _ = db.conn.execute(
            "UPDATE projects SET extra_workdirs=? WHERE id=?",
            params![json!(cur).to_string(), pid],
        );
    }
    let emp = db.one("SELECT * FROM employees WHERE engine=? LIMIT 1", [engine])?;
    let user = json!({"id": "user", "name": db.cfg["user_name"], "engine": ""});
    let sys = json!({"id": "system", "name": "系统", "engine": ""});
    let cid = db.chat(&pid, title)?;
    db.conn.execute(
        "UPDATE conversations SET bound_employee_id=?,last_employee_id=?,external_source=?,external_id=? WHERE id=?",
        params![st(&emp, "id"), st(&emp, "id"), source, sid, cid],
    )?;
    let mode_hint = if native_resumable {
        "原生会话已绑定，可直接继续对话"
    } else {
        "已导入历史记录，发送消息将携带上下文续聊"
    };
    let _ = db.add(
        &cid,
        "system",
        &sys,
        &format!("已导入 {} 对话 · {mode_hint}", found.as_ref().map(|x| x.source_label.as_str()).unwrap_or(source)),
        &json!([]),
        "done",
    );
    let mut last = String::new();
    for (role, text, ts) in &history {
        let (author, kind) = if role == "user" {
            (&user, "user")
        } else {
            (&emp, "agent")
        };
        last = db.add_with_meta(&cid, kind, author, text, &json!([]), "done", "", ts)?;
    }
    if native_resumable {
        db.set_session(&cid, st(&emp, "id"), sid, &last)?;
    }
    Ok(cid)
}

pub fn detect_project_bindings(workdir: &str) -> V {
    let target = norm_path_key(workdir);
    if target.is_empty() {
        return json!({});
    }
    let mut map = serde_json::Map::new();
    let (_, proj_by_root, _, _) = load_codex_maps();
    if let Some(pid) = proj_by_root.get(&target) {
        map.insert("codex".into(), json!(pid));
    }
    let app_db = engines::home().join(".gemini/antigravity/conversation_summaries.db");
    if let Some(conn) = open_ro(&app_db)
        && let Ok(mut q) = conn.prepare(
            "SELECT project_id,workspace_uris FROM conversation_summaries \
             WHERE project_id<>'' AND project_id NOT IN ('default-cli-project','outside-of-project') \
             AND workspace_uris<>'' ORDER BY last_modified_time DESC LIMIT 300",
        )
        && let Ok(rows) = q.query_map([], |r| {
            Ok((
                r.get::<_, String>(0).unwrap_or_default(),
                r.get::<_, String>(1).unwrap_or_default(),
            ))
        })
    {
        for (pid, uris) in rows.flatten() {
            if decode_workspace_uris(&uris)
                .iter()
                .any(|u| norm_path_key(u) == target)
            {
                map.insert("antigravity".into(), json!(pid));
                break;
            }
        }
    }
    V::Object(map)
}

// =========================================================================
// Structured Quota Query (Codex live + local rollout fallback, AGY TSV)
// =========================================================================

fn reset_label_ts(ts: i64) -> String {
    if ts <= 0 {
        return String::new();
    }
    chrono::DateTime::from_timestamp(ts, 0)
        .map(|dt| {
            dt.with_timezone(&chrono::Local)
                .format("%m-%d %H:%M 重置")
                .to_string()
        })
        .unwrap_or_default()
}

fn reset_label_iso(raw: &str) -> String {
    let s = raw.trim();
    if s.is_empty() {
        return String::new();
    }
    if let Ok(dt) = chrono::DateTime::parse_from_rfc3339(s) {
        return dt
            .with_timezone(&chrono::Local)
            .format("%m-%d %H:%M 重置")
            .to_string();
    }
    if let Ok(ts) = s.parse::<i64>() {
        return reset_label_ts(ts);
    }
    String::new()
}

fn format_pct(v: f64) -> String {
    let clamped = v.clamp(0., 100.);
    if (clamped - clamped.round()).abs() < 0.05 {
        format!("{}%", clamped.round() as i64)
    } else {
        format!("{clamped:.1}%")
    }
}

fn codex_rows(result: &V) -> (Vec<V>, String) {
    let mut rows = Vec::new();
    let mut plan_type = st(result, "planType")
        .if_empty_or(|| st(result, "plan_type"))
        .to_ascii_lowercase();
    let mut buckets: Vec<(String, &V)> = Vec::new();
    if let Some(map) = result["rateLimitsByLimitId"].as_object()
        && !map.is_empty()
    {
        for (k, b) in map {
            if b.is_object() {
                buckets.push((k.clone(), b));
            }
        }
    } else if result["rateLimits"].is_object() {
        buckets.push(("codex".into(), &result["rateLimits"]));
    }
    for (key, bucket) in buckets {
        if plan_type.is_empty() {
            let bp = st(bucket, "planType");
            let bp = if bp.is_empty() { st(bucket, "plan_type") } else { bp };
            if !bp.is_empty() {
                plan_type = bp.to_ascii_lowercase();
            }
        }
        let group = {
            let ln = st(bucket, "limitName");
            if ln.is_empty() { key.as_str() } else { ln }
        };
        for (field, default) in [("primary", "主窗口"), ("secondary", "次窗口")] {
            let win = &bucket[field];
            let Some(used) = win["usedPercent"].as_f64() else {
                continue;
            };
            let mins = win["windowDurationMins"].as_i64().unwrap_or(0);
            let label = match mins {
                300 => "5 小时".to_owned(),
                10080 => "每周".to_owned(),
                m if m > 0 => format!("{m} 分钟"),
                _ => default.to_owned(),
            };
            let left = (100. - used).clamp(0., 100.);
            let reset = win["resetsAt"]
                .as_i64()
                .map(reset_label_ts)
                .or_else(|| win["resetsAt"].as_str().map(reset_label_iso))
                .unwrap_or_default();
            rows.push(json!({
                "group": group,
                "window": label,
                "remaining": format_pct(left),
                "percent": left,
                "reset": reset,
            }));
        }
    }
    (rows, plan_type)
}

trait StrFallback {
    fn if_empty_or<'a>(&'a self, f: impl FnOnce() -> &'a str) -> &'a str;
}
impl StrFallback for str {
    fn if_empty_or<'a>(&'a self, f: impl FnOnce() -> &'a str) -> &'a str {
        if self.is_empty() { f() } else { self }
    }
}

fn codex_rollout_snapshot() -> Option<V> {
    let mut files = vec![];
    list_jsonl(&codex_home().join("sessions"), 4, &mut files);
    files.sort_by_cached_key(|p| std::cmp::Reverse(p.metadata().and_then(|m| m.modified()).ok()));
    let mut best_ts = 0.0f64;
    let mut best_rows: Vec<V> = vec![];
    let mut best_plan = String::new();
    let mut best_label = String::new();
    for path in files.into_iter().take(12) {
        let Ok(mut f) = fs::File::open(&path) else {
            continue;
        };
        let len = f.metadata().map(|m| m.len()).unwrap_or(0);
        let offset = len.saturating_sub(512 * 1024);
        if offset > 0 {
            let _ = f.seek(SeekFrom::Start(offset));
        }
        let mut buf = String::new();
        let _ = f.read_to_string(&mut buf);
        for line in buf.lines().rev() {
            if !line.contains("\"rate_limits\"") {
                continue;
            }
            let Ok(ev) = serde_json::from_str::<V>(line) else {
                continue;
            };
            let payload = &ev["payload"];
            if ev["type"] != "event_msg" || payload["type"] != "token_count" {
                continue;
            }
            let lim = &payload["rate_limits"];
            if !lim.is_object() {
                continue;
            }
            let mut bucket = json!({
                "limitName": lim["limit_name"],
                "planType": lim["plan_type"],
            });
            for k in ["primary", "secondary"] {
                if lim[k].is_object() {
                    bucket[k] = json!({
                        "usedPercent": lim[k]["used_percent"],
                        "windowDurationMins": lim[k]["window_minutes"],
                        "resetsAt": lim[k]["resets_at"],
                    });
                }
            }
            let lid = if st(lim, "limit_id").is_empty() {
                "codex"
            } else {
                st(lim, "limit_id")
            };
            let (found, plan) = codex_rows(&json!({"rateLimitsByLimitId": { lid: bucket }}));
            if !found.is_empty() {
                let (ts_str, ts_val) = parse_iso_ts(st(&ev, "timestamp"));
                if ts_val >= best_ts {
                    best_ts = ts_val;
                    best_rows = found;
                    best_plan = plan;
                    best_label = if ts_str.len() >= 16 {
                        ts_str[5..16].to_owned()
                    } else {
                        ts_str
                    };
                }
                break;
            }
        }
    }
    if best_rows.is_empty() {
        return None;
    }
    Some(format_quota_report_ex(
        &format!("实时查询不可用 · 本机会话记录 · {best_label}"),
        best_rows,
        &best_plan,
    ))
}

pub fn short_window_tag(window: &str) -> String {
    let w = window.trim();
    if w.contains("5 小时") || w.to_ascii_lowercase().contains("5h") || w.to_ascii_lowercase().contains("five hour") {
        return "5h".into();
    }
    if w.contains("每周") || w.contains("周") || w.to_ascii_lowercase().contains("week") || w.to_ascii_lowercase().contains("7d") {
        return "7d".into();
    }
    if w.contains("每天") || w.contains("每日") || w.contains("日") || w.to_ascii_lowercase().contains("day") {
        return "日".into();
    }
    if w.contains("余额") {
        return "余".into();
    }
    if let Some(mins) = w.strip_suffix("分钟").and_then(|s| s.trim().parse::<i64>().ok()) {
        if mins >= 60 && mins % 60 == 0 {
            return format!("{}h", mins / 60);
        }
        return format!("{mins}m");
    }
    if w.contains("主窗口") {
        return "主".into();
    }
    if w.contains("次窗口") {
        return "次".into();
    }
    w.chars().take(2).collect()
}

fn format_quota_report_ex(source: &str, mut windows: Vec<V>, plan_type: &str) -> V {
    let mut lines = vec![source.to_owned()];
    let mut min_pct: Option<f64> = None;
    let mut min_label = String::new();
    let mut min_tag = String::new();
    let mut min_group = String::new();
    let mut pct_5h: Option<f64> = None;
    let mut pct_7d: Option<f64> = None;
    for w in &mut windows {
        let win_name = st(w, "window").to_owned();
        let tag = short_window_tag(&win_name);
        w["short_tag"] = json!(tag);
        let reset = st(w, "reset");
        let suffix = if reset.is_empty() {
            String::new()
        } else {
            format!(" · {reset}")
        };
        lines.push(format!(
            "{} · {}剩余 {}{}",
            st(w, "group"),
            st(w, "window"),
            st(w, "remaining"),
            suffix
        ));
        if let Some(p) = w["percent"].as_f64() {
            let clamped = p.clamp(0., 100.);
            if tag == "5h" && pct_5h.is_none_or(|c| clamped < c) {
                pct_5h = Some(clamped);
            }
            if tag == "7d" && pct_7d.is_none_or(|c| clamped < c) {
                pct_7d = Some(clamped);
            }
            if min_pct.is_none_or(|cur| clamped < cur) {
                min_pct = Some(clamped);
                min_label = st(w, "window").to_owned();
                min_tag = tag;
                min_group = st(w, "group").to_owned();
            }
        }
    }
    let now_ts = chrono::Utc::now().timestamp();
    let fetched_time = chrono::Local::now().format("%H:%M").to_string();
    json!({
        "ok": true,
        "kind": "quota",
        "plan_type": plan_type,
        "source": source,
        "windows": windows,
        "pct_5h": pct_5h.map(|p| p.round() as i64),
        "pct_7d": pct_7d.map(|p| p.round() as i64),
        "min_percent": min_pct.map(|p| p.round() as i64),
        "min_label": min_label,
        "min_tag": min_tag,
        "min_group": min_group,
        "fetched_at": now_ts,
        "fetched_time": fetched_time,
        "text": lines.join("\n"),
    })
}

pub fn read_deepseek_api_key(cfg: &V) -> Option<String> {
    let from_cfg = st(&cfg["engines"]["deepseek"], "api_key").trim();
    if !from_cfg.is_empty() {
        return Some(from_cfg.to_owned());
    }
    let cred = dsh_home().join(".credentials.yaml");
    if let Ok(raw) = fs::read_to_string(&cred) {
        for line in raw.lines() {
            let t = line.trim();
            if let Some(rest) = t.strip_prefix("DEEPSEEK_API_KEY:") {
                let val = rest.trim().trim_matches('"').trim_matches('\'').trim();
                if !val.is_empty() {
                    return Some(val.to_owned());
                }
            }
        }
    }
    env::var("DEEPSEEK_API_KEY")
        .ok()
        .map(|s| s.trim().to_owned())
        .filter(|s| !s.is_empty())
}

fn currency_symbol(code: &str) -> &'static str {
    match code.to_ascii_uppercase().as_str() {
        "CNY" | "RMB" => "¥",
        "USD" => "$",
        "EUR" => "€",
        _ => "",
    }
}

fn format_compact_balance(sym: &str, amount: f64) -> String {
    if amount >= 1000. {
        format!("{sym}{:.0}", amount)
    } else if amount >= 100. {
        format!("{sym}{:.1}", amount)
    } else {
        format!("{sym}{:.2}", amount)
    }
}

pub fn deepseek_balance_live(cfg: &V) -> Result<V> {
    use rustls::{ClientConnection, StreamOwned};
    use rustls_pki_types::ServerName;
    use std::net::{TcpStream, ToSocketAddrs};

    let key = read_deepseek_api_key(cfg)
        .context("未找到 DeepSeek API Key（请确认 ~/.dsh/.credentials.yaml 或环境变量 DEEPSEEK_API_KEY）")?;
    let timeout = Duration::from_secs(12);
    let addr = ("api.deepseek.com", 443)
        .to_socket_addrs()
        .context("无法解析 api.deepseek.com")?
        .find(std::net::SocketAddr::is_ipv4)
        .or_else(|| ("api.deepseek.com", 443).to_socket_addrs().ok()?.next())
        .context("无法解析 api.deepseek.com 地址")?;
    let tcp = TcpStream::connect_timeout(&addr, timeout).context("连接 DeepSeek API 超时")?;
    let _ = tcp.set_read_timeout(Some(timeout));
    let _ = tcp.set_write_timeout(Some(timeout));
    let sni = ServerName::try_from("api.deepseek.com".to_owned())
        .map_err(|_| anyhow::anyhow!("TLS SNI 无效"))?;
    let conn = ClientConnection::new(crate::tunnel::tls_config(), sni)
        .context("建立 DeepSeek TLS 连接失败")?;
    let mut tls = StreamOwned::new(conn, tcp);
    let req = format!(
        "GET /user/balance HTTP/1.1\r\nHost: api.deepseek.com\r\nAuthorization: Bearer {key}\r\nAccept: application/json\r\nUser-Agent: AITeamWorkbench/1.0\r\nConnection: close\r\n\r\n"
    );
    tls.write_all(req.as_bytes()).context("发送余额查询请求失败")?;
    let _ = tls.flush();
    let mut raw = Vec::new();
    let _ = tls.take(65536).read_to_end(&mut raw);
    let text = String::from_utf8_lossy(&raw);
    let (head, body) = text
        .split_once("\r\n\r\n")
        .context("DeepSeek API 返回格式异常")?;
    let status_line = head.lines().next().unwrap_or("");
    if !status_line.contains(" 200 ") {
        if status_line.contains(" 401 ") || status_line.contains(" 403 ") {
            bail!("DeepSeek API Key 鉴权失败（{status_line}）");
        }
        bail!("DeepSeek 余额查询失败：{status_line}");
    }
    let json_str = body
        .find('{')
        .and_then(|s| body.rfind('}').map(|e| &body[s..=e]))
        .unwrap_or(body);
    let parsed: V = serde_json::from_str(json_str).context("解析 DeepSeek 余额 JSON 失败")?;
    let is_avail = parsed["is_available"].as_bool().unwrap_or(true);
    let infos = parsed["balance_infos"].as_array().cloned().unwrap_or_default();
    ensure!(!infos.is_empty(), "DeepSeek 未返回余额明细");

    let mut windows = Vec::new();
    let mut lines = vec![format!(
        "DeepSeek 官方 API · {}",
        chrono::Local::now().format("%H:%M:%S")
    )];
    let mut primary_amount = 0.0f64;
    let mut primary_currency = String::new();
    let mut primary_label = String::new();
    let mut primary_short = String::new();

    for (idx, info) in infos.iter().enumerate() {
        let cur = st(info, "currency");
        let sym = currency_symbol(cur);
        let total = st(info, "total_balance").parse::<f64>().unwrap_or(0.0);
        let topped = st(info, "topped_up_balance").parse::<f64>().unwrap_or(0.0);
        let granted = st(info, "granted_balance").parse::<f64>().unwrap_or(0.0);
        let full_lbl = format!("{sym}{total:.2}");
        let short_lbl = format_compact_balance(sym, total);
        let detail = format!("充值 {sym}{topped:.2} · 赠送 {sym}{granted:.2}");
        let status_txt = if is_avail { "API 状态：可用" } else { "API 状态：余额不足/不可用" };
        if idx == 0 || cur.eq_ignore_ascii_case("CNY") {
            primary_amount = total;
            primary_currency = cur.to_owned();
            primary_label = full_lbl.clone();
            primary_short = short_lbl;
        }
        lines.push(format!("{cur} 总余额 {full_lbl}（{detail}）"));
        windows.push(json!({
            "group": format!("DeepSeek API ({cur})"),
            "window": "账户总余额",
            "short_tag": "余额",
            "remaining": full_lbl,
            "detail": detail,
            "amount": total,
            "topped_up": topped,
            "granted": granted,
            "currency": cur,
            "is_balance": true,
            "is_available": is_avail,
            "reset": status_txt,
        }));
    }

    let now_ts = chrono::Utc::now().timestamp();
    let fetched_time = chrono::Local::now().format("%H:%M").to_string();
    Ok(json!({
        "ok": true,
        "kind": "balance",
        "is_available": is_avail,
        "currency": primary_currency,
        "total_balance": primary_amount,
        "balance_label": primary_label,
        "balance_short": primary_short,
        "source": format!("DeepSeek 官方 API · {}", chrono::Local::now().format("%H:%M:%S")),
        "windows": windows,
        "fetched_at": now_ts,
        "fetched_time": fetched_time,
        "text": lines.join("\n"),
    }))
}

pub fn load_quota_cache(home: &Path) -> V {
    fs::read(home.join("quota_cache.json"))
        .ok()
        .and_then(|b| serde_json::from_slice(&b).ok())
        .filter(V::is_object)
        .unwrap_or_else(|| json!({}))
}

pub fn save_quota_cache(home: &Path, cache: &V) {
    let _ = fs::write(home.join("quota_cache.json"), cache.to_string());
}

/// Sanitize and validate a candidate native CLI session title (rejecting raw prompt dumps).
pub fn sanitize_native_title(raw: &str) -> Option<String> {
    let s = raw.split_whitespace().collect::<Vec<_>>().join(" ");
    let t = s.trim();
    if t.is_empty() {
        return None;
    }
    for bad in [
        "【项目名称】",
        "【项目主目录】",
        "【工作文件约定】",
        "【近期对话】",
        "【新增对话】",
        "# Files mentioned",
        "<USER_REQUEST>",
        "日常协作对话",
        "新对话",
        "New conversation",
        "Untitled",
    ] {
        if t.starts_with(bad) || t == bad {
            return None;
        }
    }
    let chars: Vec<char> = t.chars().collect();
    if chars.len() > 48 {
        let mut clipped: String = chars.into_iter().take(46).collect();
        clipped.push('…');
        Some(clipped)
    } else {
        Some(t.to_owned())
    }
}

/// Look up the native AI-generated session title produced by Codex, Antigravity, Claude, or DeepSeek Harness.
pub fn lookup_native_session_title(engine: &str, session_id: &str) -> Option<String> {
    let sid = session_id.trim();
    if sid.is_empty() {
        return None;
    }
    match engine {
        "antigravity" => {
            let h = engines::home();
            for db_path in [
                h.join(".gemini/antigravity-cli/conversation_summaries.db"),
                h.join(".gemini/antigravity/conversation_summaries.db"),
            ] {
                if let Some(conn) = open_ro(&db_path)
                    && let Ok(title) = conn.query_row(
                        "SELECT title FROM conversation_summaries WHERE conversation_id=?",
                        [sid],
                        |r| r.get::<_, String>(0),
                    )
                    && let Some(clean) = sanitize_native_title(&title)
                {
                    return Some(clean);
                }
            }
            None
        }
        "claude" => {
            let mut files = vec![];
            list_jsonl(&claude_home().join("projects"), 2, &mut files);
            let target = files
                .into_iter()
                .find(|p| p.file_stem().and_then(|s| s.to_str()) == Some(sid))?;
            let f = fs::File::open(target).ok()?;
            let mut found = None;
            for line in BufReader::new(f).lines().map_while(Result::ok) {
                if !line.contains("title") && !line.contains("summary") {
                    continue;
                }
                let Ok(obj) = serde_json::from_str::<V>(&line) else {
                    continue;
                };
                let cand = match st(&obj, "type") {
                    "custom-title" => st(&obj, "customTitle"),
                    "ai-title" => {
                        let a = st(&obj, "aiTitle");
                        if a.is_empty() { st(&obj, "title") } else { a }
                    }
                    "summary" => st(&obj, "summary"),
                    _ => "",
                };
                if let Some(clean) = sanitize_native_title(cand) {
                    found = Some(clean);
                }
            }
            found
        }
        "codex" => {
            let (_, _, _, titles) = load_codex_maps();
            if let Some(t) = titles.get(sid).and_then(|s| sanitize_native_title(s)) {
                return Some(t);
            }
            if let Some(conn) = open_ro(&codex_home().join("state_5.sqlite")) {
                if let Ok(name) = conn.query_row(
                    "SELECT name FROM threads WHERE id=? AND name IS NOT NULL AND name<>''",
                    [sid],
                    |r| r.get::<_, String>(0),
                ) && let Some(clean) = sanitize_native_title(&name)
                {
                    return Some(clean);
                }
                if let Ok(title) = conn.query_row(
                    "SELECT title FROM threads WHERE id=? AND title IS NOT NULL AND title<>''",
                    [sid],
                    |r| r.get::<_, String>(0),
                ) && title.chars().count() <= 48
                    && !title.contains('\n')
                    && let Some(clean) = sanitize_native_title(&title)
                {
                    return Some(clean);
                }
            }
            None
        }
        "deepseek" => {
            let dir = dsh_home().join("storages/session_projcache/sessions");
            let direct = dir.join(format!("session-{sid}.json"));
            let path = if direct.is_file() {
                Some(direct)
            } else {
                fs::read_dir(&dir).ok().and_then(|rd| {
                    rd.flatten()
                        .map(|e| e.path())
                        .find(|p| p.file_name().and_then(|s| s.to_str()).is_some_and(|n| n.contains(sid)))
                })
            }?;
            let bytes = fs::read(path).ok()?;
            let v = serde_json::from_slice::<V>(&bytes).ok()?;
            let raw = v["record"]["rows"]["title"]["val"].as_str()?;
            sanitize_native_title(raw)
        }
        _ => None,
    }
}

pub fn quota(engine: &str, cfg: &V) -> Result<V> {
    if engine == "deepseek" {
        return deepseek_balance_live(cfg);
    }
    ensure!(
        matches!(engine, "codex" | "antigravity"),
        "该员工暂不支持额度查询"
    );
    let live = quota_live(engine, cfg);
    match live {
        Ok(v) => Ok(v),
        Err(err) => {
            if engine == "codex"
                && let Some(snap) = codex_rollout_snapshot()
            {
                return Ok(snap);
            }
            Err(err)
        }
    }
}

fn quota_live(engine: &str, cfg: &V) -> Result<V> {
    let mut c = engines::cli(engine, cfg)?;
    if engine == "codex" {
        c.args(["app-server", "--stdio"]);
    } else {
        c.args(["usage", "--json"]);
    }
    let mut child = c
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()?;
    let mut w = child.stdin.take().unwrap();
    let out = child.stdout.take().unwrap();
    let err_pipe = child.stderr.take().unwrap();
    let (err_tx, err_rx) = std::sync::mpsc::channel();
    thread::spawn(move || {
        let mut s = String::new();
        let _ = BufReader::new(err_pipe).read_to_string(&mut s);
        let _ = err_tx.send(s);
    });
    let (tx, rx) = std::sync::mpsc::channel();
    let codex = engine == "codex";
    thread::spawn(move || {
        let run = || -> Result<(Vec<V>, String)> {
            let lines = BufReader::new(out).lines();
            if !codex {
                let raw = lines.map_while(Result::ok).collect::<Vec<_>>().join("\n");
                let v: V = serde_json::from_str(&raw)
                    .context("请确认 agy 版本 ≥ 1.5.22 并已使用订阅账号登录")?;
                ensure!(
                    st(&v, "status") == "SUCCESS",
                    "{}",
                    st(&v, "response").chars().take(240).collect::<String>()
                );
                let mut rows = Vec::new();
                for line in st(&v, "response").lines() {
                    let fields: Vec<&str> = line.split('\t').collect();
                    if fields.len() == 4 {
                        let group = fields[0].trim();
                        let label = match fields[1].trim() {
                            "Weekly Limit Remaining" => "每周",
                            "Five Hour Limit Remaining" => "5 小时",
                            other => other,
                        };
                        let left = fields[2].trim();
                        let pct = left
                            .strip_suffix('%')
                            .and_then(|n| n.trim().parse::<f64>().ok())
                            .map(|n| n.clamp(0., 100.));
                        let reset = reset_label_iso(fields[3]);
                        rows.push(json!({
                            "group": group,
                            "window": label,
                            "remaining": left,
                            "percent": pct,
                            "reset": reset,
                        }));
                    }
                }
                ensure!(!rows.is_empty(), "Antigravity 未返回额度窗口");
                return Ok((rows, String::new()));
            }
            writeln!(
                w,
                "{}",
                json!({"jsonrpc":"2.0","method":"initialize","id":1,"params":{"clientInfo":{"name":"ai_team_native","version":"1.0"}}})
            )?;
            let _ = w.flush();
            for line in lines.map_while(Result::ok) {
                let Ok(v) = serde_json::from_str::<V>(&line) else {
                    continue;
                };
                if v.get("method").is_some() {
                    continue;
                }
                if !v["error"].is_null() {
                    bail!(
                        "{}",
                        st(&v["error"], "message")
                            .chars()
                            .take(240)
                            .collect::<String>()
                    );
                }
                if v["id"] == 1 {
                    writeln!(w, "{}", json!({"jsonrpc":"2.0","method":"initialized"}))?;
                    writeln!(
                        w,
                        "{}",
                        json!({"jsonrpc":"2.0","id":2,"method":"account/rateLimits/read","params":{}})
                    )?;
                    let _ = w.flush();
                } else if v["id"] == 2 {
                    let (rows, plan) = codex_rows(&v["result"]);
                    ensure!(!rows.is_empty(), "当前账号未返回额度窗口");
                    return Ok((rows, plan));
                }
            }
            bail!("未收到 Codex 额度信息")
        };
        let _ = tx.send(run());
    });
    let result = rx.recv_timeout(Duration::from_secs(30));
    #[cfg(windows)]
    if child.try_wait().ok().flatten().is_none() {
        let _ = engines::cmd("taskkill.exe")
            .args(["/PID", &child.id().to_string(), "/T", "/F"])
            .output();
    }
    let _ = child.kill();
    let _ = child.wait();
    let stderr = err_rx.recv_timeout(Duration::from_millis(200)).unwrap_or_default();
    match result {
        Ok(Ok((rows, plan))) => Ok(format_quota_report_ex(
            &format!("实时额度 · {}", chrono::Local::now().format("%H:%M:%S")),
            rows,
            &plan,
        )),
        Ok(Err(e)) => {
            if stderr.contains("os error 5") || stderr.contains("Permission denied") {
                bail!("Codex 无法访问本机配置目录，请检查读写权限");
            }
            Err(e)
        }
        Err(_) => bail!("额度查询超时，请检查代理或稍后重试"),
    }
}

pub fn query(key: &str, input: V, cfg: &V, home: &Path) -> Result<V> {
    match key {
        "external" => {
            let (eng, q, refresh) = if input.is_object() {
                (
                    st(&input, "engine"),
                    st(&input, "q"),
                    flag(&input, "refresh"),
                )
            } else {
                ("all", input.as_str().unwrap_or(""), false)
            };
            Ok(external_list(eng, q, refresh))
        }
        "quota" => quota(input.as_str().unwrap_or(""), cfg),
        "detect" => Ok(detect_all_engines(cfg)),
        _ if key.starts_with("formula:") => crate::math::render(input.as_str().unwrap_or(""), home),
        _ => bail!("未知查询"),
    }
}

// =========================================================================
// Rich Link Extraction & Avatar Encoding
// =========================================================================

fn percent_decode_utf8(input: &str) -> String {
    if !input.contains('%') {
        return input.to_owned();
    }
    let bytes = input.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut i = 0;
    let hex = |b: u8| -> Option<u8> {
        match b {
            b'0'..=b'9' => Some(b - b'0'),
            b'a'..=b'f' => Some(b - b'a' + 10),
            b'A'..=b'F' => Some(b - b'A' + 10),
            _ => None,
        }
    };
    while i < bytes.len() {
        if bytes[i] == b'%'
            && i + 2 < bytes.len()
            && let (Some(hi), Some(lo)) = (hex(bytes[i + 1]), hex(bytes[i + 2]))
        {
            out.push((hi << 4) | lo);
            i += 3;
            continue;
        }
        out.push(bytes[i]);
        i += 1;
    }
    String::from_utf8(out).unwrap_or_else(|_| input.to_owned())
}

pub fn clean_link_path(raw: &str) -> String {
    let mut s = raw
        .trim()
        .trim_matches(|c| matches!(c, '<' | '>' | '"' | '\''))
        .to_owned();
    static LINE_RE: OnceLock<Regex> = OnceLock::new();
    let lre = LINE_RE.get_or_init(|| Regex::new(r"(?:#L\d+(?:-L?\d+)?|:\d+(?::\d+)?)$").unwrap());
    s = lre.replace(&s, "").trim().to_owned();
    if s.to_lowercase().starts_with("file://")
        && let Ok(u) = url::Url::parse(&s)
        && let Ok(p) = u.to_file_path()
    {
        s = p.to_string_lossy().to_string();
    }
    s = lre.replace(&s, "").trim().to_owned();
    if cfg!(windows) {
        let s_raw = s
            .strip_prefix(r"\\?\")
            .unwrap_or(&s)
            .replace('/', "\\");
        if s_raw.contains('%') && !Path::new(&s_raw).exists() {
            let decoded = percent_decode_utf8(&s_raw);
            if Path::new(&decoded).exists() || !s_raw.contains('%') {
                return decoded;
            }
            return decoded;
        }
        return s_raw;
    }
    if s.contains('%') && !Path::new(&s).exists() {
        return percent_decode_utf8(&s);
    }
    s
}

/// Normalize Windows backslash file paths inside Markdown links `[label](X:\...)` into
/// `file:///X:/...` URLs so CommonMark does not unescape `\.` / `\_` / `\-` in paths.
pub fn normalize_md_links(text: &str) -> String {
    if !text.contains("](") {
        return text.to_owned();
    }
    static WIN_LINK_RE: OnceLock<Regex> = OnceLock::new();
    let re = WIN_LINK_RE.get_or_init(|| {
        Regex::new(r"(\[[^\]\n]+\]\()([A-Za-z]:\\[^)\n]+)(\))").unwrap()
    });
    re.replace_all(text, |caps: &regex::Captures| {
        let raw = caps[2].trim().trim_matches(|c| matches!(c, '<' | '>' | '"' | '\''));
        let fwd = raw.replace('\\', "/").replace(' ', "%20");
        format!("{}file:///{}{}", &caps[1], fwd, &caps[3])
    })
    .into_owned()
}

pub fn rich(m: &mut V, p: &V) {
    if m["status"] != "done" && m["status"] != "stopped" {
        return;
    }
    let content = st(m, "content");
    let parts = crate::math::parts(content);
    static RE: OnceLock<Regex> = OnceLock::new();
    let re = RE.get_or_init(|| Regex::new(r"!?\[[^\]\n]*\]\(((?:[^()\n]|\([^()\n]*\))+)\)").unwrap());
    let mut roots = vec![PathBuf::from(st(p, "workdir"))];
    for ex in array(p, "extra_workdirs") {
        roots.push(PathBuf::from(ex));
    }
    let attach_keys: HashSet<String> = array(m, "attachments")
        .iter()
        .map(|a| norm_path_key(a))
        .collect();
    let mut links = vec![];
    let mut seen = attach_keys;
    for cap in re.captures_iter(content).take(16) {
        let raw = cap[1].trim();
        if raw.starts_with("http://") || raw.starts_with("https://") || raw.starts_with("mailto:") {
            continue;
        }
        let cleaned = clean_link_path(raw);
        if cleaned.is_empty() {
            continue;
        }
        let cand = PathBuf::from(&cleaned);
        let resolved = if cand.is_absolute() {
            cand.exists().then_some(cand)
        } else {
            roots
                .iter()
                .map(|r| r.join(&cand))
                .find(|full| full.exists())
        };
        if let Some(f) = resolved {
            let key = norm_path_key(&f.to_string_lossy());
            if seen.insert(key) {
                links.push(f);
            }
        }
    }
    m["links"] = json!(links);
    m["parts"] = json!(parts);
}

pub fn encode_avatar_data_uri(path: &Path) -> String {
    let Ok(bytes) = fs::read(path) else {
        return String::new();
    };
    if bytes.is_empty() || bytes.len() > 2 * 1024 * 1024 {
        return String::new();
    }
    let mime = match path
        .extension()
        .and_then(|e| e.to_str())
        .unwrap_or("")
        .to_lowercase()
        .as_str()
    {
        "jpg" | "jpeg" => "image/jpeg",
        "webp" => "image/webp",
        "gif" => "image/gif",
        _ => "image/png",
    };
    format!("data:{mime};base64,{}", STANDARD.encode(bytes))
}

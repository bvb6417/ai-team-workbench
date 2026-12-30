use crate::storage::*;
use anyhow::{Result, ensure};
use rusqlite::params;
use serde_json::{Value as V, json};
use std::path::Path;

pub fn normalize_remote_origin(raw: &str) -> Result<String> {
    let txt = raw.trim();
    if txt.is_empty() {
        return Ok(String::new());
    }
    let with_scheme = if txt.contains("://") {
        txt.to_owned()
    } else {
        format!("https://{txt}")
    };
    let u = url::Url::parse(&with_scheme)?;
    ensure!(
        matches!(u.scheme(), "https" | "http")
            && u.host().is_some()
            && u.username().is_empty()
            && u.password().is_none()
            && u.query().is_none()
            && u.fragment().is_none(),
        "请填写有效的远程地址（如 https://ai.example.com 或 http://100.x.y.z:18765）"
    );
    Ok(with_scheme.trim_end_matches('/').to_owned())
}

impl Db {
    pub fn editor_data(&self, p: &V) -> Result<V> {
        let mut form = json!({"project_config": p, "prefs": {}, "employee_config": {}});
        for k in [
            "user_name",
            "user_avatar_path",
            "proxy_url",
            "timeout_seconds",
            "remote_port",
            "remote_tunnel_mode",
            "remote_custom_url",
            "remote_ssh_target",
            "remote_ssh_key",
            "remote_ssh_remote_port",
        ] {
            form["prefs"][k] = self.cfg[k].clone();
        }
        for e in self.employees()? {
            let id = st(&e, "id");
            let eng = st(&e, "engine");
            let cfg = &self.cfg["engines"][eng];
            form["employee_config"][id] = json!({
                "name": e["name"],
                "role": e["role"],
                "engine": eng,
                "model": e["model"],
                "system_prompt": e["system_prompt"],
                "permission_mode": e["permission_mode"],
                "extra_args": e["extra_args"],
                "executable": cfg["executable"],
                "api_key": cfg["api_key"],
                "custom_template": cfg["custom_template"],
                "avatar_path": e["avatar_path"],
            });
        }
        Ok(form)
    }

    pub fn save_form(&mut self, d: &V, pid: &str) -> Result<bool> {
        let key = st(d, "arg");
        let name = st(d, "name").trim();
        match key {
            "settings" => {
                let mut next = self.cfg.clone();
                let url = normalize_remote_origin(st(d, "remote_custom_url"))?;
                next["remote_custom_url"] = json!(url);
                for k in [
                    "user_name",
                    "user_avatar_path",
                    "proxy_url",
                    "remote_ssh_target",
                    "remote_ssh_key",
                ] {
                    if d.get(k).is_some() {
                        next[k] = json!(st(d, k).trim().trim_matches('"'));
                    }
                }
                if let Some(mode) = d["remote_tunnel_mode"].as_str()
                    && matches!(mode, "auto" | "fixed" | "ssh")
                {
                    next["remote_tunnel_mode"] = json!(mode);
                }
                for (k, default) in [
                    ("timeout_seconds", 0u32),
                    ("remote_port", 18765u32),
                    ("remote_ssh_remote_port", 18765u32),
                ] {
                    if d.get(k).is_none() {
                        continue;
                    }
                    let x = st(d, k).trim();
                    let value = if x.is_empty() {
                        default
                    } else {
                        x.parse::<u32>()?
                    };
                    if k != "timeout_seconds" {
                        ensure!((1..=65535).contains(&value), "端口超出范围 (1-65535)");
                    }
                    next[k] = json!(value);
                }
                let av = st(&next, "user_avatar_path");
                ensure!(
                    av.is_empty() || Path::new(av).is_file(),
                    "用户头像文件不存在"
                );
                ensure!(!st(&next, "user_name").is_empty(), "昵称不能为空");
                self.cfg = next;
                self.save_cfg()?;
                Ok(false)
            }
            "new_project" => {
                let dir = st(d, "workdir").trim().trim_matches('"');
                let extras = array(d, "extra_workdirs");
                let _ = self.create_project_full(name, dir, &extras)?;
                Ok(false)
            }
            "new_employee" => {
                ensure!(!name.is_empty(), "员工名称不能为空");
                let exe = st(d, "executable").trim().trim_matches('"');
                let tmpl = st(d, "custom_template").trim();
                let eid = self.add_employee(name, st(d, "role"), exe, tmpl)?;
                if !st(d, "system_prompt").trim().is_empty() {
                    self.conn.execute(
                        "UPDATE employees SET system_prompt=? WHERE id=?",
                        params![st(d, "system_prompt").trim(), eid],
                    )?;
                }
                if !exe.is_empty() {
                    self.cfg["engines"]["custom"]["executable"] = json!(exe);
                    if !tmpl.is_empty() {
                        self.cfg["engines"]["custom"]["custom_template"] = json!(tmpl);
                    }
                    self.save_cfg()?;
                }
                Ok(false)
            }
            "project" => {
                let dir = st(d, "workdir").trim().trim_matches('"');
                ensure!(
                    !name.is_empty() && Path::new(dir).is_absolute() && Path::new(dir).is_dir(),
                    "请填写项目名称及有效的绝对路径"
                );
                let old = self.one("SELECT workdir FROM projects WHERE id=?", [pid])?;
                let workdir_changed = norm_path_key(st(&old, "workdir")) != norm_path_key(dir);
                let rounds = st(d, "max_relay_rounds")
                    .trim()
                    .parse::<u32>()
                    .unwrap_or(2)
                    .min(5);
                let desc = st(d, "description").trim();
                let bindings = crate::tools::detect_project_bindings(dir);
                self.conn.execute(
                    "UPDATE projects SET name=?,workdir=?,description=?,max_relay_rounds=?,external_bindings=?,updated_at=? WHERE id=?",
                    params![name, dir, desc, rounds, bindings.to_string(), now(), pid],
                )?;
                Ok(workdir_changed)
            }
            _ => {
                let e = self.one("SELECT engine FROM employees WHERE id=?", [key])?;
                let eng = st(&e, "engine").to_owned();
                let path = st(d, "executable").trim().trim_matches('"');
                let avatar = st(d, "avatar_path").trim().trim_matches('"');
                ensure!(!name.is_empty(), "员工名称不能为空");
                ensure!(
                    path.is_empty()
                        || (Path::new(path).is_absolute() && Path::new(path).is_file())
                        || (!path.contains(['\\', '/']) && !path.contains(char::is_whitespace)),
                    "CLI 路径无效（请填写真实绝对路径或 PATH 命令名）"
                );
                ensure!(
                    avatar.is_empty() || Path::new(avatar).is_file(),
                    "头像文件不存在"
                );
                let perm = st(d, "permission_mode").trim();
                let extra_args = st(d, "extra_args").trim();
                let tx = self.conn.unchecked_transaction()?;
                let mut next = self.cfg.clone();
                next["engines"][&eng]["executable"] = json!(path);
                if d.get("api_key").is_some() {
                    next["engines"][&eng]["api_key"] = json!(st(d, "api_key").trim());
                }
                if d.get("custom_template").is_some() {
                    next["engines"][&eng]["custom_template"] = json!(st(d, "custom_template").trim());
                }
                tx.execute(
                    "UPDATE employees SET name=?,role=?,system_prompt=?,model=?,permission_mode=?,extra_args=?,avatar_path=? WHERE id=?",
                    params![
                        name,
                        st(d, "role"),
                        st(d, "system_prompt"),
                        st(d, "model").trim(),
                        perm,
                        extra_args,
                        avatar,
                        key
                    ],
                )?;
                tx.execute(
                    "INSERT OR REPLACE INTO settings VALUES('app_settings',?)",
                    [next.to_string()],
                )?;
                tx.commit()?;
                self.cfg = next;
                Ok(false)
            }
        }
    }
}

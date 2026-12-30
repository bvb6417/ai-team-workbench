use super::*;
use std::time::{SystemTime, UNIX_EPOCH};

impl Desk {
    pub(super) fn key(&mut self, ev: &KeystrokeEvent, w: &mut Window, cx: &mut Context<Self>) {
        let k = &ev.keystroke;
        #[cfg(windows)]
        if native::win::composing() {
            if matches!(k.key.as_str(),"enter"|"delete"|"backspace"|"escape"|"tab"|"up"|"down"){cx.stop_propagation()}
            return;
        }
        if self.rename_modal.is_some() {
            if k.key == "escape" {
                self.rename_modal = None;
                cx.stop_propagation();
                cx.notify();
                return;
            }
            if k.key == "enter" {
                if let Some((is_proj, target_id, _)) = self.rename_modal.take() {
                    let val = self.field.read(cx).value().trim().to_owned();
                    if !val.is_empty() {
                        if is_proj {
                            send(json!({"op": "rename_project", "pid": target_id, "arg": val}));
                        } else {
                            send(json!({"op": "rename_conv", "target": target_id, "arg": val}));
                        }
                    }
                    cx.stop_propagation();
                    cx.notify();
                }
                return;
            }
            return;
        }
        if self.delete_modal.is_some() {
            if k.key == "escape" {
                self.delete_modal = None;
                cx.stop_propagation();
                cx.notify();
            }
            return;
        }
        if (self.link_popup.is_some()
            || self.text_popup.is_some()
            || self.nav_popup.is_some()
            || self.quick_emp.is_some()
            || self.new_chat_picker)
            && k.key == "escape"
        {
            self.link_popup = None;
            self.text_popup = None;
            self.nav_popup = None;
            self.quick_emp = None;
            self.new_chat_picker = false;
            cx.notify();
            cx.stop_propagation();
            return;
        }
        if self.about_modal {
            if k.key == "escape" {
                self.about_modal = false;
                cx.stop_propagation();
                cx.notify();
            }
            return;
        }
        if self.quota_modal.is_some() {
            if k.key == "escape" {
                self.quota_modal = None;
                cx.stop_propagation();
                cx.notify();
            }
            return;
        }
        if self.preview.is_some() {
            #[cfg(windows)]
            if k.key=="space" && let Some(player)=&self.player{player.toggle();cx.stop_propagation();cx.notify();}
            if k.key == "escape" {
                if self.preview_popup.take().is_some() {
                    cx.stop_propagation();
                    cx.notify();
                    return;
                }
                self.close_preview(w, cx);
                cx.stop_propagation();
                cx.notify();
            }
            return;
        }
        let ctrl = k.modifiers.control || k.modifiers.platform;
        if self.page != "chat" || self.editor.is_some() {
            return;
        }
        if ctrl && k.key == "n" {
            send(json!({"op": "new"}));
        } else if ctrl && k.key == "f" {
            self.sidebar = true;
            self.search_open = true;
            self.nav_search.update(cx, |s, cx| s.focus(w, cx));
        } else if k.key == "escape" && self.search_open && self.nav_search.focus_handle(cx).is_focused(w) {
            self.search_open = false;
            self.nav_search.update(cx, |s, cx| s.set_value("", w, cx));
        } else if ctrl
            && k.key == "v"
            && !self.nav_search.focus_handle(cx).is_focused(w)
            && !self.answer.focus_handle(cx).is_focused(w)
            && !self.field.focus_handle(cx).is_focused(w)
        {
            match native::paste(w, cx) {
                Ok(None) => return,
                Ok(Some(native::Payload::Files(paths))) => {
                    for path in paths {
                        self.add_attachment(path);
                    }
                }
                Ok(Some(native::Payload::Image(bytes, ext))) => {
                    let stamp = SystemTime::now()
                        .duration_since(UNIX_EPOCH)
                        .unwrap_or_default()
                        .as_nanos();
                    let dir = PathBuf::from(s(&self.model.info, "attachments"));
                    let _ = std::fs::create_dir_all(&dir);
                    let dest = dir.join(format!("paste-{stamp}.{ext}"));
                    match std::fs::write(&dest, bytes) {
                        Ok(()) => self.add_attachment(dest.to_string_lossy().to_string()),
                        Err(e) => self.notice = format!("保存粘贴图片失败：{e}"),
                    }
                }
                Err(e) => self.notice = e.to_string(),
            }
        } else if self.draft.focus_handle(cx).is_focused(w) {
            if self
                .draft
                .update(cx, |a, cx| a.marked_text_range(w, cx).is_some())
            {
                cx.stop_propagation();
                return;
            }
            // `@` Autocomplete keyboard navigation
            if self.mention_open {
                let cands = self.mention_candidates();
                if !cands.is_empty() {
                    match k.key.as_str() {
                        "up" => {
                            self.mention_idx = if self.mention_idx == 0 {
                                cands.len() - 1
                            } else {
                                self.mention_idx - 1
                            };
                            cx.stop_propagation();
                            cx.notify();
                            return;
                        }
                        "down" => {
                            self.mention_idx = (self.mention_idx + 1) % cands.len();
                            cx.stop_propagation();
                            cx.notify();
                            return;
                        }
                        "enter" | "tab" => {
                            let choice = cands[self.mention_idx.min(cands.len() - 1)].0.clone();
                            self.apply_mention_choice(&choice, w, cx);
                            cx.stop_propagation();
                            return;
                        }
                        "escape" => {
                            self.mention_open = false;
                            cx.stop_propagation();
                            cx.notify();
                            return;
                        }
                        _ => {}
                    }
                }
            }
            if k.key == "up" && self.draft.read(cx).value().is_empty() {
                // Recall last user message on Up arrow when composer is empty!
                let last_user = rows(&self.model.info, "ids")
                    .iter()
                    .rev()
                    .filter_map(Value::as_str)
                    .filter_map(|id| self.model.messages.get(id))
                    .find(|m| m["sender_type"] == "user")
                    .map(|m| s(m, "content"));
                if let Some(prev) = last_user
                    && !prev.is_empty()
                {
                    self.draft.update(cx, |a, cx| a.set_value(prev, w, cx));
                    cx.stop_propagation();
                    cx.notify();
                    return;
                }
            }
            if k.key == "enter" {
                if k.modifiers.shift || k.modifiers.alt {
                    self.draft.update(cx, |s, cx| s.insert("\n", w, cx));
                } else {
                    self.submit(cx);
                }
            } else {
                return;
            }
        } else {
            return;
        }
        cx.stop_propagation();
        cx.notify();
    }

    pub(super) fn save_drafts(&self, cx: &App) {
        let mut drafts = self.model.drafts.clone();
        let cid = s(&self.model.info, "id");
        if cid.is_empty() {
            return;
        }
        drafts.insert(
            cid.clone(),
            (
                self.draft.read(cx).value().to_string(),
                self.model.files.clone(),
            ),
        );
        drafts.retain(|_, (s, f)| !s.is_empty() || !f.is_empty());
        send(json!({"op": "drafts", "drafts": drafts, "cid": cid}));
    }
}

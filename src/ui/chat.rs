use super::*;
use gpui_component::text::TextView;

fn engine_short(eng: &str) -> &'static str {
    match eng {
        "antigravity" => "AGY",
        "codex" => "CDX",
        "claude" => "CLD",
        "deepseek" => "DS",
        "custom" => "CLI",
        _ => "",
    }
}

fn resolve_local_path(raw: &str, state: &Value) -> Option<PathBuf> {
    let clean = crate::tools::clean_link_path(raw);
    if clean.is_empty() {
        return None;
    }
    let cand = PathBuf::from(&clean);
    if cand.is_absolute() {
        return cand.exists().then_some(cand);
    }
    let dir = s(state, "directory");
    if !dir.is_empty() {
        let p = PathBuf::from(dir).join(&cand);
        if p.exists() {
            return Some(p);
        }
    }
    for root in rows(state, "extra").iter().filter_map(Value::as_str) {
        let p = PathBuf::from(root).join(&cand);
        if p.exists() {
            return Some(p);
        }
    }
    None
}

fn format_timeline_plain(steps: &[Value]) -> String {
    let mut out = Vec::new();
    for item in steps {
        if item["kind"] == "thinking" {
            let t = s(item, "text");
            if !t.trim().is_empty() {
                out.push(format!("【思考过程】\n{}", t.trim()));
            }
        } else {
            let title = if !s(item, "title").is_empty() {
                s(item, "title")
            } else {
                s(item, "name")
            };
            let detail = s(item, "detail");
            let output = s(item, "output");
            let mut block = format!("【步骤】{title}");
            if !detail.trim().is_empty() {
                block.push('\n');
                block.push_str(detail.trim());
            }
            if !output.trim().is_empty() {
                block.push_str("\n输出：\n");
                block.push_str(output.trim());
            }
            out.push(block);
        }
    }
    out.join("\n\n")
}

impl Desk {
    pub(super) fn chat(&self, _w: &mut Window, cx: &Context<Self>) -> AnyElement {
        let state = &self.model.info;
        let weak = cx.weak_entity();
        let dir_exists = state["dir_exists"].as_bool().unwrap_or(true);
        let dir_str = s(state, "directory");

        let has_older = state["older"].as_u64().unwrap_or(0) > 0;
        let thread_list = list(self.list.clone(), move |ix, w, cx| {
            weak.update(cx, |this, cx| this.message_row(ix, w, cx))
                .unwrap_or_else(|_| div().into_any_element())
        })
        .flex_1()
        .min_h_0()
        .w_full();

        let max_off = f32::from(self.list.max_offset_for_scrollbar().height);
        let cur_off = f32::from(self.list.scroll_px_offset_for_scrollbar().y);
        let scrolled_up = max_off > 120. && (max_off + cur_off) > 160.;
        let total_items = rows(state, "ids").len() + usize::from(has_older);

        let mut body = v_flex().size_full().min_h_0();
        if !dir_exists && !dir_str.is_empty() {
            body = body.child(
                h_flex()
                    .w_full()
                    .px_4()
                    .py_2()
                    .bg(rgb(0xfff0ef))
                    .gap_2()
                    .child(label(format!("工作目录不存在：{dir_str}"), 12., RED).flex_1())
                    .child(
                        cell("fix-dir")
                            .text_color(rgb(RED))
                            .child("去修改")
                            .on_click(cx.listener(|this, _, w, cx| this.edit("project", w, cx))),
                    ),
            );
        }

        let empty = rows(state, "ids").is_empty();
        let quick_overlay = self
            .quick_emp
            .as_ref()
            .map(|eid| self.quick_switcher(eid, cx));
        let mut viewport = div()
            .relative()
            .flex_1()
            .min_h_0()
            .w_full()
            .overflow_hidden()
            .flex();
        if empty {
            viewport = viewport.child(
                v_flex()
                    .flex_1()
                    .justify_center()
                    .items_center()
                    .gap_4()
                    .child(
                        h_flex().gap_3().children(
                            rows(state, "members")
                                .iter()
                                .filter(|e| yes(e, "enabled") && !yes(e, "muted"))
                                .map(|e| self.mention(e, true, cx)),
                        ),
                    )
                    .child(label("选择员工，开始对话", 15., SOFT)),
            );
        } else {
            viewport = viewport
                .child(thread_list)
                .vertical_scrollbar(&self.list)
                .when(scrolled_up && quick_overlay.is_none(), |d| {
                    d.child(
                        div().absolute().right_5().bottom_3().child(
                            cell("jump-bottom")
                                .bg(rgb(WHITE))
                                .border_1()
                                .border_color(rgb(LINE))
                                .shadow_md()
                                .text_color(rgb(GREEN))
                                .px_3()
                                .child(icon(I::ArrowDown, 14.))
                                .child("最新消息")
                                .on_click(cx.listener(move |this, _, _, cx| {
                                    this.list
                                        .scroll_to_reveal_item(total_items.saturating_sub(1));
                                    cx.notify();
                                })),
                        ),
                    )
                });
        }
        // Quick switcher floats cleanly OVER the bottom of the chat viewport (never pushes messages up!)
        if let Some(pop) = quick_overlay {
            viewport = viewport.child(
                div()
                    .absolute()
                    .left_5()
                    .right_5()
                    .bottom_2()
                    .child(pop),
            );
        }
        body = body.child(viewport);

        // Queue bar (shows target names & smart promote button)
        let queue_items = rows(state, "queue");
        if !queue_items.is_empty() {
            let mut qbox = v_flex().max_h(px(110.)).id("qbox").overflow_y_scrollbar();
            for item in queue_items {
                let id = s(item, "id");
                let targets: Vec<&str> = rows(item, "targets")
                    .iter()
                    .filter_map(Value::as_str)
                    .collect();
                let prefix = if targets.is_empty() {
                    "排队：".to_owned()
                } else {
                    format!("排队 ({})：", targets.join("、"))
                };
                qbox = qbox.child(
                    h_flex()
                        .px_4()
                        .py_1()
                        .bg(rgb(LIGHT))
                        .border_t_1()
                        .border_color(rgb(LINE))
                        .gap_2()
                        .child(
                            label(format!("{prefix}{}", s(item, "text")), 12., INK)
                                .truncate()
                                .flex_1(),
                        )
                        .child(
                            action(format!("go{id}"), json!({"op": "promote", "arg": id}))
                                .h(px(24.))
                                .text_color(rgb(GREEN))
                                .child("立即执行"),
                        )
                        .child(
                            action(format!("no{id}"), json!({"op": "cancel", "arg": id}))
                                .h(px(24.))
                                .child("取消"),
                        ),
                );
            }
            body = body.child(qbox);
        }
        if !self.request_id.is_empty() {
            body = body.child(self.request(cx));
        }
        body.child(self.composer(_w, cx)).into_any_element()
    }

    fn message_row(&mut self, ix: usize, w: &mut Window, cx: &mut Context<Self>) -> AnyElement {
        let has_older = self.model.info["older"].as_u64().unwrap_or(0) > 0;
        if has_older && ix == 0 {
            let rem = self.model.info["older"].as_u64().unwrap_or(0);
            return h_flex()
                .w_full()
                .py_2()
                .justify_center()
                .child(
                    action("older-inline", json!({"op": "older"}))
                        .bg(rgb(LIGHT))
                        .px_4()
                        .child(format!("加载更早消息（还有 {rem} 条）")),
                )
                .into_any_element();
        }
        let msg_ix = if has_older { ix - 1 } else { ix };
        self.message(msg_ix, w, cx)
    }

    fn message(&mut self, ix: usize, w: &mut Window, cx: &mut Context<Self>) -> AnyElement {
        let data = &self.model.info;
        let id = data["ids"][ix].as_str().unwrap_or_default().to_owned();
        let Some(m) = self.model.messages.get_mut(&id) else {
            return div().into_any_element();
        };
        let text = s(m, "content");
        if m["sender_type"] == "system" {
            return label(text, 12., SOFT)
                .w_full()
                .px_6()
                .py_3()
                .text_center()
                .into_any_element();
        }
        let me = m["sender_type"] == "user";
        let sender = rows(data, "members")
            .iter()
            .find(|e| e["id"] == m["sender_id"])
            .cloned()
            .unwrap_or(Value::Null);
        let status = s(m, "status");
        let streaming = status == "streaming";
        let has_final_output = !text.trim().is_empty();

        let mut block = v_flex()
            .flex_1()
            .min_w_0()
            .gap_1()
            .when(me, |d| d.items_end())
            .when(!me, |d| d.items_start());

        let eng_tag = engine_short(&s(m, "engine"));
        let meta_txt = s(m, "meta");
        let mut caption = h_flex()
            .gap_2()
            .child(label(s(m, "sender_name"), 13., INK).font_weight(FontWeight::SEMIBOLD))
            .when(!me && !eng_tag.is_empty(), |d| {
                d.child(
                    div()
                        .px_1()
                        .rounded(px(4.))
                        .bg(rgb(LIGHT))
                        .text_size(px(10.))
                        .text_color(rgb(SOFT))
                        .child(eng_tag),
                )
            })
            .child(label(s(m, "time_short"), 11., SOFT))
            .when(streaming, |d| d.child(label("● 生成中…", 11., GREEN)))
            .when(status == "stopped", |d| d.child(label("已停止", 11., SOFT)))
            .when(status == "error", |d| d.child(label("调用失败", 11., RED)))
            .when(!meta_txt.is_empty(), |d| d.child(label(meta_txt.clone(), 11., SOFT)));

        let copy_txt = text.clone();
        let copy_id = id.clone();
        let was_copied = self.copied_id.as_deref() == Some(id.as_str());
        caption = caption.child(tip(
            cell(format!("copy{id}"))
                .h(px(22.))
                .when(was_copied, |d| d.text_color(rgb(GREEN)))
                .child(icon(if was_copied { I::Check } else { I::Copy }, 13.))
                .on_click(cx.listener(move |this, _, _, cx| {
                    cx.write_to_clipboard(ClipboardItem::new_string(copy_txt.clone()));
                    this.copied_id = Some(copy_id.clone());
                    cx.notify();
                })),
            if was_copied { "已复制到剪贴板" } else { "复制整条消息" },
        ));
        if !me && !streaming {
            caption = caption.child(tip(
                action(format!("retry{id}"), json!({"op": "retry", "arg": id}))
                    .h(px(22.))
                    .child(icon(I::Redo, 14.)),
                "重新生成此回复",
            ));
            if status == "error" {
                caption = caption.child(
                    cell(format!("cfg{id}"))
                        .h(px(22.))
                        .text_color(rgb(GREEN))
                        .child("去配置")
                        .on_click(cx.listener(|this, _, _, cx| {
                            this.page = "team".into();
                            cx.notify();
                        })),
                );
            }
        }
        block = block.child(caption);

        // Codex/AGY-style process & thinking fold:
        // auto-expands ONLY while thinking/running tools before final output;
        // auto-collapses once answer output starts or finishes (unless manually toggled).
        let steps = rows(m, "timeline").to_vec();
        let tl_plain = if steps.is_empty() {
            None
        } else {
            Some(format_timeline_plain(&steps))
        };
        if !steps.is_empty() {
            let elapsed_opt = m["elapsed_secs"]
                .as_f64()
                .map(|v| v as f32)
                .or_else(|| crate::timeline::parse_meta_seconds(&meta_txt));
            let (summary_lbl, is_live_phase) =
                crate::timeline::summarize_process(&steps, elapsed_opt, streaming, has_final_output);
            let user_toggled = self.model.expanded.contains(&id);
            let expanded = if is_live_phase {
                !user_toggled
            } else {
                user_toggled
            };
            let mid = id.clone();
            block = block.child(
                cell(format!("steps{id}"))
                    .h(px(28.))
                    .bg(rgb(0xf4f8f9))
                    .border_1()
                    .border_color(rgb(0xe5ecef))
                    .text_size(px(12.))
                    .text_color(rgb(if is_live_phase { GREEN } else { SOFT }))
                    .child(icon(I::SquareTerminal, 13.))
                    .child(summary_lbl)
                    .child(icon(
                        if expanded { I::ChevronUp } else { I::ChevronDown },
                        13.,
                    ))
                    .on_click(cx.listener(move |this, _, _, cx| {
                        if !this.model.expanded.remove(&mid) {
                            this.model.expanded.insert(mid.clone());
                        }
                        cx.notify();
                    })),
            );
            if expanded {
                let full_for_tl = text.clone();
                let tl_copy = tl_plain.clone();
                let mut tl_box = v_flex()
                    .w_full()
                    .min_w_0()
                    .gap_1()
                    .p_2p5()
                    .rounded(px(8.))
                    .bg(rgb(0xf7fafb))
                    .border_1()
                    .border_color(rgb(LINE))
                    .on_mouse_down(
                        MouseButton::Right,
                        cx.listener(move |this, ev: &MouseDownEvent, _, cx| {
                            this.hover_msg_ctx = Some((full_for_tl.clone(), tl_copy.clone()));
                            this.link_popup = None;
                            this.nav_popup = None;
                            this.text_popup = Some(TextPopup {
                                pos: ev.position,
                                selected: String::new(),
                                selected_html: None,
                                code: None,
                                table: None,
                                table_html_tsv: None,
                                full_message: (!full_for_tl.is_empty()).then(|| full_for_tl.clone()),
                                timeline_text: tl_copy.clone(),
                            });
                            cx.notify();
                        }),
                    );

                // Live auto-collapse when process list is long (> 7 steps): show latest 6 steps
                // with a clickable banner to expand earlier steps (matching legacy Python UX).
                let show_all_live = self.model.expanded_live_all.contains(&id);
                let start_idx = if is_live_phase && steps.len() > 7 && !show_all_live {
                    steps.len() - 6
                } else {
                    0
                };
                if is_live_phase && steps.len() > 7 {
                    let mid_live = id.clone();
                    let hidden_n = steps.len() - 6;
                    let banner_txt = if show_all_live {
                        format!("收起较早的 {hidden_n} 步（仅显示最新 6 步）")
                    } else {
                        format!("较早的 {hidden_n} 步已自动折叠（点击展开全部 {} 步）", steps.len())
                    };
                    tl_box = tl_box.child(
                        cell(format!("tl-clip-{id}"))
                            .w_full()
                            .h(px(24.))
                            .px_2()
                            .bg(rgb(0xedf4f6))
                            .text_size(px(11.5))
                            .text_color(rgb(SOFT))
                            .child(icon(
                                if show_all_live {
                                    I::ChevronDown
                                } else {
                                    I::ChevronRight
                                },
                                12.,
                            ))
                            .child(banner_txt)
                            .on_click(cx.listener(move |this, _, _, cx| {
                                if !this.model.expanded_live_all.remove(&mid_live) {
                                    this.model.expanded_live_all.insert(mid_live.clone());
                                }
                                cx.notify();
                            })),
                    );
                }

                // Layer 2 (inner collapsible rows):
                // - Thinking: auto-expanded (compact 4-line tail) while live, auto-collapsed once done; click to expand full text.
                // - Tool step: compact 1-line clickable row (collapsed by default); click to expand detail & output.
                for (si, item) in steps.iter().enumerate().skip(start_idx) {
                    if item["kind"] == "thinking" {
                        let txt = s(item, "text");
                        let count = txt.chars().count();
                        let live_think = !yes(item, "done") && streaming;
                        let step_key = format!("{id}:th:{si}");
                        let toggled = self.model.expanded_steps.contains(&step_key);
                        let th_expanded = if live_think { !toggled } else { toggled };
                        let th_label = if live_think {
                            format!("思考中… · {count} 字")
                        } else {
                            format!("思考过程 · {count} 字")
                        };
                        let key_click = step_key.clone();
                        let mut th_col = v_flex().w_full().min_w_0().gap_1().child(
                            cell(format!("tl-th-hdr-{id}-{si}"))
                                .w_full()
                                .h(px(25.))
                                .px_2()
                                .gap_1p5()
                                .text_size(px(12.))
                                .text_color(rgb(if live_think { GREEN } else { SOFT }))
                                .child(icon(
                                    if th_expanded {
                                        I::ChevronDown
                                    } else {
                                        I::ChevronRight
                                    },
                                    12.,
                                ))
                                .child(
                                    label(th_label, 12., if live_think { GREEN } else { SOFT })
                                        .font_weight(FontWeight::MEDIUM)
                                        .flex_1()
                                        .truncate(),
                                )
                                .on_click(cx.listener(move |this, _, _, cx| {
                                    if !this.model.expanded_steps.remove(&key_click) {
                                        this.model.expanded_steps.insert(key_click.clone());
                                    }
                                    cx.notify();
                                })),
                        );
                        // Always render COMPLETE thinking content whenever expanded (zero truncation!)
                        if th_expanded && !txt.trim().is_empty() {
                            th_col = th_col.child(
                                div()
                                    .w_full()
                                    .min_w_0()
                                    .ml_3()
                                    .pl_2p5()
                                    .py_1()
                                    .border_l_2()
                                    .border_color(rgb(0xd7e3e7))
                                    .text_size(px(12.))
                                    .text_color(rgb(0x4f606d))
                                    .child(
                                        TextView::markdown(
                                            SharedString::from(format!("tl-th-{id}-{si}")),
                                            txt,
                                            w,
                                            cx,
                                        )
                                        .selectable(true),
                                    ),
                            );
                        }
                        tl_box = tl_box.child(th_col);
                    } else {
                        let st_s = s(item, "status");
                        let (glyph, col) = match st_s.as_str() {
                            "running" => ("●", GREEN),
                            "error" => ("✗", RED),
                            "denied" => ("⊘", AMBER),
                            _ => ("✓", GREEN),
                        };
                        let title = if !s(item, "title").is_empty() {
                            s(item, "title")
                        } else {
                            s(item, "name")
                        };
                        let detail = s(item, "detail");
                        let output = s(item, "output");
                        let has_body = !detail.trim().is_empty() || !output.trim().is_empty();
                        let step_key = format!("{id}:tl:{si}");
                        let step_expanded = has_body && self.model.expanded_steps.contains(&step_key);
                        let raw_img = {
                            let explicit = s(item, "image_path");
                            if !explicit.is_empty() {
                                Some(explicit)
                            } else {
                                crate::timeline::detect_step_image(
                                    &s(item, "name"),
                                    &json!({}),
                                    &detail,
                                )
                            }
                        };
                        let step_img = raw_img
                            .as_deref()
                            .and_then(|p| resolve_local_path(p, data))
                            .filter(|p| files::media(p) == Some(false));

                        let key_click = step_key.clone();
                        let row_hdr = h_flex()
                            .id(SharedString::from(format!("tl-row-{id}-{si}")))
                            .w_full()
                            .min_w_0()
                            .px_2()
                            .py(px(3.))
                            .rounded(px(6.))
                            .gap_1p5()
                            .items_center()
                            .when(has_body, |d| {
                                d.cursor_pointer()
                                    .hover(|h| h.bg(rgb(0xebf2f4)))
                                    .on_click(cx.listener(move |this, _, _, cx| {
                                        if !this.model.expanded_steps.remove(&key_click) {
                                            this.model.expanded_steps.insert(key_click.clone());
                                        }
                                        cx.notify();
                                    }))
                            })
                            .child(
                                label(glyph, 12., col)
                                    .font_weight(FontWeight::BOLD)
                                    .flex_shrink_0(),
                            )
                            .child(
                                div()
                                    .flex_1()
                                    .min_w_0()
                                    .overflow_hidden()
                                    .child(
                                        label(title, 12., INK)
                                            .font_weight(FontWeight::MEDIUM)
                                            .truncate(),
                                    ),
                            )
                            .when(has_body, |d| {
                                d.child(
                                    div()
                                        .flex_shrink_0()
                                        .text_color(rgb(SOFT))
                                        .child(icon(
                                            if step_expanded {
                                                I::ChevronDown
                                            } else {
                                                I::ChevronRight
                                            },
                                            12.,
                                        )),
                                )
                            });

                        let mut step_col = v_flex().w_full().min_w_0().gap_1().child(row_hdr);
                        if let Some(img_path) = step_img {
                            let ddir = PathBuf::from(s(data, "data_dir"));
                            let step_thumb = files::thumb_path(&img_path, &ddir, 320, 240);
                            if step_thumb != img_path {
                                self.loaded_thumbs.insert(step_thumb);
                            }
                            step_col = step_col.child(
                                div().pl_5().pt_0p5().child(files::tile(
                                    format!("tl-img-{id}-{si}"),
                                    img_path,
                                    false,
                                    &ddir,
                                    cx,
                                )),
                            );
                        }
                        if step_expanded {
                            let mut inner = v_flex()
                                .w_full()
                                .min_w_0()
                                .ml_3()
                                .pl_2p5()
                                .py_1()
                                .gap_1()
                                .border_l_2()
                                .border_color(rgb(0xd7e3e7));
                            if !detail.trim().is_empty() {
                                inner = inner.child(
                                    div()
                                        .w_full()
                                        .min_w_0()
                                        .text_size(px(11.5))
                                        .text_color(rgb(SOFT))
                                        .child(
                                            TextView::markdown(
                                                SharedString::from(format!("tl-dt-{id}-{si}")),
                                                detail,
                                                w,
                                                cx,
                                            )
                                            .selectable(true),
                                        ),
                                );
                            }
                            if !output.trim().is_empty() {
                                inner = inner.child(
                                    div()
                                        .w_full()
                                        .min_w_0()
                                        .text_size(px(11.5))
                                        .text_color(rgb(0x526470))
                                        .child(
                                            TextView::markdown(
                                                SharedString::from(format!("tl-out-{id}-{si}")),
                                                output,
                                                w,
                                                cx,
                                            )
                                            .selectable(true),
                                        ),
                                );
                            }
                            step_col = step_col.child(inner);
                        }
                        tl_box = tl_box.child(step_col);
                    }
                }
                block = block.child(tl_box);
            }
        }

        // Partition attachments + links into inline bubble images vs non-image file chips
        let mut inline_imgs: Vec<PathBuf> = Vec::new();
        let mut other_files: Vec<PathBuf> = Vec::new();
        for f in rows(m, "attachments")
            .iter()
            .chain(rows(m, "links"))
            .filter_map(Value::as_str)
        {
            let p = PathBuf::from(f);
            if files::media(&p) == Some(false) && p.is_file() {
                inline_imgs.push(p);
            } else {
                other_files.push(p);
            }
        }

        // Auto-expand bubble to full available width when containing tables, code blocks, or long text
        // so tables never clip and expand automatically on fullscreen!
        let needs_wide = !me
            && (text.contains("\n|")
                || text.starts_with('|')
                || text.contains("```")
                || text.chars().count() > 54);

        let full_msg_for_ctx = text.clone();
        let tl_for_ctx = tl_plain.clone();
        let mut bubble = v_flex()
            .items_start()
            .flex_shrink_0()
            .px_4()
            .py_3()
            .gap_2()
            .rounded(px(12.))
            .max_w_full()
            .min_w_0()
            .when(needs_wide, |d| d.w_full())
            .line_height(px(23.))
            .bg(rgb(if me { MINT } else { LIGHT }))
            .when(status == "error", |d| d.text_color(rgb(RED)))
            .capture_any_mouse_down(cx.listener(move |this, ev: &MouseDownEvent, _, _| {
                if ev.button == MouseButton::Right {
                    this.hover_msg_ctx = Some((full_msg_for_ctx.clone(), tl_for_ctx.clone()));
                }
            }));

        let parts_empty = rows(m, "parts").is_empty();
        if !parts_empty {
            if m["rendered"].is_null() {
                m["rendered"] = Value::Bool(false);
                send(json!({"op": "formula", "arg": id}));
            }
            let chunks = if m["rendered"].is_array() {
                rows(m, "rendered").to_vec()
            } else {
                rows(m, "parts").to_vec()
            };
            // Render prose + inline math spans + 2D formula PNGs inside ONE unified selectable TextView
            // so normal drag-select + Ctrl+C spans prose & formulas and pastes native Word OMML equations!
            let unified_md = crate::math::build_unified_markdown(&chunks);
            let md_key = if m["rendered"].is_array() {
                format!("mdf-r-{id}")
            } else {
                format!("mdf-p-{id}")
            };
            if !unified_md.is_empty() {
                bubble = bubble.child(
                    div()
                        .min_w_0()
                        .max_w_full()
                        .when(needs_wide, |d| d.w_full())
                        .child(
                            TextView::markdown(SharedString::from(md_key), unified_md, w, cx)
                                .selectable(true),
                        ),
                );
            }
        } else if !text.is_empty() {
            bubble = bubble.child(
                div()
                    .min_w_0()
                    .max_w_full()
                    .when(needs_wide, |d| d.w_full())
                    .child(
                        TextView::markdown(
                            SharedString::from(format!("md{id}")),
                            crate::tools::normalize_md_links(&text),
                            w,
                            cx,
                        )
                        .selectable(true),
                    ),
            );
        } else if inline_imgs.is_empty() {
            bubble = bubble.child(label(if me { "" } else { "正在思考…" }, 13., SOFT));
        }

        let data_dir = PathBuf::from(s(data, "data_dir"));
        // Inline image thumbnails directly inside the message bubble (downscaled to keep GPU/CPU RAM low!)
        if !inline_imgs.is_empty() {
            let mut img_row = h_flex().flex_wrap().gap_2().pt_1();
            for (ii, img_p) in inline_imgs.into_iter().enumerate() {
                let thumb = files::thumb_path(&img_p, &data_dir, 480, 320);
                self.loaded_thumbs.insert(thumb.clone());
                let thumb_card = div()
                    .id(SharedString::from(format!("bimg-{id}-{ii}")))
                    .cursor_pointer()
                    .rounded(px(8.))
                    .overflow_hidden()
                    .border_1()
                    .border_color(rgb(0xd5e0e4))
                    .bg(rgb(WHITE))
                    .p_1()
                    .hover(|d| d.border_color(rgb(GREEN)))
                    .child(
                        img(thumb)
                            .max_w(px(260.))
                            .h(px(164.))
                            .rounded(px(6.))
                            .object_fit(ObjectFit::Contain),
                    );
                img_row = img_row.child(files::item(
                    format!("bimg-wrap-{id}-{ii}"),
                    img_p,
                    thumb_card,
                    cx,
                ));
            }
            bubble = bubble.child(img_row);
        }
        block = block.child(bubble);

        if !other_files.is_empty() {
            let mut frow = h_flex().flex_wrap().gap_2();
            for (fi, f) in other_files.into_iter().enumerate() {
                frow = frow.child(files::tile(format!("file-{id}-{fi}"), f, false, &data_dir, cx));
            }
            block = block.child(frow);
        }

        let av_el = if me {
            user_avatar_el(data, 34.)
        } else {
            let ename = s(&sender, "name");
            div()
                .id(SharedString::from(format!("av-{id}")))
                .cursor_pointer()
                .child(avatar(&sender, 34.))
                .on_click(cx.listener(move |this, _, w, cx| {
                    if !ename.is_empty() {
                        this.draft.update(cx, |a, cx| {
                            a.insert(format!("@{ename} "), w, cx);
                            a.focus(w, cx);
                        });
                    }
                }))
                .into_any_element()
        };

        h_flex()
            .w_full()
            .px_6()
            .py_2()
            .gap_3()
            .items_start()
            .when(me, |d| d.pl(px(85.)).flex_row_reverse())
            .when(!me, |d| d.pr(px(48.)))
            .child(av_el)
            .child(block)
            .into_any_element()
    }

    fn mention(&self, e: &Value, large: bool, cx: &Context<Self>) -> Stateful<Div> {
        let eid = s(e, "id");
        let eng = s(e, "engine");
        let name = s(e, "name");
        let draft_txt = self.draft.read(cx).value().to_string();
        let tag = format!("@{name}");
        let mentioned = draft_txt.contains(&tag);
        let active_target =
            mentioned || (!draft_txt.contains('@') && e["id"] == self.model.info["last"]);
        let name_click = name.clone();
        let right_eid = eid.clone();
        let mut chip = cell(format!("pick{large}{name}"))
            .when(!large, |d| d.px_1p5().gap_1().h(px(28.)).text_size(px(12.5)))
            .on_mouse_down(
                MouseButton::Right,
                cx.listener(move |this, _, _, cx| {
                    this.link_popup = None;
                    this.text_popup = None;
                    this.nav_popup = None;
                    this.quick_emp = if this.quick_emp.as_ref() == Some(&right_eid) {
                        None
                    } else {
                        Some(right_eid.clone())
                    };
                    cx.stop_propagation();
                    cx.notify();
                }),
            )
            .on_mouse_up(MouseButton::Right, |_, _, cx| cx.stop_propagation())
            .when(large, |d| d.h(px(82.)).w(px(96.)).flex_col().justify_center())
            .when(active_target && !large, |d| {
                d.bg(rgb(MINT)).text_color(rgb(GREEN))
            })
            .child(avatar(e, if large { 40. } else { 20. }))
            .child(name.clone())
            .on_click(cx.listener(move |this, _, w, cx| {
                let cur = this.draft.read(cx).value().to_string();
                let tok = format!("@{name_click} ");
                if cur.contains(&tok) {
                    let next = cur.replacen(&tok, "", 1);
                    this.draft.update(cx, |a, cx| {
                        a.set_value(next, w, cx);
                        a.focus(w, cx);
                    });
                } else {
                    this.draft.update(cx, |a, cx| {
                        a.insert(tok, w, cx);
                        a.focus(w, cx);
                    });
                }
                cx.notify();
            }));

        if !large {
            if matches!(eng.as_str(), "codex" | "antigravity" | "deepseek") {
                let qobj = &self.model.info["quotas"][&eng];
                let loading = rows(&self.model.info, "quota_loading")
                    .iter()
                    .any(|x| x.as_str() == Some(eng.as_str()));
                chip = chip.child(quota_battery(
                    format!("bat-{eid}"),
                    eng.clone(),
                    qobj,
                    loading,
                    cx,
                ));
            }
            let eid_q = eid.clone();
            chip = chip.child(tip(
                div()
                    .id(SharedString::from(format!("qs-{eid}")))
                    .px_1()
                    .py_1()
                    .rounded(px(5.))
                    .text_color(rgb(SOFT))
                    .hover(|d| d.text_color(rgb(GREEN)))
                    .child(icon(I::ChevronDown, 12.))
                    .on_mouse_down(MouseButton::Left, |_, _, cx| cx.stop_propagation())
                    .on_click(cx.listener(move |this, _, _, cx| {
                        cx.stop_propagation();
                        if this.quick_emp.as_deref() == Some(eid_q.as_str()) {
                            this.quick_emp = None;
                        } else {
                            this.quick_emp = Some(eid_q.clone());
                        }
                        cx.notify();
                    })),
                "切换模型、推理强度与权限（右键员工也可展开）",
            ));
        }
        chip
    }

    fn quick_switcher(&self, eid: &str, cx: &Context<Self>) -> Stateful<Div> {
        let Some(e) = rows(&self.model.info, "members")
            .iter()
            .find(|x| x["id"] == eid)
        else {
            return div().id("qs-empty");
        };
        let eng = s(e, "engine");
        let default_m = s(e, "default_model");
        let default_eff = s(e, "default_effort");
        let supports_fast = yes(e, "supports_fast");
        let mut panel = v_flex()
            .id("quick-switcher-popover")
            .occlude()
            .p_3()
            .gap_2()
            .rounded(px(12.))
            .bg(rgb(WHITE))
            .border_1()
            .border_color(rgb(0xd4dfe3))
            .shadow_lg()
            .on_mouse_down(MouseButton::Left, |_, _, cx| cx.stop_propagation())
            .on_mouse_down_out(cx.listener(|this, _, _, cx| {
                this.quick_emp = None;
                cx.notify();
            }))
            .child(
                h_flex()
                    .gap_2()
                    .child(avatar(e, 24.))
                    .child(
                        label(format!("{} · 模型与强度", s(e, "name")), 13., INK)
                            .font_weight(FontWeight::SEMIBOLD)
                            .flex_1(),
                    )
                    .when(matches!(eng.as_str(), "codex" | "antigravity" | "deepseek"), |d| {
                        let qobj = &self.model.info["quotas"][&eng];
                        let loading = rows(&self.model.info, "quota_loading")
                            .iter()
                            .any(|x| x.as_str() == Some(eng.as_str()));
                        d.child(quota_battery(
                            format!("qs-bat-{eid}"),
                            eng.clone(),
                            qobj,
                            loading,
                            cx,
                        ))
                    })
                    .child(tip(
                        cell("qs-close")
                            .h(px(24.))
                            .w(px(24.))
                            .px_0()
                            .justify_center()
                            .child(icon(I::Close, 14.))
                            .on_click(cx.listener(|this, _, _, cx| {
                                this.quick_emp = None;
                                cx.notify();
                            })),
                        "关闭面板",
                    )),
            );

        let chunk_row = |lbl: &str, items: Vec<(usize, Stateful<Div>)>, max_units: usize| -> Div {
            let mut stack = v_flex().flex_1().min_w_0().gap_1();
            let mut cur = h_flex().gap_1();
            let mut used = 0usize;
            let mut n = 0usize;
            for (w, it) in items {
                let cost = w.max(4) + 4;
                if n > 0 && used + cost > max_units {
                    stack = stack.child(cur);
                    cur = h_flex().gap_1();
                    used = 0;
                    n = 0;
                }
                cur = cur.child(it);
                used += cost;
                n += 1;
            }
            if n > 0 {
                stack = stack.child(cur);
            }
            h_flex()
                .w_full()
                .items_start()
                .gap_2()
                .child(
                    label(lbl.to_owned(), 12., SOFT)
                        .w(px(30.))
                        .pt_1()
                        .flex_shrink_0(),
                )
                .child(stack)
        };

        // Models (all 4 harnesses read from real local configs & caches)
        let conf_m = s(e, "configured_model");
        let model_chips: Vec<(usize, Stateful<Div>)> = rows(e, "models")
            .iter()
            .filter_map(Value::as_str)
            .enumerate()
            .map(|(i, m)| {
                let is_def = m == "默认";
                let active = (is_def && conf_m.is_empty()) || conf_m == m;
                let display = if is_def && !default_m.is_empty() {
                    format!("跟随本机 ({default_m})")
                } else {
                    m.to_owned()
                };
                let w = display.chars().map(|c| if c.is_ascii() { 1 } else { 2 }).sum();
                (
                    w,
                    action(
                        format!("qm-{eid}-{i}"),
                        json!({"op": "employee", "arg": eid, "model": if is_def { "" } else { m }}),
                    )
                    .h(px(25.))
                    .when(active, |d| d.bg(rgb(MINT)).text_color(rgb(GREEN)))
                    .child(display),
                )
            })
            .collect();
        panel = panel.child(chunk_row("模型", model_chips, 64));

        // Per-model dynamic reasoning efforts (+ Codex Fast toggle when supported)
        let efforts = rows(e, "efforts");
        if !efforts.is_empty() || (eng == "codex" && supports_fast) {
            let cur_eff = s(e, "configured_effort");
            let mut eff_chips: Vec<(usize, Stateful<Div>)> = Vec::new();
            if !efforts.is_empty() {
                let def_lbl = if default_eff.is_empty() {
                    "跟随默认".to_owned()
                } else {
                    format!("跟随默认 ({default_eff})")
                };
                let dw = def_lbl.chars().map(|c| if c.is_ascii() { 1 } else { 2 }).sum();
                eff_chips.push((
                    dw,
                    action(
                        format!("qe-{eid}-def"),
                        json!({"op": "employee", "arg": eid, "effort": ""}),
                    )
                    .h(px(25.))
                    .when(cur_eff.is_empty(), |d| d.bg(rgb(MINT)).text_color(rgb(GREEN)))
                    .child(def_lbl),
                ));
                for (i, opt) in efforts.iter().filter_map(Value::as_str).enumerate() {
                    eff_chips.push((
                        opt.len(),
                        action(
                            format!("qe-{eid}-{i}"),
                            json!({"op": "employee", "arg": eid, "effort": opt}),
                        )
                        .h(px(25.))
                        .when(cur_eff == opt, |d| d.bg(rgb(MINT)).text_color(rgb(GREEN)))
                        .child(opt.to_owned()),
                    ));
                }
            }
            if eng == "codex" && supports_fast {
                let spd = s(e, "speed");
                for (val, lbl) in [("", "速度默认"), ("default", "标准"), ("fast", "Fast")] {
                    eff_chips.push((
                        lbl.chars().map(|c| if c.is_ascii() { 1 } else { 2 }).sum(),
                        action(
                            format!("qs-spd-{eid}-{val}"),
                            json!({"op": "employee", "arg": eid, "codex_speed": val}),
                        )
                        .h(px(25.))
                        .when(spd == val, |d| d.bg(rgb(MINT)).text_color(rgb(GREEN)))
                        .child(lbl),
                    ));
                }
            }
            panel = panel.child(chunk_row("推理", eff_chips, 64));
        }

        // Permission mode
        let cur_perm = s(e, "effective_permission");
        let perm_chips: Vec<(usize, Stateful<Div>)> = [
            ("full_auto", "全自动"),
            ("accept_edit", "自动编辑"),
            ("plan", "规划只读"),
            ("default", "默认确认"),
        ]
        .into_iter()
        .map(|(val, lbl)| {
            (
                lbl.chars().map(|c| if c.is_ascii() { 1 } else { 2 }).sum(),
                action(
                    format!("qp-{eid}-{val}"),
                    json!({"op": "employee", "arg": eid, "permission": val}),
                )
                .h(px(25.))
                .when(cur_perm == val, |d| d.bg(rgb(MINT)).text_color(rgb(GREEN)))
                .child(lbl),
            )
        })
        .collect();
        panel.child(chunk_row("权限", perm_chips, 64))
    }

    /// Compute smart busy button & mode labels by checking whether current draft targets overlap running employees.
    fn busy_send_labels(&self, cx: &Context<Self>) -> (&'static str, &'static str) {
        let state = &self.model.info;
        if !yes(state, "busy") {
            return ("发送", "");
        }
        if self.queue {
            return ("排队", "模式: 排队");
        }
        let running: Vec<&str> = rows(state, "running_ids")
            .iter()
            .filter_map(Value::as_str)
            .collect();
        let steerable: Vec<&str> = rows(state, "steerable_ids")
            .iter()
            .filter_map(Value::as_str)
            .collect();
        let active_emps: Vec<Value> = rows(state, "members")
            .iter()
            .filter(|e| yes(e, "enabled") && !yes(e, "muted"))
            .cloned()
            .collect();
        let draft_txt = self.draft.read(cx).value().to_string();
        let mut targets = crate::scheduler::parse_mentions(&draft_txt, &active_emps);
        if targets.is_empty() {
            for rid in &running {
                targets.push((*rid).to_owned());
            }
        }
        let overlap: Vec<&String> = targets
            .iter()
            .filter(|t| running.contains(&t.as_str()))
            .collect();
        if overlap.is_empty() {
            ("并行", "模式: 并行")
        } else if overlap.iter().any(|t| steerable.contains(&t.as_str())) {
            ("插话", "模式: 插话")
        } else {
            ("重发", "模式: 打断重发")
        }
    }

    fn composer(&self, w: &Window, cx: &Context<Self>) -> Stateful<Div> {
        let state = &self.model.info;
        let busy = yes(state, "busy");

        let mut tags = h_flex()
            .id("attachment-strip")
            .w_full()
            .min_w_0()
            .pb_2()
            .mb_1()
            .border_b_1()
            .border_color(rgb(LINE))
            .gap_2()
            .overflow_x_scroll();
        let data_dir = PathBuf::from(s(state, "data_dir"));
        for (i, path) in self.model.files.iter().enumerate() {
            tags = tags.child(
                h_flex()
                    .flex_shrink_0()
                    .child(files::tile(
                        format!("pending-{i}"),
                        PathBuf::from(path),
                        true,
                        &data_dir,
                        cx,
                    ))
                    .child(
                        cell(format!("remove-{i}"))
                            .px_1()
                            .child(icon(I::Close, 14.))
                            .on_click(cx.listener(move |this, _, _, cx| {
                                if i < this.model.files.len() {
                                    this.model.files.remove(i);
                                }
                                cx.notify();
                            })),
                    ),
            );
        }
        if self.model.files.len() > 1 {
            tags = tags.child(
                cell("clear-files")
                    .flex_shrink_0()
                    .text_color(rgb(RED))
                    .child("清空附件")
                    .on_click(cx.listener(|this, _, _, cx| {
                        this.model.files.clear();
                        cx.notify();
                    })),
            );
        }

        // Floating `@` autocomplete popup
        let mention_popup = if self.mention_open {
            let cands = self.mention_candidates();
            if cands.is_empty() {
                None
            } else {
                let mut list_box = v_flex()
                    .mx_1()
                    .mb_1()
                    .p_1()
                    .rounded(px(9.))
                    .bg(rgb(WHITE))
                    .border_1()
                    .border_color(rgb(LINE))
                    .shadow_md()
                    .gap_0p5();
                for (i, (name, sub, emp_opt)) in cands.into_iter().enumerate() {
                    let active = i == self.mention_idx;
                    let pick_name = name.clone();
                    list_box = list_box.child(
                        cell(format!("mitem-{i}"))
                            .w_full()
                            .h(px(34.))
                            .when(active, |d| d.bg(rgb(MINT)).text_color(rgb(GREEN)))
                            .when_some(emp_opt, |d, e| d.child(avatar(&e, 20.)))
                            .child(
                                label(format!("@{name}"), 13., INK)
                                    .font_weight(FontWeight::MEDIUM),
                            )
                            .child(label(sub, 11., SOFT).truncate().flex_1())
                            .on_click(cx.listener(move |this, _, w, cx| {
                                this.apply_mention_choice(&pick_name, w, cx);
                            })),
                    );
                }
                Some(list_box)
            }
        } else {
            None
        };

        let (send_label, mode_label) = self.busy_send_labels(cx);

        v_flex()
            .id("composer-shell")
            .occlude()
            .bg(rgb(WHITE))
            .px_5()
            .pb_3()
            .gap_1()
            .child(
                h_flex()
                    .id("height-handle")
                    .w_full()
                    .h(px(12.))
                    .cursor(CursorStyle::ResizeUpDown)
                    .justify_center()
                    .rounded_md()
                    .hover(|d| d.bg(rgb(MINT)))
                    .child(div().w(px(42.)).h(px(3.)).rounded_full().bg(rgb(0xbccbc9)))
                    .on_mouse_down(
                        MouseButton::Left,
                        cx.listener(|this, e: &MouseDownEvent, w, cx| {
                            this.drag_height =
                                Some((f32::from(e.position.y), this.input_height(w)));
                            cx.stop_propagation();
                        }),
                    ),
            )
            .flex_shrink_0()
            .when_some(mention_popup, |d, pop| d.child(pop))
            .child(
                h_flex()
                    .gap_1()
                    .flex_wrap()
                    .children(
                        rows(state, "members")
                            .iter()
                            .filter(|e| yes(e, "enabled") && !yes(e, "muted"))
                            .map(|e| self.mention(e, false, cx)),
                    ),
            )
            .child(
                v_flex()
                    .id("compose")
                    .bg(rgb(WHITE))
                    .rounded(px(13.))
                    .border_1()
                    .border_color(rgb(0xd4dfe1))
                    .on_drop(cx.listener(|this, paths: &ExternalPaths, _, cx| {
                        for path in paths.paths() {
                            let p = path.to_string_lossy().into_owned();
                            if !this.model.files.contains(&p) {
                                this.model.files.push(p);
                            }
                        }
                        cx.notify();
                    }))
                    .px_3()
                    .py_2()
                    .when(!self.model.files.is_empty(), |d| d.child(tags))
                    .child(
                        Input::new(&self.draft)
                            .appearance(false)
                            .disabled(self.sending.is_some())
                            .h(px(self.input_height(w))),
                    )
                    .child(
                        h_flex()
                            .gap_2()
                            .child(
                                cell("attach")
                                    .child(icon(I::Plus, 16.))
                                    .child("附件")
                                    .on_click(cx.listener(|this, _, w, cx| {
                                        this.paths("attach", w, cx);
                                    })),
                            )
                            .child(div().flex_1())
                            .when(busy, |d| {
                                d.child(
                                    action("stop", json!({"op": "stop"}))
                                        .text_color(rgb(RED))
                                        .child("停止"),
                                )
                                .child(
                                    cell("mode")
                                        .bg(rgb(LIGHT))
                                        .child(mode_label)
                                        .on_click(cx.listener(|this, _, _, cx| {
                                            this.queue = !this.queue;
                                            cx.notify();
                                        })),
                                )
                            })
                            .child(
                                h_flex()
                                    .id("send")
                                    .cursor_pointer()
                                    .rounded(px(8.))
                                    .gap_2()
                                    .px_4()
                                    .h(px(34.))
                                    .bg(rgb(GREEN))
                                    .text_color(rgb(WHITE))
                                    .hover(|d| d.bg(rgb(0x006f55)).text_color(rgb(WHITE)))
                                    .child(send_label)
                                    .child(icon(I::ArrowUp, 15.))
                                    .on_click(cx.listener(|this, _, _, cx| this.submit(cx))),
                            ),
                    ),
            )
    }
}

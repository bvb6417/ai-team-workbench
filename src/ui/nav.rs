use super::*;

impl Desk {
    pub(super) fn rail(&self, cx: &Context<Self>) -> Div {
        v_flex()
            .bg(rgb(0xf6f9fa))
            .border_r_1()
            .border_color(rgb(LINE))
            .h_full()
            .w(px(58.))
            .items_center()
            .gap_1p5()
            .py_2p5()
            .flex_shrink_0()
            .child(self.tab("chat", I::Inbox, "对话", cx))
            .child(self.tab("team", I::Bot, "员工", cx))
            .child(self.tab("external", I::SquareTerminal, "导入", cx))
            .child(div().flex_1())
            .child(self.tab("mobile", I::Globe, "手机", cx))
            .child(self.tab("settings", I::Settings, "设置", cx))
    }

    fn conv_row(
        &self,
        c: &Value,
        active_id: &str,
        show_origin: bool,
        indented: bool,
        cx: &Context<Self>,
    ) -> AnyElement {
        let id = s(c, "id");
        let ctitle = s(c, "title");
        let active = id == active_id;
        let busy = yes(c, "busy");
        let unread = c["unread"].as_i64().unwrap_or(0);
        let pinned = yes(c, "pinned");
        let is_scratch = yes(c, "is_scratch");
        let proj_name = if is_scratch {
            "无项目".to_owned()
        } else {
            s(c, "project_name")
        };
        let running_names: Vec<&str> = rows(c, "running_employee_names")
            .iter()
            .filter_map(Value::as_str)
            .collect();
        let rc_id = id.clone();
        let rc_title = ctitle.clone();

        // Model avatar badge on the far left of every conversation row (last replied model)
        let av_path = s(c, "last_employee_avatar");
        let av_init = s(c, "last_employee_initials");
        let model_icon: AnyElement = if !av_path.is_empty() && std::path::Path::new(&av_path).is_file()
        {
            img(PathBuf::from(av_path))
                .size(px(22.))
                .rounded(px(6.))
                .flex_shrink_0()
                .into_any_element()
        } else if !av_init.is_empty() {
            h_flex()
                .justify_center()
                .items_center()
                .size(px(22.))
                .rounded(px(6.))
                .bg(rgb(MINT))
                .text_color(rgb(GREEN))
                .text_size(px(9.5))
                .font_weight(FontWeight::SEMIBOLD)
                .child(av_init)
                .into_any_element()
        } else {
            h_flex()
                .justify_center()
                .items_center()
                .size(px(22.))
                .rounded(px(6.))
                .bg(rgb(0xebf1f3))
                .text_color(rgb(SOFT))
                .child(icon(I::Bot, 13.))
                .into_any_element()
        };
        let avatar_badge = div()
            .relative()
            .size(px(22.))
            .flex_shrink_0()
            .child(model_icon)
            .when(busy, |d| {
                d.child(
                    div()
                        .absolute()
                        .right(px(-2.))
                        .bottom(px(-2.))
                        .size(px(8.5))
                        .rounded_full()
                        .border_1()
                        .border_color(rgb(WHITE))
                        .bg(rgb(GREEN)),
                )
            });

        let item = action(format!("chat-{id}"), json!({"op": "select", "arg": id}))
            .w_full()
            .flex_shrink_0()
            .h(px(if show_origin { 44. } else { 36. }))
            .px_2()
            .gap_2()
            .items_center()
            .when(active, |d| d.bg(rgb(MINT)).text_color(rgb(GREEN)))
            .when(busy && !active, |d| d.bg(rgb(0xf0faf6)))
            .when(unread > 0 && !busy && !active, |d| d.bg(rgb(0xfbf7f2)))
            .when(pinned && !active && !busy && unread == 0, |d| {
                d.bg(rgb(0xf8fbfb))
            })
            .on_mouse_down(
                MouseButton::Right,
                cx.listener(move |this, ev: &MouseDownEvent, _, cx| {
                    this.text_popup = None;
                    this.link_popup = None;
                    this.nav_popup = Some((
                        ev.position,
                        NavTarget::Conversation {
                            id: rc_id.clone(),
                            title: rc_title.clone(),
                            pinned,
                        },
                    ));
                    cx.stop_propagation();
                    cx.notify();
                }),
            )
            .child(avatar_badge)
            .child(
                v_flex()
                    .flex_1()
                    .min_w_0()
                    .justify_center()
                    .gap(px(2.))
                    .child(
                        h_flex()
                            .w_full()
                            .min_w_0()
                            .gap_2()
                            .items_center()
                            .child(
                                h_flex()
                                    .flex_1()
                                    .min_w_0()
                                    .overflow_hidden()
                                    .gap_1()
                                    .items_center()
                                    .when(pinned, |d| {
                                        d.child(
                                            div()
                                                .flex_shrink_0()
                                                .text_color(rgb(AMBER))
                                                .child(icon(I::Star, 11.)),
                                        )
                                    })
                                    .child(
                                        label(
                                            ctitle,
                                            13.,
                                            if active { GREEN } else { INK },
                                        )
                                        .font_weight(if active || busy || unread > 0 {
                                            FontWeight::SEMIBOLD
                                        } else {
                                            FontWeight::NORMAL
                                        })
                                        .truncate()
                                        .min_w_0()
                                        .flex_1(),
                                    ),
                            )
                            .when(busy, |d| {
                                let badge = if let Some(first) = running_names.first() {
                                    format!("{first} 运行中")
                                } else {
                                    "运行中".into()
                                };
                                d.child(
                                    div()
                                        .flex_shrink_0()
                                        .px_1p5()
                                        .py(px(1.))
                                        .rounded(px(4.))
                                        .bg(rgb(0xd4f1e6))
                                        .text_size(px(10.))
                                        .font_weight(FontWeight::MEDIUM)
                                        .text_color(rgb(GREEN))
                                        .child(badge),
                                )
                            })
                            .when(!busy && unread > 0 && !active, |d| {
                                let badge = if unread > 99 {
                                    "99+".into()
                                } else {
                                    unread.to_string()
                                };
                                d.child(
                                    h_flex()
                                        .flex_shrink_0()
                                        .px_1p5()
                                        .h(px(16.))
                                        .rounded_full()
                                        .bg(rgb(RED))
                                        .text_color(rgb(WHITE))
                                        .text_size(px(10.))
                                        .font_weight(FontWeight::SEMIBOLD)
                                        .justify_center()
                                        .child(badge),
                                )
                            })
                            .when(!busy && (unread == 0 || active), |d| {
                                d.child(
                                    label(s(c, "time"), 10.5, SOFT)
                                        .pl_1()
                                        .flex_shrink_0(),
                                )
                            }),
                    )
                    .when(show_origin, |d| {
                        d.child(
                            h_flex()
                                .w_full()
                                .min_w_0()
                                .justify_between()
                                .items_center()
                                .gap_2()
                                .child(
                                    div()
                                        .px_1()
                                        .rounded(px(3.))
                                        .bg(rgb(if is_scratch { 0xedf2f5 } else { 0xf0f5f4 }))
                                        .text_size(px(10.))
                                        .text_color(rgb(SOFT))
                                        .max_w(px(160.))
                                        .overflow_hidden()
                                        .child(label(proj_name, 10., SOFT).truncate()),
                                )
                                .when(busy || (unread > 0 && !active), |r| {
                                    r.child(label(s(c, "time"), 10., SOFT).flex_shrink_0())
                                }),
                        )
                    }),
            );

        if indented {
            div()
                .w_full()
                .pl(px(14.))
                .child(
                    div()
                        .w_full()
                        .border_l_1()
                        .border_color(rgb(if active { 0x9cd8c5 } else { 0xe6ecee }))
                        .pl(px(6.))
                        .child(item),
                )
                .into_any_element()
        } else {
            item.into_any_element()
        }
    }

    pub(super) fn navigation(&self, cx: &Context<Self>) -> Div {
        let data = &self.model.info;
        let active_id = s(data, "id");
        let q = self.nav_search.read(cx).value().to_lowercase();
        let show_search = self.search_open || !q.is_empty();

        let mut tree = v_flex()
            .id("tree")
            .overflow_y_scrollbar()
            .flex_1()
            .min_h_0()
            .gap_0p5()
            .px_2p5();

        if self.nav_flat {
            // Flat mobile-style conversation list: Running -> Unread -> Pinned -> Recent (title-only!)
            let flat = rows(data, "flat_chats");
            let mut matched_any = false;
            for c in flat {
                let title_l = s(c, "title").to_lowercase();
                let proj_l = s(c, "project_name").to_lowercase();
                if !q.is_empty() && !title_l.contains(&q) && !proj_l.contains(&q) {
                    continue;
                }
                matched_any = true;
                tree = tree.child(self.conv_row(c, &active_id, true, false, cx));
            }
            if !matched_any {
                tree = tree.child(label("没有匹配的会话", 12., SOFT).px_3().py_3());
            }
        } else {
            // Project directory tree view: real projects + unified "无项目对话" group
            let all_projects = rows(data, "projects");
            let mut scratch_chats: Vec<&Value> = Vec::new();
            for p in all_projects {
                if yes(p, "is_scratch") {
                    for c in rows(p, "chats") {
                        let title_l = s(c, "title").to_lowercase();
                        if q.is_empty() || title_l.contains(&q) || "无项目".contains(&q) {
                            scratch_chats.push(c);
                        }
                    }
                    continue;
                }
                let pid = s(p, "id");
                let pname = s(p, "name");
                let proj_hit = q.is_empty()
                    || pname.to_lowercase().contains(&q)
                    || s(p, "workdir").to_lowercase().contains(&q);
                let folded = q.is_empty() && yes(p, "collapsed");
                let chats = rows(p, "chats");
                let matching = chats
                    .iter()
                    .filter(|c| proj_hit || s(c, "title").to_lowercase().contains(&q))
                    .collect::<Vec<_>>();
                if !proj_hit && matching.is_empty() {
                    continue;
                }
                let pinned_proj = yes(p, "pinned");
                let rp_id = pid.clone();
                let rp_name = pname.clone();
                tree = tree.child(
                    h_flex()
                        .w_full()
                        .mt_1p5()
                        .on_mouse_down(
                            MouseButton::Right,
                            cx.listener(move |this, ev: &MouseDownEvent, _, cx| {
                                this.text_popup = None;
                                this.link_popup = None;
                                this.nav_popup = Some((
                                    ev.position,
                                    NavTarget::Project {
                                        id: rp_id.clone(),
                                        name: rp_name.clone(),
                                        pinned: pinned_proj,
                                    },
                                ));
                                cx.stop_propagation();
                                cx.notify();
                            }),
                        )
                        .child(
                            action(format!("toggle{pid}"), json!({"op": "collapse", "arg": pid}))
                                .flex_1()
                                .min_w_0()
                                .h(px(28.))
                                .gap_1p5()
                                .child(icon(
                                    if folded {
                                        I::ChevronRight
                                    } else {
                                        I::ChevronDown
                                    },
                                    13.,
                                ))
                                .child(icon(I::Folder, 14.))
                                .child(
                                    div()
                                        .flex_1()
                                        .min_w_0()
                                        .overflow_hidden()
                                        .child(
                                            label(pname, 13., INK)
                                                .truncate()
                                                .font_weight(FontWeight::SEMIBOLD),
                                        ),
                                )
                                .child(
                                    label(format!("{}", chats.len()), 11., SOFT)
                                        .pl_1()
                                        .flex_shrink_0(),
                                ),
                        )
                        .child(tip(
                            action(
                                format!("pinp{pid}"),
                                json!({"op": "pin_project", "arg": pid}),
                            )
                            .h(px(25.))
                            .px_1()
                            .when(pinned_proj, |d| d.text_color(rgb(AMBER)))
                            .child(icon(I::Star, 12.)),
                            if pinned_proj { "取消项目置顶" } else { "置顶项目" },
                        ))
                        .child(tip(
                            action(format!("new{pid}"), json!({"op": "new", "arg": pid}))
                                .h(px(25.))
                                .px_1()
                                .child(icon(I::Plus, 14.)),
                            "在此项目新建对话",
                        )),
                );
                if folded {
                    continue;
                }
                if matching.is_empty() {
                    tree = tree.child(
                        label("暂无对话 · 点击右侧 + 新建", 11., SOFT)
                            .ml(px(20.))
                            .pl_2()
                            .py_1(),
                    );
                }
                for c in matching {
                    tree = tree.child(self.conv_row(c, &active_id, false, true, cx));
                }
            }

            // Unified collapsible section for standalone no-project scratch conversations
            if !scratch_chats.is_empty() {
                scratch_chats.sort_by(|a, b| s(b, "last_ts").cmp(&s(a, "last_ts")));
                tree = tree.child(
                    h_flex()
                        .w_full()
                        .mt_2()
                        .px_2()
                        .h(px(26.))
                        .justify_between()
                        .items_center()
                        .child(
                            h_flex()
                                .gap_1p5()
                                .items_center()
                                .child(icon(I::Inbox, 13.))
                                .child(
                                    label("无项目对话", 12., SOFT)
                                        .font_weight(FontWeight::SEMIBOLD),
                                )
                                .child(label(format!("{}", scratch_chats.len()), 11., SOFT)),
                        )
                        .child(tip(
                            action("new-scratch-hdr", json!({"op": "new_scratch"}))
                                .h(px(24.))
                                .px_1()
                                .child(icon(I::Plus, 13.)),
                            "新建隔离临时目录的无项目对话",
                        )),
                );
                for c in scratch_chats {
                    tree = tree.child(self.conv_row(c, &active_id, false, true, cx));
                }
            }
        }

        // Floating menu anchored above the single "+ 新对话" button: "无项目" at top, followed by projects!
        let picker_overlay = if self.new_chat_picker {
            let real_projects: Vec<&Value> = rows(data, "projects")
                .iter()
                .filter(|p| !yes(p, "is_scratch"))
                .collect();
            let mut pop = v_flex()
                .id("new-chat-picker")
                .occlude()
                .max_h(px(320.))
                .overflow_y_scrollbar()
                .bg(rgb(WHITE))
                .border_1()
                .border_color(rgb(0xd4dfe3))
                .rounded(px(10.))
                .shadow_lg()
                .p_1p5()
                .gap_0p5()
                .on_mouse_down_out(cx.listener(|this, _, _, cx| {
                    this.new_chat_picker = false;
                    cx.notify();
                }))
                .child(
                    cell("pickproj-scratch")
                        .w_full()
                        .h(px(34.))
                        .bg(rgb(0xf2faf7))
                        .text_color(rgb(GREEN))
                        .child(icon(I::Inbox, 14.))
                        .child(
                            label("无项目（独立临时目录）", 12.5, GREEN)
                                .font_weight(FontWeight::MEDIUM)
                                .truncate()
                                .flex_1(),
                        )
                        .on_click(cx.listener(|this, _, _, cx| {
                            this.new_chat_picker = false;
                            send(json!({"op": "new_scratch"}));
                            cx.notify();
                        })),
                );
            if !real_projects.is_empty() {
                pop = pop
                    .child(div().h(px(1.)).my_1().bg(rgb(LINE)))
                    .child(
                        label("在已有项目中新建", 11., SOFT)
                            .font_weight(FontWeight::SEMIBOLD)
                            .px_2()
                            .py_0p5(),
                    );
                for p in real_projects {
                    let pid = s(p, "id");
                    let pname = s(p, "name");
                    pop = pop.child(
                        cell(format!("pickproj-{pid}"))
                            .w_full()
                            .h(px(30.))
                            .text_color(rgb(INK))
                            .child(icon(I::Folder, 13.))
                            .child(label(pname, 12.5, INK).truncate().flex_1())
                            .on_click(cx.listener(move |this, _, _, cx| {
                                this.new_chat_picker = false;
                                send(json!({"op": "new", "arg": pid}));
                                cx.notify();
                            })),
                    );
                }
            }
            pop = pop
                .child(div().h(px(1.)).my_1().bg(rgb(LINE)))
                .child(
                    cell("pickproj-create")
                        .w_full()
                        .h(px(30.))
                        .text_color(rgb(GREEN))
                        .child(icon(I::Plus, 13.))
                        .child("新建本地项目…")
                        .on_click(cx.listener(|this, _, w, cx| {
                            this.new_chat_picker = false;
                            this.edit("new_project", w, cx);
                        })),
                );
            Some(pop)
        } else {
            None
        };

        v_flex()
            .relative()
            .h_full()
            .w(px(312.))
            .flex_shrink_0()
            .border_r_1()
            .border_color(rgb(LINE))
            .pb_2p5()
            .child(
                h_flex()
                    .px_2p5()
                    .h(px(40.))
                    .justify_between()
                    .items_center()
                    .gap_1()
                    .child(
                        h_flex()
                            .p(px(2.))
                            .rounded(px(8.))
                            .bg(rgb(0xedf2f4))
                            .gap(px(2.))
                            .child(tip(
                                cell("nav-mode-flat")
                                    .h(px(24.))
                                    .px_2p5()
                                    .text_size(px(12.))
                                    .rounded(px(6.))
                                    .when(self.nav_flat, |d| {
                                        d.bg(rgb(WHITE))
                                            .text_color(rgb(INK))
                                            .font_weight(FontWeight::SEMIBOLD)
                                            .shadow_xs()
                                    })
                                    .child("会话")
                                    .on_click(cx.listener(|this, _, _, cx| {
                                        this.nav_flat = true;
                                        cx.notify();
                                    })),
                                "平铺全部会话（优先置顶运行中与未读）",
                            ))
                            .child(tip(
                                cell("nav-mode-tree")
                                    .h(px(24.))
                                    .px_2p5()
                                    .text_size(px(12.))
                                    .rounded(px(6.))
                                    .when(!self.nav_flat, |d| {
                                        d.bg(rgb(WHITE))
                                            .text_color(rgb(INK))
                                            .font_weight(FontWeight::SEMIBOLD)
                                            .shadow_xs()
                                    })
                                    .child("项目")
                                    .on_click(cx.listener(|this, _, _, cx| {
                                        this.nav_flat = false;
                                        cx.notify();
                                    })),
                                "按项目目录分组查看",
                            )),
                    )
                    .child(tip(
                        cell("add-project")
                            .h(px(26.))
                            .px_2()
                            .text_size(px(12.))
                            .child(icon(I::Plus, 13.))
                            .child("项目")
                            .on_click(cx.listener(|this, _, w, cx| {
                                this.edit("new_project", w, cx);
                            })),
                        "绑定本地目录为新项目",
                    )),
            )
            .when(show_search, |d| {
                d.child(
                    div().px_3().pb_2().child(
                        Input::new(&self.nav_search)
                            .prefix(icon(I::Search, 14.))
                            .cleanable(true),
                    ),
                )
            })
            .child(tree)
            .when_some(picker_overlay, |d, pop| {
                d.child(
                    div()
                        .absolute()
                        .left_2p5()
                        .right_2p5()
                        .bottom(px(50.))
                        .child(pop),
                )
            })
            .child(
                div().px_2p5().pt_2().child(tip(
                    cell("new-chat-btn")
                        .w_full()
                        .h(px(36.))
                        .bg(rgb(MINT))
                        .text_color(rgb(GREEN))
                        .justify_center()
                        .font_weight(FontWeight::MEDIUM)
                        .text_size(px(13.))
                        .child(icon(I::Plus, 15.))
                        .child("新对话")
                        .on_click(cx.listener(|this, _, _, cx| {
                            this.new_chat_picker = !this.new_chat_picker;
                            cx.notify();
                        })),
                    "新建无项目对话或选择已有项目新建对话",
                )),
            )
    }
}

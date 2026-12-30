use super::*;

fn rule() -> Div {
    div().h(px(1.)).w_full().bg(rgb(LINE)).flex_shrink_0()
}

fn toggle(id: &str, title: &str, on: bool, msg: Value) -> Stateful<Div> {
    action(id.to_owned(), msg)
        .h(px(46.))
        .justify_between()
        .child(label(title.to_owned(), 14., INK))
        .child(
            h_flex()
                .rounded_full()
                .px(px(3.))
                .w(px(37.))
                .h(px(21.))
                .bg(rgb(if on { GREEN } else { 0xcdd6da }))
                .when(on, |d| d.justify_end())
                .child(div().rounded_full().size(px(15.)).bg(rgb(WHITE))),
        )
}

fn chip_rows(lbl: &str, items: Vec<(usize, Stateful<Div>)>, max_units: usize) -> Div {
    let mut stack = v_flex().flex_1().min_w_0().gap_1();
    let mut current = h_flex().gap_1();
    let mut used = 0usize;
    let mut count = 0usize;
    for (w, it) in items {
        let cost = w.max(4) + 4;
        if count > 0 && used + cost > max_units {
            stack = stack.child(current);
            current = h_flex().gap_1();
            used = 0;
            count = 0;
        }
        current = current.child(it);
        used += cost;
        count += 1;
    }
    if count > 0 {
        stack = stack.child(current);
    }
    h_flex()
        .w_full()
        .pl(px(55.))
        .items_start()
        .gap_2()
        .pb_1()
        .child(label(lbl.to_owned(), 12., SOFT).w(px(30.)).pt_1().flex_shrink_0())
        .child(stack)
}

fn title(name: &str) -> Div {
    label(name.to_owned(), 15., INK)
        .font_weight(FontWeight::SEMIBOLD)
        .mt_3()
        .mb_1()
}

impl Desk {
    pub(super) fn panel(&self, cx: &Context<Self>) -> AnyElement {
        let st = &self.model.info;
        let mut body = v_flex()
            .w_full()
            .max_w(px(900.))
            .gap_2()
            .py_5()
            .px_6()
            .flex_shrink_0();

        match self.page.as_str() {
            "team" => {
                for e in rows(st, "members") {
                    let id = s(e, "id");
                    let eng = s(e, "engine");
                    let cli_ok = yes(e, "cli_available");
                    let cli_st = s(e, "cli_status");
                    let mut row = h_flex().gap_3().py_2().child(avatar(e, 44.)).child(
                        v_flex()
                            .flex_1()
                            .min_w_0()
                            .gap_1()
                            .child(
                                h_flex()
                                    .gap_2()
                                    .child(label(s(e, "name"), 16., INK).font_weight(FontWeight::SEMIBOLD))
                                    .when(!cli_st.is_empty(), |d| {
                                        d.child(
                                            div()
                                                .px_2()
                                                .py_0p5()
                                                .rounded(px(5.))
                                                .bg(rgb(if cli_ok { MINT } else { 0xfff0ef }))
                                                .text_size(px(11.))
                                                .text_color(rgb(if cli_ok { GREEN } else { RED }))
                                                .child(cli_st),
                                        )
                                    }),
                            )
                            .child(label(s(e, "role"), 13., SOFT).truncate()),
                    );
                    if matches!(eng.as_str(), "codex" | "antigravity" | "deepseek") {
                        let qobj = &st["quotas"][&eng];
                        let loading = rows(st, "quota_loading")
                            .iter()
                            .any(|x| x.as_str() == Some(eng.as_str()));
                        row = row.child(quota_battery(
                            format!("team-bat-{id}"),
                            eng.clone(),
                            qobj,
                            loading,
                            cx,
                        ));
                    }
                    row = row.child(
                        cell(format!("edit{id}"))
                            .child(icon(I::Settings2, 16.))
                            .child("编辑")
                            .on_click(cx.listener({
                                let eid = id.clone();
                                move |this, _, w, cx| this.edit(&eid, w, cx)
                            })),
                    );
                    if eng == "custom" {
                        row = row.child(
                            action(format!("delemp{id}"), json!({"op": "delete_employee", "arg": id}))
                                .text_color(rgb(RED))
                                .child("删除"),
                        );
                    }
                    row = row.child(
                        action(format!("enable{id}"), json!({"op": "enable", "arg": id}))
                            .child(if yes(e, "enabled") { "已启用" } else { "已停用" })
                            .when(yes(e, "enabled"), |d| d.bg(rgb(MINT)).text_color(rgb(GREEN))),
                    );
                    body = body.child(row);

                    // Models for all 4 harnesses (real local configs + dynamic probes)
                    let conf_m = s(e, "configured_model");
                    let def_m = s(e, "default_model");
                    let def_eff = s(e, "default_effort");
                    let supports_fast = yes(e, "supports_fast");
                    let model_chips: Vec<(usize, Stateful<Div>)> = rows(e, "models")
                        .iter()
                        .filter_map(Value::as_str)
                        .enumerate()
                        .map(|(i, model)| {
                            let is_def = model == "默认";
                            let active = (is_def && conf_m.is_empty()) || conf_m == model;
                            let display = if is_def && !def_m.is_empty() {
                                format!("跟随本机 ({def_m})")
                            } else {
                                model.to_owned()
                            };
                            let w = display.chars().map(|c| if c.is_ascii() { 1 } else { 2 }).sum();
                            (
                                w,
                                action(
                                    format!("model{id}{i}"),
                                    json!({"op": "employee", "arg": id, "model": if is_def { "" } else { model }}),
                                )
                                .h(px(26.))
                                .child(display)
                                .when(active, |d| d.text_color(rgb(GREEN)).bg(rgb(MINT))),
                            )
                        })
                        .collect();
                    body = body.child(chip_rows("模型", model_chips, 78));

                    // Dynamic per-model efforts + Codex Fast
                    let efforts = rows(e, "efforts");
                    if !efforts.is_empty() || (eng == "codex" && supports_fast) {
                        let cur_eff = s(e, "configured_effort");
                        let mut eff_chips: Vec<(usize, Stateful<Div>)> = Vec::new();
                        if !efforts.is_empty() {
                            let def_lbl = if def_eff.is_empty() {
                                "跟随默认".to_owned()
                            } else {
                                format!("跟随默认 ({def_eff})")
                            };
                            let dw = def_lbl.chars().map(|c| if c.is_ascii() { 1 } else { 2 }).sum();
                            eff_chips.push((
                                dw,
                                action(format!("edef{id}"), json!({"op": "employee", "arg": id, "effort": ""}))
                                    .h(px(26.))
                                    .when(cur_eff.is_empty(), |d| d.text_color(rgb(GREEN)).bg(rgb(MINT)))
                                    .child(def_lbl),
                            ));
                            for (i, opt) in efforts.iter().filter_map(Value::as_str).enumerate() {
                                eff_chips.push((
                                    opt.len(),
                                    action(format!("e{id}{i}"), json!({"op": "employee", "arg": id, "effort": opt}))
                                        .h(px(26.))
                                        .child(opt.to_owned())
                                        .when(cur_eff == opt, |d| d.text_color(rgb(GREEN)).bg(rgb(MINT))),
                                ));
                            }
                        }
                        if eng == "codex" && supports_fast {
                            let spd = s(e, "speed");
                            for (val, lbl) in [("", "速度跟随"), ("default", "标准"), ("fast", "Fast")] {
                                eff_chips.push((
                                    lbl.chars().map(|c| if c.is_ascii() { 1 } else { 2 }).sum(),
                                    action(format!("speed{id}{val}"), json!({"op": "employee", "arg": id, "codex_speed": val}))
                                        .h(px(26.))
                                        .when(spd == val, |d| d.text_color(rgb(GREEN)).bg(rgb(MINT)))
                                        .child(lbl),
                                ));
                            }
                        }
                        body = body.child(chip_rows("推理", eff_chips, 78));
                    }
                    // Permission Mode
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
                            action(format!("perm{id}{val}"), json!({"op": "employee", "arg": id, "permission": val}))
                                .h(px(26.))
                                .when(cur_perm == val, |d| d.text_color(rgb(GREEN)).bg(rgb(MINT)))
                                .child(lbl),
                        )
                    })
                    .collect();
                    body = body.child(chip_rows("权限", perm_chips, 78)).child(rule());
                }
            }
            "external" => {
                let mut pills = h_flex().gap_1();
                for (eng, lbl) in [
                    ("all", "全部"),
                    ("codex", "Codex"),
                    ("antigravity", "Antigravity"),
                    ("claude", "Claude"),
                ] {
                    let active = self.ext_engine == eng;
                    pills = pills.child(
                        cell(format!("ext-eng-{eng}"))
                            .h(px(28.))
                            .when(active, |d| d.bg(rgb(MINT)).text_color(rgb(GREEN)))
                            .child(lbl)
                            .on_click(cx.listener(move |this, _, _, cx| {
                                this.ext_engine = eng.into();
                                send(json!({"op": "external", "engine": eng, "arg": this.ext_search.read(cx).value().to_string()}));
                                cx.notify();
                            })),
                    );
                }
                body = body
                    .child(
                        h_flex()
                            .w_full()
                            .gap_2()
                            .child(
                                div().flex_1().min_w(px(360.)).child(
                                    Input::new(&self.ext_search)
                                        .prefix(icon(I::Search, 15.))
                                        .cleanable(true),
                                ),
                            )
                            .child(
                                cell("ext-search")
                                    .bg(rgb(MINT))
                                    .text_color(rgb(GREEN))
                                    .child("搜索")
                                    .on_click(cx.listener(|this, _, _, cx| {
                                        send(json!({"op": "external", "engine": this.ext_engine, "arg": this.ext_search.read(cx).value().to_string()}));
                                    })),
                            )
                            .child(tip(
                                cell("ext-refresh")
                                    .w(px(32.))
                                    .px_0()
                                    .justify_center()
                                    .child(refresh_icon(15.))
                                    .on_click(cx.listener(|this, _, _, cx| {
                                        send(json!({"op": "external", "engine": this.ext_engine, "arg": this.ext_search.read(cx).value().to_string(), "refresh": true}));
                                    })),
                                "重新扫描本机历史对话",
                            )),
                    )
                    .child(pills);
                if self.model.result.is_null() {
                    body = body.child(label("正在读取 Codex / Antigravity / Claude 本地记录…", 13., SOFT));
                }
                if self.model.result["total"] == 0 {
                    body = body.child(label("没有匹配的本地历史记录", 13., SOFT));
                }
                for (i, g) in rows(&self.model.result, "projects").iter().enumerate() {
                    body = body.child(title(&format!(
                        "{}  ·  {}",
                        s(g, "name"),
                        s(g, "engine").to_uppercase()
                    )));
                    if !s(g, "workdir").is_empty() {
                        body = body.child(label(s(g, "workdir"), 11., SOFT));
                    }
                    for (j, c) in rows(g, "conversations").iter().enumerate() {
                        let res_tag = if yes(c, "native_resumable") { "原生续聊" } else { "导入续聊" };
                        body = body.child(
                            action(format!("imp{i}-{j}"), json!({"op": "import", "item": c}))
                                .h(px(38.))
                                .child(icon(I::SquareTerminal, 15.))
                                .child(label(s(c, "title"), 13., INK).truncate().flex_1())
                                .child(label(s(c, "source_label"), 11., SOFT))
                                .child(label(res_tag, 11., GREEN))
                                .child(label(s(c, "time_short"), 11., SOFT))
                                .child(icon(I::ArrowRight, 14.)),
                        );
                    }
                    body = body.child(rule());
                }
            }
            "mobile" => {
                let remote_on = yes(st, "remote");
                let tunnel_mode = s(st, "tunnel_mode");
                let tunnel_active = yes(st, "tunnel_active");
                let tunnel_status = s(st, "tunnel_status");
                let tunnel_error = s(st, "tunnel_error");
                let lan_url = s(st, "lan_url");
                let wan_url = s(st, "wan_url");
                let pair_code = s(st, "pair_code");
                let qr_payload = s(st, "qr_payload");

                body = body
                    .child(toggle("remote", "开启手机 App 远程服务", remote_on, json!({"op": "mobile"})))
                    .child(toggle(
                        "full-files",
                        "允许已配对设备浏览项目以外的电脑文件",
                        yes(st, "full_files"),
                        json!({"op": "setting", "arg": "native_full_files"}),
                    ));

                // 3-mode tunnel selector
                let mut mrow = h_flex().gap_2().child(label("公网模式", 13., SOFT));
                for (val, lbl) in [
                    ("auto", "免费公网隧道（零配置）"),
                    ("ssh", "自建 VPS SSH 隧道"),
                    ("fixed", "固定远程地址"),
                ] {
                    mrow = mrow.child(
                        action(format!("tmode-{val}"), json!({"op": "tunnel_mode", "arg": val}))
                            .when(tunnel_mode == val || (tunnel_mode.is_empty() && val == "auto"), |d| {
                                d.bg(rgb(MINT)).text_color(rgb(GREEN))
                            })
                            .child(lbl),
                    );
                }
                body = body
                    .child(mrow)
                    .child(
                        h_flex().gap_2().child(
                            cell("edit-remote-cfg")
                                .child(icon(I::Settings2, 14.))
                                .child("配置固定地址 / SSH 参数")
                                .on_click(cx.listener(|this, _, w, cx| this.edit("settings", w, cx))),
                        ),
                    );

                if remote_on {
                    if !tunnel_status.is_empty() || !tunnel_error.is_empty() {
                        body = body.child(
                            v_flex()
                                .p_3()
                                .rounded(px(8.))
                                .bg(rgb(if tunnel_error.is_empty() { MINT } else { 0xfff6e5 }))
                                .gap_1()
                                .when(!tunnel_status.is_empty(), |d| {
                                    d.child(label(format!("隧道状态：{tunnel_status}（每 45 秒自动健康探活与断线重建）"), 12., if tunnel_active { GREEN } else { INK }))
                                })
                                .when(!tunnel_error.is_empty(), |d| {
                                    d.child(label(tunnel_error.clone(), 12., RED))
                                }),
                        );
                    }
                    let qr = s(st, "qr");
                    if !qr.is_empty() {
                        let copy_payload = qr_payload.clone();
                        body = body.child(
                            h_flex()
                                .gap_5()
                                .py_2()
                                .child(img(PathBuf::from(qr)).size(px(220.)))
                                .child(
                                    v_flex()
                                        .flex_1()
                                        .min_w_0()
                                        .gap_2()
                                        .child(
                                            h_flex()
                                                .gap_2()
                                                .child(title("手机扫码配对"))
                                                .when(!pair_code.is_empty(), |d| {
                                                    d.child(
                                                        div()
                                                            .px_2()
                                                            .py_0p5()
                                                            .rounded(px(6.))
                                                            .bg(rgb(MINT))
                                                            .text_size(px(13.))
                                                            .font_weight(FontWeight::BOLD)
                                                            .text_color(rgb(GREEN))
                                                            .child(format!("配对码 {pair_code}")),
                                                    )
                                                }),
                                        )
                                        .when(!lan_url.is_empty(), |d| d.child(label(format!("局域网：{lan_url}"), 11., SOFT).truncate()))
                                        .when(!wan_url.is_empty(), |d| d.child(label(format!("公网：{wan_url}"), 11., GREEN).truncate()))
                                        .child(
                                            h_flex()
                                                .flex_wrap()
                                                .gap_2()
                                                .child(action("change-qr", json!({"op": "qr"})).child("刷新配对码"))
                                                .child(
                                                    action("tunnel", json!({"op": "tunnel"}))
                                                        .bg(rgb(MINT))
                                                        .text_color(rgb(GREEN))
                                                        .child(if tunnel_active || !tunnel_status.is_empty() {
                                                            "停止公网隧道"
                                                        } else {
                                                            "启动公网隧道"
                                                        }),
                                                )
                                                .child(action("restart-tunnel", json!({"op": "restart_tunnel"})).child("重建隧道"))
                                                .child(action("test-remote", json!({"op": "test_remote"})).child("测试连通"))
                                                .child(
                                                    cell("copy-qr")
                                                        .child(icon(I::Copy, 14.))
                                                        .child("复制配对信息")
                                                        .on_click(cx.listener(move |this, _, _, cx| {
                                                            cx.write_to_clipboard(ClipboardItem::new_string(copy_payload.clone()));
                                                            this.notice = "已复制配对 JSON 到剪贴板".into();
                                                            cx.notify();
                                                        })),
                                                ),
                                        ),
                                ),
                        );
                    }
                    // Pending pair requests with full hardware & Keystore fingerprint verification
                    for pair in rows(st, "pairs") {
                        let pid = s(pair, "id");
                        body = body.child(
                            v_flex()
                                .p_3()
                                .rounded(px(9.))
                                .bg(rgb(0xfff9eb))
                                .border_1()
                                .border_color(rgb(0xf2d99b))
                                .gap_1()
                                .child(label(format!("新配对请求：{} ({})", s(pair, "name"), s(pair, "ip")), 14., INK).font_weight(FontWeight::SEMIBOLD))
                                .child(label(format!("设备硬件：{}  ·  Android ID: {}", s(pair, "hardware"), s(pair, "android_id")), 12., SOFT))
                                .child(label(format!("Keystore 公钥指纹：{}", s(pair, "fingerprint")), 12., INK))
                                .child(
                                    h_flex()
                                        .gap_2()
                                        .pt_1()
                                        .child(
                                            action(format!("yes{pid}"), json!({"op": "pair", "arg": pid, "approve": true}))
                                                .bg(rgb(MINT))
                                                .text_color(rgb(GREEN))
                                                .child("批准信任"),
                                        )
                                        .child(
                                            action(format!("deny{pid}"), json!({"op": "pair", "arg": pid, "approve": false}))
                                                .text_color(rgb(RED))
                                                .child("拒绝"),
                                        ),
                                ),
                        );
                    }
                }
                body = body.child(rule()).child(title("已配对设备"));
                if rows(st, "devices").is_empty() {
                    body = body.child(label("暂无已配对手机设备", 13., SOFT));
                }
                for dev in rows(st, "devices") {
                    let did = s(dev, "id");
                    let online = yes(dev, "online");
                    let trusted = s(dev, "status") == "trusted";
                    body = body.child(
                        h_flex()
                            .py_2()
                            .gap_2()
                            .child(div().rounded_full().size(px(8.)).bg(rgb(if online { GREEN } else { 0xcbd5d9 })))
                            .child(
                                v_flex()
                                    .flex_1()
                                    .min_w_0()
                                    .gap_0p5()
                                    .child(label(
                                        format!("{}{}", s(dev, "name"), if trusted { "" } else { "（已吊销）" }),
                                        14.,
                                        if trusted { INK } else { SOFT },
                                    ))
                                    .child(label(
                                        format!("{} · {} · 指纹 {}", s(dev, "hardware"), s(dev, "last_seen"), s(dev, "key_fingerprint")),
                                        11.,
                                        SOFT,
                                    ).truncate()),
                            )
                            .when(trusted, |d| {
                                d.child(
                                    action(format!("revoke{did}"), json!({"op": "revoke", "arg": did}))
                                        .text_color(rgb(AMBER))
                                        .child("吊销"),
                                )
                            })
                            .when(!trusted, |d| {
                                d.child(
                                    action(format!("restore{did}"), json!({"op": "restore_device", "arg": did}))
                                        .text_color(rgb(GREEN))
                                        .child("恢复"),
                                )
                            })
                            .child(
                                action(format!("deldev{did}"), json!({"op": "delete_device", "arg": did}))
                                    .text_color(rgb(RED))
                                    .child("删除"),
                            ),
                    );
                }
            }
            _ => {
                let data_dir = s(st, "data_dir");
                let ws_dir = s(st, "workspaces_dir");
                body = body
                    .child(
                        h_flex()
                            .gap_3()
                            .py_2()
                            .child(user_avatar_el(st, 48.))
                            .child(
                                v_flex()
                                    .flex_1()
                                    .child(label(s(st, "user"), 16., INK).font_weight(FontWeight::SEMIBOLD))
                                    .child(label("用户头像与个人配置", 12., SOFT)),
                            )
                            .child(
                                cell("edit-prefs-top")
                                    .child(icon(I::Settings2, 15.))
                                    .child("修改昵称 / 头像 / 代理")
                                    .on_click(cx.listener(|this, _, w, cx| this.edit("settings", w, cx))),
                            ),
                    )
                    .child(rule())
                    .child(title("对话"))
                    .child(toggle("simulation_mode", "模拟模式", yes(st, "simulation"), json!({"op": "setting", "arg": "simulation_mode"})))
                    .child(toggle("use_session_resume", "继续上次 CLI 会话", yes(st, "resume"), json!({"op": "setting", "arg": "use_session_resume"})))
                    .child(toggle("desktop_notify", "桌面回复与审批通知", yes(st, "notify"), json!({"op": "setting", "arg": "desktop_notify"})))
                    .child(rule())
                    .child(title("目录与高级"))
                    .child(
                        h_flex()
                            .gap_2()
                            .child(
                                action("open-data", json!({"op": "open_path", "arg": data_dir}))
                                    .child(icon(I::FolderOpen, 15.))
                                    .child("打开数据目录"),
                            )
                            .child(
                                action("open-ws", json!({"op": "open_path", "arg": ws_dir}))
                                    .child(icon(I::FolderOpen, 15.))
                                    .child("打开工作区目录"),
                            )
                            .child(
                                cell("edit-prefs")
                                    .child(icon(I::Settings2, 15.))
                                    .child("代理及远程接入配置")
                                    .on_click(cx.listener(|this, _, w, cx| this.edit("settings", w, cx))),
                            ),
                    )
                    .when(!yes(st, "tray"), |d| {
                        d.child(label("当前无系统托盘。关闭窗口后后台继续运行，再次启动可唤回。", 13., SOFT))
                    })
                    .child(rule())
                    .child(
                        action("quit", json!({"op": "quit"}))
                            .text_color(rgb(RED))
                            .child("退出 AI 员工群"),
                    );
            }
        }
        v_flex()
            .id(SharedString::from(format!("page-{}", self.page)))
            .overflow_y_scrollbar()
            .items_center()
            .size_full()
            .min_h_0()
            .child(body)
            .into_any_element()
    }
}

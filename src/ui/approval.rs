use super::*;

impl Desk {
    pub(super) fn request(&self, cx: &Context<Self>) -> AnyElement {
        let all_reqs = rows(&self.model.info, "requests");
        let req = &all_reqs[0];
        let id = s(req, "id");
        let conv_title = s(req, "conversation_title");
        let emp_name = s(req, "employee_name");
        let title = s(req, "title");
        let tool = s(req, "tool_name");
        let header_txt = if conv_title.is_empty() {
            format!("{emp_name} · {title}")
        } else {
            format!("{conv_title} · {emp_name} · {title}")
        };
        let mut card = v_flex()
            .id("approval")
            .max_h(px(268.))
            .overflow_y_scrollbar()
            .gap_2()
            .bg(rgb(0xfff9eb))
            .border_t_1()
            .border_color(rgb(0xf2d99b))
            .p_3()
            .child(
                h_flex()
                    .gap_2()
                    .child(icon(I::Bell, 16.))
                    .child(label(header_txt.clone(), 14., INK).font_weight(FontWeight::SEMIBOLD).flex_1())
                    .when(!tool.is_empty(), |d| d.child(label(tool, 11., SOFT)))
                    .when(all_reqs.len() > 1, |d| {
                        d.child(label(format!("待处理 {}", all_reqs.len()), 11., AMBER))
                    })
                    .child(
                        action("reject", json!({"op": "answer", "arg": id, "cancelled": true}))
                            .child("取消"),
                    ),
            );
        for key in ["summary", "detail"] {
            if !s(req, key).is_empty() {
                card = card.child(
                    label(s(req, key), if key == "summary" { 13. } else { 12. }, if key == "summary" { INK } else { SOFT }),
                );
            }
        }
        if req["kind"] == "approval" {
            let mut row = h_flex().flex_wrap().gap_2();
            for (i, o) in rows(req, "options").iter().enumerate() {
                let kind = s(o, "kind");
                let is_deny = matches!(kind.as_str(), "deny" | "cancel");
                let is_allow = matches!(kind.as_str(), "allow" | "allow_session");
                row = row.child(
                    action(
                        format!("opt{i}"),
                        json!({"op": "answer", "arg": id, "option_id": o["id"], "kind": o["kind"], "label": o["label"]}),
                    )
                    .when(is_allow, |d| d.bg(rgb(MINT)).text_color(rgb(GREEN)))
                    .when(is_deny, |d| d.text_color(rgb(RED)))
                    .child(label(s(o, "label"), 13., if is_deny { RED } else { GREEN }).font_weight(FontWeight::MEDIUM)),
                );
            }
            card = card.child(row);
        } else {
            let qs = rows(req, "questions");
            if let Some(q) = qs.get(self.question) {
                let key = s(q, "id");
                let many = yes(q, "multi_select");
                let last = self.question + 1 >= qs.len();
                let mut choices = v_flex().gap_1();
                for (i, o) in rows(q, "options").iter().enumerate() {
                    let k = key.clone();
                    let txt = s(o, "label");
                    let picked = rows(&self.answers, &key).iter().any(|a| a == &txt);
                    choices = choices.child(
                        cell(format!("qopt{i}"))
                            .when(picked, |d| d.bg(rgb(MINT)).text_color(rgb(GREEN)))
                            .child(if many {
                                if picked { "☑ " } else { "☐ " }
                            } else if picked {
                                "● "
                            } else {
                                "○ "
                            })
                            .child(txt.clone())
                            .child(label(s(o, "description"), 12., SOFT).truncate())
                            .on_click(cx.listener(move |this, _, _, cx| {
                                let mut arr = rows(&this.answers, &k).to_vec();
                                if !many {
                                    arr.clear();
                                }
                                if picked {
                                    arr.retain(|v| v != &txt);
                                } else {
                                    arr.push(json!(txt));
                                }
                                this.answers[&k] = Value::Array(arr);
                                cx.notify();
                            })),
                    );
                }
                let mut qcard = v_flex()
                    .id("approval-q")
                    .max_h(px(280.))
                    .overflow_y_scrollbar()
                    .gap_2()
                    .bg(rgb(0xfff9eb))
                    .border_t_1()
                    .border_color(rgb(0xf2d99b))
                    .p_3()
                    .child(
                        h_flex()
                            .gap_2()
                            .child(icon(I::Bell, 16.))
                            .child(label(header_txt.clone(), 14., INK).font_weight(FontWeight::SEMIBOLD).flex_1())
                            .when(qs.len() > 1, |d| {
                                d.child(label(format!("第 {}/{} 题", self.question + 1, qs.len()), 12., SOFT))
                            })
                            .child(
                                action("reject-q", json!({"op": "answer", "arg": id, "cancelled": true}))
                                    .child("取消"),
                            ),
                    )
                    .child(label(s(q, "question"), 14., INK))
                    .when(!s(q, "detail").is_empty(), |d| d.child(label(s(q, "detail"), 12., SOFT)))
                    .child(choices);
                if yes(q, "allow_other") || rows(q, "options").is_empty() || yes(q, "isOther") {
                    qcard = qcard.child(Input::new(&self.answer));
                }
                let mut nav = h_flex().gap_2().justify_end();
                if self.question > 0 {
                    nav = nav.child(
                        cell("prev-q").child("上一题").on_click(cx.listener(|this, _, w, cx| {
                            this.question = this.question.saturating_sub(1);
                            let masked = yes(
                                &this.model.info["requests"][0]["questions"][this.question],
                                "is_secret",
                            );
                            this.answer.update(cx, |a, cx| {
                                a.set_value("", w, cx);
                                a.set_masked(masked, w, cx);
                            });
                            cx.notify();
                        })),
                    );
                }
                nav = nav.child(
                    cell("submit-answer")
                        .bg(rgb(MINT))
                        .text_color(rgb(GREEN))
                        .child(if last { "提交回答" } else { "下一题" })
                        .on_click(cx.listener(move |this, _, w, cx| {
                            let val = this.answer.read(cx).value().trim().to_string();
                            if !val.is_empty() {
                                // Append other text instead of overwriting multi-select choices!
                                let mut arr = rows(&this.answers, &key).to_vec();
                                if !many {
                                    arr.clear();
                                }
                                if !arr.iter().any(|x| x == &val) {
                                    arr.push(json!(val));
                                }
                                this.answers[&key] = Value::Array(arr);
                            }
                            if rows(&this.answers, &key).is_empty() {
                                return;
                            }
                            this.answer.update(cx, |a, cx| a.set_value("", w, cx));
                            if last {
                                send(json!({"op": "answer", "arg": id, "answers": this.answers}));
                                this.answers = json!({});
                            } else {
                                this.question += 1;
                                let masked = yes(
                                    &this.model.info["requests"][0]["questions"][this.question],
                                    "is_secret",
                                );
                                this.answer.update(cx, |a, cx| a.set_masked(masked, w, cx));
                            }
                            cx.notify();
                        })),
                );
                return qcard.child(nav).into_any_element();
            }
        }
        card.into_any_element()
    }
}

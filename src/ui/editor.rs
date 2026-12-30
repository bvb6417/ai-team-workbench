use super::*;

pub(super) struct Editor {
    pub target: String,
    pub fields: Vec<(String, String, Option<bool>, Entity<InputState>)>, // (key, label, picker_is_dir, state)
}

impl Desk {
    pub(super) fn edit(&mut self, target: &str, w: &mut Window, cx: &mut Context<Self>) {
        let st = &self.model.info;
        let mut fields = vec![];
        let def: Vec<(&str, &str, Option<bool>)> = match target {
            "settings" => vec![
                ("user_name", "我的昵称", None),
                ("user_avatar_path", "我的头像文件（留空用默认）", Some(false)),
                ("proxy_url", "CLI 代理地址（如 http://127.0.0.1:10808）", None),
                ("timeout_seconds", "超时秒数（0 表示不限）", None),
                ("remote_port", "本地手机服务端口（默认 18765）", None),
                ("remote_custom_url", "固定远程地址（https://... 或 Tailscale http://100.x:18765）", None),
                ("remote_ssh_target", "自建 VPS SSH 目标（如 ubuntu@1.2.3.4:22）", None),
                ("remote_ssh_key", "SSH 私钥文件路径", Some(false)),
                ("remote_ssh_remote_port", "VPS 远端监听端口（默认 18765）", None),
            ],
            "new_project" => vec![
                ("name", "项目名称（留空使用目录名）", None),
                ("workdir", "项目主目录（留空自动在工作区创建）", Some(true)),
            ],
            "new_employee" => vec![
                ("name", "自定义员工名称", None),
                ("role", "职责简介", None),
                ("executable", "CLI 可执行文件路径", Some(false)),
                ("custom_template", "参数模板（支持 {prompt} {cwd} {model}，留空走 stdin）", None),
                ("system_prompt", "工作提示词", None),
            ],
            "project" => vec![
                ("name", "项目名称", None),
                ("workdir", "主工作目录", Some(true)),
                ("description", "项目说明", None),
                ("max_relay_rounds", "接力轮数上限（0–5）", None),
            ],
            _ => vec![
                ("name", "员工名称", None),
                ("role", "职责", None),
                ("model", "模型 ID（留空跟随默认）", None),
                ("system_prompt", "工作提示词", None),
                ("executable", "CLI 可执行文件路径（留空自动探测）", Some(false)),
                ("extra_args", "附加 CLI 参数", None),
                ("api_key", "API Key（仅 DeepSeek 无本机凭据时需要）", None),
                ("avatar_path", "头像文件路径", Some(false)),
            ],
        };
        let empty_obj = json!({});
        let src = match target {
            "settings" => &st["prefs"],
            "project" => &st["project_config"],
            "new_project" | "new_employee" => &empty_obj,
            _ => &st["employee_config"][target],
        };
        for (key, name, picker) in def {
            let val = if src[key].is_number() {
                src[key].to_string()
            } else {
                s(src, key)
            };
            let field = cx.new(|cx| {
                InputState::new(w, cx)
                    .multi_line(key == "system_prompt")
                    .placeholder("未设置")
            });
            field.update(cx, |f, cx| f.set_value(val, w, cx));
            fields.push((key.to_owned(), name.to_owned(), picker, field));
        }
        self.editor = Some(Editor {
            target: target.into(),
            fields,
        });
        self.notice.clear();
        cx.notify();
    }

    fn pick_for_field(&mut self, idx: usize, is_dir: bool, w: &mut Window, cx: &mut Context<Self>) {
        let Some(field)=self.editor.as_ref().and_then(|ed|ed.fields.get(idx)).map(|f|f.3.clone()) else{return};
        let rx=native::pick(w,cx,is_dir,false);
        cx.spawn_in(w,async move|this,cx|{
            let result=rx.await;
            let _=this.update_in(cx,|this,w,cx|{
                match result{
                    Ok(paths)=>if let Some(p)=paths.first(){
                        field.update(cx,|a,cx|a.set_value(p.to_string_lossy().into_owned(),w,cx));
                    },
                    Err(e)=>this.notice=format!("文件选择失败：{e}"),
                }
                cx.notify();
            });
        }).detach();
    }

    pub(super) fn form(&self, cx: &Context<Self>) -> AnyElement {
        let ed = self.editor.as_ref().unwrap();
        let heading = match ed.target.as_str() {
            "settings" => "偏好与远程接入配置",
            "project" => "编辑项目",
            "new_project" => "新建项目",
            "new_employee" => "添加自定义员工",
            _ => "编辑员工",
        };
        let mut fields = v_flex()
            .max_w(px(780.))
            .w_full()
            .gap_4()
            .py_5()
            .px_6()
            .flex_shrink_0();
        for (idx, (key, name, picker, state)) in ed.fields.iter().enumerate() {
            let input_el = Input::new(state).h(if key == "system_prompt" {
                px(112.)
            } else {
                px(34.)
            });
            let row = if let Some(is_dir) = *picker {
                h_flex()
                    .gap_2()
                    .child(div().flex_1().child(input_el))
                    .child(
                        cell(format!("pick-f-{idx}"))
                            .bg(rgb(LIGHT))
                            .child(icon(if is_dir { I::FolderOpen } else { I::File }, 15.))
                            .child("选择")
                            .on_click(cx.listener(move |this, _, w, cx| {
                                this.pick_for_field(idx, is_dir, w, cx);
                            })),
                    )
                    .into_any_element()
            } else {
                input_el.into_any_element()
            };
            fields = fields.child(
                v_flex()
                    .gap_2()
                    .child(label(name.clone(), 13., SOFT))
                    .child(row),
            );
        }
        let _ = heading;
        v_flex()
            .id("fields")
            .overflow_y_scrollbar()
            .items_center()
            .size_full()
            .min_h_0()
            .child(fields)
            .into_any_element()
    }
}

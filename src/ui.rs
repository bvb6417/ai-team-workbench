use crate::{
    ipc::{self, send},
    state::*,
};
use gpui::{prelude::*, *};
use gpui_component::{
    Icon, IconName as I, TitleBar, h_flex,
    input::{Input, InputEvent, InputState},
    scroll::ScrollableElement,
    v_flex,
};
use serde_json::{Value, json};
use std::path::PathBuf;

mod approval;
mod chat;
mod chrome;
mod editor;
mod files;
pub(crate) mod native;
mod nav;
mod panels;
mod preview;
mod shortcuts;
#[cfg(windows)]
mod video;

const INK: u32 = 0x1a2a35;
const SOFT: u32 = 0x657583;
const LINE: u32 = 0xe3e9eb;
const GREEN: u32 = 0x008667;
const MINT: u32 = 0xe1f4ed;
const LIGHT: u32 = 0xf4f7f8;
const WHITE: u32 = 0xffffff;
const RED: u32 = 0xc0423b;
const AMBER: u32 = 0xd97706;

#[derive(Clone)]
pub(super) enum NavTarget {
    Project {
        id: String,
        name: String,
        pinned: bool,
    },
    Conversation {
        id: String,
        title: String,
        pinned: bool,
    },
}

#[derive(Clone)]
pub(super) struct TextPopup {
    pub pos: Point<Pixels>,
    pub selected: String,
    pub selected_html: Option<String>,
    pub code: Option<String>,
    pub table: Option<String>,
    pub table_html_tsv: Option<(String, String)>,
    pub full_message: Option<String>,
    pub timeline_text: Option<String>,
}

fn label(t: impl Into<SharedString>, size: f32, color: u32) -> Div {
    div()
        .text_size(px(size))
        .text_color(rgb(color))
        .child(t.into())
}

fn icon(i: I, n: f32) -> Icon {
    Icon::new(i).size(px(n))
}

/// Crisp circular refresh glyph `⟳` (instead of curved `Redo` arrow).
pub(super) fn refresh_icon(size: f32) -> Div {
    h_flex()
        .items_center()
        .justify_center()
        .text_size(px(size))
        .line_height(px(size))
        .child("⟳")
}

/// Attach a clean hover tooltip to any icon-only or compact interactive element.
pub(super) fn tip(el: Stateful<Div>, text: &'static str) -> Stateful<Div> {
    el.tooltip(move |w, cx| gpui_component::tooltip::Tooltip::new(text).build(w, cx))
}

fn cell(id: impl Into<SharedString>) -> Stateful<Div> {
    h_flex()
        .id(id.into())
        .gap_2()
        .rounded(px(7.))
        .px_2()
        .h(px(31.))
        .cursor_pointer()
        .text_size(px(13.))
        .text_color(rgb(SOFT))
        .hover(|d| d.bg(rgb(0xe7eeef)).text_color(rgb(INK)))
}

fn action(id: impl Into<SharedString>, msg: Value) -> Stateful<Div> {
    cell(id).on_click(move |_, _, _| send(msg.clone()))
}

fn file_name(path: &str) -> String {
    std::path::Path::new(path)
        .file_name()
        .unwrap_or_default()
        .to_string_lossy()
        .into_owned()
}

fn avatar(e: &Value, n: f32) -> AnyElement {
    let path = s(e, "avatar");
    if !path.is_empty() && std::path::Path::new(&path).is_file() {
        img(PathBuf::from(path))
            .size(px(n))
            .rounded(px(n * 0.28))
            .flex_shrink_0()
            .into_any_element()
    } else {
        let init = s(e, "initials");
        if !init.is_empty() {
            h_flex()
                .justify_center()
                .size(px(n))
                .flex_shrink_0()
                .rounded(px(n * 0.28))
                .text_color(rgb(GREEN))
                .bg(rgb(MINT))
                .text_size(px((n * 0.36).max(10.)))
                .font_weight(FontWeight::SEMIBOLD)
                .child(init)
                .into_any_element()
        } else {
            h_flex()
                .justify_center()
                .size(px(n))
                .flex_shrink_0()
                .rounded(px(n * 0.28))
                .text_color(rgb(GREEN))
                .bg(rgb(MINT))
                .child(icon(I::User, n * 0.63))
                .into_any_element()
        }
    }
}

fn user_avatar_el(state: &Value, n: f32) -> AnyElement {
    let path = s(state, "user_avatar");
    if !path.is_empty() && std::path::Path::new(&path).is_file() {
        img(PathBuf::from(path))
            .size(px(n))
            .rounded(px(n * 0.28))
            .flex_shrink_0()
            .into_any_element()
    } else {
        h_flex()
            .justify_center()
            .size(px(n))
            .flex_shrink_0()
            .rounded(px(n * 0.28))
            .text_color(rgb(GREEN))
            .bg(rgb(MINT))
            .child(icon(I::User, n * 0.63))
            .into_any_element()
    }
}

/// Evict a decoded image from BOTH GPUI's GPU sprite atlas and CPU asset cache.
pub(super) fn evict_image(path: PathBuf, w: &mut Window, cx: &mut App) {
    let res = Resource::Path(std::sync::Arc::from(path));
    if let Some(Ok(data)) = w.get_asset::<ImgResourceLoader>(&res, cx) {
        let _ = w.drop_image(data);
    }
    cx.remove_asset::<ImgResourceLoader>(&res);
}

/// Compact quota / balance badge for chat composer chips & headers:
/// - Codex / Antigravity: BOTH `5h` and `7d` compact batteries (GPT Pro has no 5h limit -> `7d` only)
/// - DeepSeek: compact API balance pill (`¥16.08`)
pub(super) fn quota_battery(
    id: String,
    engine: String,
    qobj: &Value,
    loading: bool,
    cx: &Context<Desk>,
) -> Stateful<Div> {
    let eng_click = engine.clone();
    let tip_txt: &'static str = match engine.as_str() {
        "deepseek" => "点击查看 DeepSeek API 余额明细（缓存）",
        "codex" => "点击查看 Codex 账号额度明细（缓存）",
        "antigravity" => "点击查看 Antigravity 账号额度明细（缓存）",
        _ => "查看额度明细",
    };
    let base = tip(
        h_flex()
            .id(SharedString::from(id))
            .items_center()
            .gap(px(5.))
            .cursor_pointer()
            .flex_shrink_0()
            .on_mouse_down(MouseButton::Left, |_, _, cx| cx.stop_propagation())
            .on_click(cx.listener(move |this, _, _, cx| {
                cx.stop_propagation();
                let ename = rows(&this.model.info, "members")
                    .iter()
                    .find(|e| s(e, "engine") == eng_click)
                    .map(|e| s(e, "name"))
                    .unwrap_or_else(|| eng_click.clone());
                let cached = this.model.info["quotas"][&eng_click].clone();
                if cached["ok"] == true {
                    this.quota_modal = Some((eng_click.clone(), ename, cached));
                    // Cached snapshot opens immediately; only refresh when user clicks ⟳ manually!
                } else {
                    this.quota_modal = Some((eng_click.clone(), ename, json!({"loading": true})));
                    send(json!({"op": "quota", "arg": eng_click, "modal": true, "force": false}));
                }
                cx.notify();
            })),
        tip_txt,
    );

    if engine == "deepseek" {
        let ok = qobj["ok"] == true;
        let avail = qobj["is_available"].as_bool().unwrap_or(true);
        let total = qobj["total_balance"].as_f64();
        let (border_col, fill_col, text_col) = match (ok, avail, total) {
            (true, false, _) => (RED, 0xfecacau32, 0x8f1d18u32),
            (true, true, Some(v)) if v >= 10. => (0x0f8a65u32, 0xe1f4edu32, 0x0e4d3au32),
            (true, true, Some(v)) if v >= 2. => (AMBER, 0xfef3c7u32, 0x7c4a03u32),
            (true, true, Some(_)) => (RED, 0xfecacau32, 0x8f1d18u32),
            _ => (0xb6c4c9u32, 0xf1f5f7u32, SOFT),
        };
        let txt = if ok {
            let short = s(qobj, "balance_short");
            if !short.is_empty() {
                short
            } else {
                s(qobj, "balance_label")
            }
        } else if loading {
            "¥…".into()
        } else {
            "¥--".into()
        };
        return base.child(
            h_flex()
                .h(px(17.))
                .px(px(5.))
                .rounded(px(4.))
                .border_1()
                .border_color(rgb(border_col))
                .bg(rgb(fill_col))
                .items_center()
                .justify_center()
                .text_size(px(9.5))
                .font_weight(FontWeight::BOLD)
                .text_color(rgb(text_col))
                .child(txt),
        );
    }

    let mini_bat = |tag: &str, pct: Option<f32>, is_loading: bool| -> Div {
        let (border_col, fill_col, text_col) = match pct {
            Some(p) if p >= 50. => (0x0f8a65u32, 0xbfead9u32, 0x0e4d3au32),
            Some(p) if p >= 20. => (AMBER, 0xfde68au32, 0x7c4a03u32),
            Some(_) => (RED, 0xfecacau32, 0x8f1d18u32),
            None => (0xb6c4c9u32, 0xe8eef0u32, SOFT),
        };
        let fill_frac = pct.unwrap_or(0.).clamp(0., 100.) / 100.;
        let num_txt = match (pct, is_loading) {
            (Some(p), _) => format!("{}%", p.round() as i32),
            (None, true) => "…".into(),
            (None, false) => "--".into(),
        };
        h_flex()
            .items_center()
            .gap(px(2.))
            .when(!tag.is_empty(), |d| {
                d.child(
                    div()
                        .text_size(px(9.))
                        .font_weight(FontWeight::SEMIBOLD)
                        .text_color(rgb(text_col))
                        .child(tag.to_owned()),
                )
            })
            .child(
                h_flex()
                    .items_center()
                    .gap(px(1.))
                    .child(
                        div()
                            .relative()
                            .w(px(30.))
                            .h(px(15.5))
                            .rounded(px(3.5))
                            .border_1()
                            .border_color(rgb(border_col))
                            .bg(rgb(0xf4f7f8))
                            .overflow_hidden()
                            .child(
                                div()
                                    .absolute()
                                    .top_0()
                                    .bottom_0()
                                    .left_0()
                                    .bg(rgb(fill_col))
                                    .w(relative(fill_frac)),
                            )
                            .child(
                                h_flex()
                                    .relative()
                                    .size_full()
                                    .justify_center()
                                    .items_center()
                                    .text_size(px(9.))
                                    .font_weight(FontWeight::BOLD)
                                    .text_color(rgb(text_col))
                                    .child(num_txt),
                            ),
                    )
                    .child(
                        div()
                            .w(px(2.))
                            .h(px(6.5))
                            .rounded_r(px(1.5))
                            .bg(rgb(border_col)),
                    ),
            )
    };

    // Derive 5h & 7d percentages (supporting both newly cached pct_5h/pct_7d and legacy windows)
    let mut pct_5h = qobj["pct_5h"].as_f64().map(|v| v as f32);
    let mut pct_7d = qobj["pct_7d"].as_f64().map(|v| v as f32);
    for w in rows(qobj, "windows") {
        let Some(p) = w["percent"].as_f64().map(|v| v.clamp(0., 100.) as f32) else {
            continue;
        };
        let stg = s(w, "short_tag");
        let wname = s(w, "window");
        let tag = if !stg.is_empty() {
            stg
        } else {
            crate::tools::short_window_tag(&wname)
        };
        if tag == "5h" || wname.contains("5 小时") {
            if pct_5h.is_none_or(|cur| p < cur) {
                pct_5h = Some(p);
            }
        } else if tag == "7d" || tag == "周" || wname.contains("周") {
            if pct_7d.is_none_or(|cur| p < cur) {
                pct_7d = Some(p);
            }
        }
    }
    let min_pct = qobj["min_percent"].as_f64().map(|v| v as f32);
    let is_codex_pro = engine == "codex"
        && s(qobj, "plan_type")
            .to_ascii_lowercase()
            .starts_with("pro");

    if is_codex_pro {
        // GPT Pro has no 5h limit -> display only 7d battery!
        base.child(mini_bat("7d", pct_7d.or(min_pct), loading))
    } else if pct_5h.is_some() && pct_7d.is_some() {
        base.child(mini_bat("5h", pct_5h, false))
            .child(mini_bat("7d", pct_7d, false))
    } else if pct_7d.is_some() {
        base.child(mini_bat("7d", pct_7d, false))
    } else if pct_5h.is_some() {
        base.child(mini_bat("5h", pct_5h, false))
    } else {
        let fallback_tag = {
            let t = s(qobj, "min_tag");
            if t == "周" {
                "7d".to_owned()
            } else if !t.is_empty() {
                t
            } else {
                let ml = s(qobj, "min_label");
                if !ml.is_empty() {
                    crate::tools::short_window_tag(&ml)
                } else {
                    String::new()
                }
            }
        };
        base.child(mini_bat(&fallback_tag, min_pct, loading))
    }
}

/// Multi-window quota / balance panel helper (retained for optional embedded views).
#[allow(dead_code)]
pub(super) fn quota_windows_panel(
    id_prefix: &str,
    engine: &str,
    qobj: &Value,
    loading: bool,
    cx: &Context<Desk>,
) -> Div {
    let eng_refresh = engine.to_owned();
    let fetched = s(qobj, "fetched_time");
    let header_title = if engine == "deepseek" {
        if fetched.is_empty() {
            "API 余额".to_owned()
        } else {
            format!("API 余额 · {fetched}")
        }
    } else if fetched.is_empty() {
        "账号额度明细".to_owned()
    } else {
        format!("账号额度明细 · {fetched}")
    };

    let mut box_el = v_flex()
        .w_full()
        .min_w_0()
        .p_2p5()
        .gap_1p5()
        .rounded(px(8.))
        .bg(rgb(WHITE))
        .border_1()
        .border_color(rgb(0xe2eaec))
        .child(
            h_flex()
                .justify_between()
                .items_center()
                .gap_2()
                .child(
                    label(header_title, 11.5, SOFT)
                        .font_weight(FontWeight::SEMIBOLD),
                )
                .child(
                    cell(format!("{id_prefix}-ref"))
                        .h(px(22.))
                        .px_1p5()
                        .text_size(px(11.))
                        .text_color(rgb(GREEN))
                        .child(icon(I::Redo, 11.))
                        .child(if loading { "刷新中…" } else { "刷新" })
                        .on_click(cx.listener(move |_, _, _, cx| {
                            send(json!({"op": "quota", "arg": eng_refresh, "modal": false, "force": true}));
                            cx.notify();
                        })),
                ),
        );

    let wins = rows(qobj, "windows");
    if loading && wins.is_empty() && qobj["error"].is_null() {
        return box_el.child(label("正在获取最新额度数据…", 11.5, SOFT));
    }
    if let Some(err) = qobj["error"].as_str()
        && wins.is_empty()
    {
        return box_el.child(label(err.to_owned(), 11.5, RED));
    }
    if wins.is_empty() {
        return box_el.child(label("暂无缓存数据，点击右侧「刷新」获取", 11.5, SOFT));
    }

    // Determine whether multiple distinct groups exist (e.g., Antigravity Claude/Gemini vs Codex single group)
    let distinct_groups: std::collections::HashSet<String> = wins
        .iter()
        .map(|w| s(w, "group"))
        .filter(|g| !g.is_empty())
        .collect();
    let multi_group = distinct_groups.len() > 1;

    for w in wins {
        if yes(w, "is_balance") {
            let avail = w["is_available"].as_bool().unwrap_or(true);
            let amt = w["amount"].as_f64().unwrap_or(0.0);
            let val_col = if !avail || amt < 2.0 {
                RED
            } else if amt < 10.0 {
                AMBER
            } else {
                GREEN
            };
            box_el = box_el.child(
                h_flex()
                    .w_full()
                    .min_w_0()
                    .justify_between()
                    .items_center()
                    .gap_2()
                    .child(
                        h_flex()
                            .gap_2()
                            .items_center()
                            .child(
                                label(s(w, "group"), 12., INK)
                                    .font_weight(FontWeight::MEDIUM),
                            )
                            .child(
                                label(s(w, "remaining"), 14., val_col)
                                    .font_weight(FontWeight::BOLD),
                            ),
                    )
                    .child(
                        label(
                            format!("{} · {}", s(w, "detail"), s(w, "reset")),
                            11.,
                            SOFT,
                        )
                        .truncate(),
                    ),
            );
        } else {
            let pct = w["percent"].as_f64().unwrap_or(0.).clamp(0., 100.) as f32;
            let bar_col = if pct >= 50. {
                GREEN
            } else if pct >= 20. {
                AMBER
            } else {
                RED
            };
            let win_name = s(w, "window");
            let grp = s(w, "group");
            let full_lbl = if multi_group && !grp.is_empty() {
                format!("{grp} · {win_name}")
            } else {
                win_name
            };
            let reset_s = s(w, "reset");
            box_el = box_el.child(
                h_flex()
                    .w_full()
                    .min_w_0()
                    .items_center()
                    .gap_2()
                    .child(
                        div()
                            .w(px(if multi_group { 140. } else { 72. }))
                            .flex_shrink_0()
                            .overflow_hidden()
                            .child(
                                label(full_lbl, 11.5, INK)
                                    .font_weight(FontWeight::MEDIUM)
                                    .truncate(),
                            ),
                    )
                    .child(
                        div()
                            .flex_1()
                            .min_w(px(72.))
                            .h(px(7.))
                            .rounded_full()
                            .bg(rgb(0xe8eef0))
                            .overflow_hidden()
                            .child(
                                div()
                                    .h_full()
                                    .rounded_full()
                                    .bg(rgb(bar_col))
                                    .w(relative(pct / 100.)),
                            ),
                    )
                    .child(
                        label(s(w, "remaining"), 11.5, bar_col)
                            .font_weight(FontWeight::SEMIBOLD)
                            .w(px(38.))
                            .text_right()
                            .flex_shrink_0(),
                    )
                    .when(!reset_s.is_empty(), |d| {
                        d.child(
                            label(reset_s, 10.5, SOFT)
                                .w(px(96.))
                                .text_right()
                                .flex_shrink_0(),
                        )
                    }),
            );
        }
    }
    box_el
}

pub struct Desk {
    editor: Option<editor::Editor>,
    link_popup: Option<(Point<Pixels>, PathBuf)>,
    text_popup: Option<TextPopup>,
    nav_popup: Option<(Point<Pixels>, NavTarget)>,
    rename_modal: Option<(bool, String, String)>, // (is_project, id, heading)
    delete_modal: Option<(bool, String, String)>, // (is_project, id, display_name)
    hover_msg_ctx: Option<(String, Option<String>)>, // (full_msg_text, timeline_text)
    preview: Option<PathBuf>,
    preview_dim: Option<(u32, u32)>,
    preview_popup: Option<Point<Pixels>>,
    preview_backdrop_down: Option<Point<Pixels>>,
    preview_zoom: f32,
    pan: Point<Pixels>,
    grab: Option<Point<Pixels>>,
    video_mode: bool,
    #[cfg(windows)]
    player: Option<video::Player>,
    max_window: bool,
    compose_h: f32,
    drag_height: Option<(f32, f32)>,

    confirm: Option<String>,
    model: Store,
    page: String,
    notice: String,
    about_modal: bool,
    loaded_thumbs: std::collections::HashSet<PathBuf>,
    quota_modal: Option<(String, String, Value)>, // (engine, display_name, report)
    quick_emp: Option<String>,
    mention_open: bool,
    mention_query: String,
    mention_idx: usize,
    ext_engine: String,
    copied_id: Option<String>,
    draft: Entity<InputState>,
    nav_search: Entity<InputState>,
    ext_search: Entity<InputState>,
    field: Entity<InputState>,
    answer: Entity<InputState>,
    list: ListState,
    queue: bool,
    sidebar: bool,
    nav_flat: bool,
    new_chat_picker: bool,
    search_open: bool,
    sending: Option<(String, String)>,
    answers: Value,
    request_id: String,
    question: usize,
}

impl Desk {
    pub fn new(window: &mut Window, cx: &mut Context<Self>) -> Self {
        let draft = cx.new(|cx| {
            InputState::new(window, cx)
                .multi_line(true)
                .placeholder("输入消息，@ 选择员工")
        });
        let nav_search = cx.new(|cx| InputState::new(window, cx).placeholder("搜索项目、目录或对话"));
        let ext_search = cx.new(|cx| InputState::new(window, cx).placeholder("搜索本机历史对话"));
        let answer = cx.new(|cx| InputState::new(window, cx).placeholder("输入回答或补充说明"));
        let field = cx.new(|cx| InputState::new(window, cx).placeholder("输入新名称"));
        cx.subscribe(&nav_search, |_, _, _: &InputEvent, cx| cx.notify())
            .detach();
        cx.subscribe(&ext_search, |_, _, _: &InputEvent, cx| cx.notify())
            .detach();
        cx.subscribe(&draft, |this: &mut Self, _, ev: &InputEvent, cx| {
            if matches!(ev, InputEvent::Change) {
                this.sync_mention_popup(cx);
                cx.notify();
            }
        })
        .detach();
        cx.observe_window_activation(window, |_, w, _| {
            send(json!({"op": "focus", "arg": w.is_window_active()}))
        })
        .detach();
        let weak = cx.weak_entity();
        window.on_window_should_close(cx, move |w, cx| {
            let b = w.window_bounds();
            let (rect, maximized) = match b {
                WindowBounds::Windowed(r) => (r, false),
                WindowBounds::Maximized(r) => (r, true),
                WindowBounds::Fullscreen(r) => (r, true),
            };
            send(json!({
                "op": "save_bounds",
                "bounds": {
                    "x": f32::from(rect.origin.x),
                    "y": f32::from(rect.origin.y),
                    "w": f32::from(rect.size.width),
                    "h": f32::from(rect.size.height),
                    "maximized": maximized,
                }
            }));
            if let Some(view) = weak.upgrade() {
                view.read(cx).save_drafts(cx);
            }
            true
        });
        #[cfg(windows)]
        native::win::install(window);
        // Input's keymap runs before capture_key_down. Intercept the composer's
        // shortcuts before Enter and Paste can be consumed by the editor.
        let view = cx.weak_entity();
        let wid = window.window_handle().window_id();
        cx.intercept_keystrokes(move |ev, w, cx| {
            if w.window_handle().window_id() != wid {
                return;
            }
            let _ = view.update(cx, |this, cx| this.key(ev, w, cx));
        })
        .detach();
        let target = cx.weak_entity();
        cx.set_global(gpui_component::text::LocalLinkHandler(std::rc::Rc::new(
            move |url, button, position, w, cx| {
                if url.starts_with("https://")
                    || url.starts_with("http://")
                    || url.starts_with("mailto:")
                {
                    return false;
                }
                let clean = crate::tools::clean_link_path(url);
                target
                    .update(cx, |this, wcx| {
                        let path = PathBuf::from(&clean);
                        let link = if path.is_absolute() {
                            path
                        } else {
                            let p = PathBuf::from(s(&this.model.info, "directory")).join(path);
                            if p.is_file() || p.is_dir() {
                                p
                            } else {
                                rows(&this.model.info, "extra")
                                    .iter()
                                    .filter_map(Value::as_str)
                                    .map(|root| PathBuf::from(root).join(&clean))
                                    .find(|p| p.exists())
                                    .unwrap_or(p)
                            }
                        };
                        if !link.exists() {
                            return false;
                        }
                        if button == MouseButton::Right {
                            this.text_popup = None;
                            this.nav_popup = None;
                            this.link_popup = Some((position, link));
                            wcx.notify();
                        } else if button == MouseButton::Left {
                            if let Some(video) = files::media(&link) {
                                this.open_preview(link, video, w, wcx);
                            } else {
                                send(json!({"op": "open_path", "arg": link}));
                            }
                        }
                        true
                    })
                    .unwrap_or(false)
            },
        )));
        cx.set_global(gpui_component::text::LocalFileIconProvider(std::rc::Rc::new(
            |url| native::system_file_icon_render_image(url),
        )));
        let thumb_target = cx.weak_entity();
        cx.set_global(gpui_component::text::LocalThumbResolver(std::rc::Rc::new(
            move |url| {
                if url.starts_with("http://") || url.starts_with("https://") {
                    return None;
                }
                let clean = crate::tools::clean_link_path(url);
                let p = PathBuf::from(&clean);
                if !p.is_file() || files::media(&p) != Some(false) {
                    return None;
                }
                let data_dir = std::env::var_os("TEAM_DATA_DIR")
                    .map(PathBuf::from)
                    .or_else(|| {
                        let _ = &thumb_target;
                        p.parent().map(PathBuf::from)
                    })?;
                Some(files::thumb_path(&p, &data_dir, 480, 320))
            },
        )));
        cx.set_global(gpui_component::text::LocalMathMlConverter(std::rc::Rc::new(
            |latex, display| crate::math::latex_to_mathml(latex, display),
        )));
        cx.set_global(gpui_component::text::LocalCopyHandler(std::rc::Rc::new(
            |plain, html_opt, w, cx| {
                if let Some(html) = html_opt {
                    let _ = native::copy_html_and_text(html, plain, w, cx);
                } else {
                    cx.write_to_clipboard(ClipboardItem::new_string(plain.to_owned()));
                }
                true
            },
        )));
        let target_menu = cx.weak_entity();
        cx.set_global(gpui_component::text::LocalTextMenuHandler(
            std::rc::Rc::new(move |pos, selected, selected_html, code, table, table_html_tsv, _w, cx| {
                target_menu
                    .update(cx, |this, wcx| {
                        this.link_popup = None;
                        let (full_msg, tl_txt) = this
                            .hover_msg_ctx
                            .clone()
                            .map(|(m, t)| (Some(m), t))
                            .unwrap_or((None, None));
                        if selected.is_empty()
                            && code.is_none()
                            && table.is_none()
                            && full_msg.is_none()
                            && tl_txt.is_none()
                        {
                            return false;
                        }
                        this.nav_popup = None;
                        this.text_popup = Some(TextPopup {
                            pos,
                            selected,
                            selected_html,
                            code,
                            table,
                            table_html_tsv,
                            full_message: full_msg,
                            timeline_text: tl_txt,
                        });
                        wcx.notify();
                        true
                    })
                    .unwrap_or(false)
            }),
        ));
        let rx = ipc::read();
        cx.spawn_in(window, async move |this, cx| {
            while let Ok(event) = rx.recv().await {
                if this
                    .update_in(cx, |this, w, cx| this.receive(event, w, cx))
                    .is_err()
                {
                    return;
                }
            }
            let _ = cx.update(|_, cx| cx.quit());
        })
        .detach();
        Self {
            model: Store::default(),
            editor: None,
            link_popup: None,
            text_popup: None,
            nav_popup: None,
            rename_modal: None,
            delete_modal: None,
            hover_msg_ctx: None,
            preview: None,
            preview_dim: None,
            preview_popup: None,
            preview_backdrop_down: None,
            preview_zoom: 1.,
            pan: point(px(0.), px(0.)),
            grab: None,
            video_mode: false,
            max_window: false,
            #[cfg(windows)]
            player: None,
            compose_h: 96.,
            drag_height: None,
            confirm: None,
            page: "chat".into(),
            notice: String::new(),
            about_modal: false,
            loaded_thumbs: std::collections::HashSet::new(),
            quota_modal: None,
            quick_emp: None,
            mention_open: false,
            mention_query: String::new(),
            mention_idx: 0,
            ext_engine: "all".into(),
            copied_id: None,
            draft,
            nav_search,
            ext_search,
            field,
            answer,
            list: ListState::new(0, ListAlignment::Bottom, px(160.)),
            queue: false,
            sidebar: true,
            nav_flat: true,
            new_chat_picker: false,
            search_open: false,
            sending: None,
            answers: json!({}),
            question: 0,
            request_id: String::new(),
        }
    }

    fn sync_mention_popup(&mut self, cx: &Context<Self>) {
        let val = self.draft.read(cx).value().to_string();
        if let Some(pos) = val.rfind(['@', '＠']) {
            let after = &val[pos + val[pos..].chars().next().unwrap().len_utf8()..];
            if !after.contains('\n') && !after.contains(' ') && after.chars().count() <= 20 {
                self.mention_open = true;
                self.mention_query = after.to_lowercase();
                self.mention_idx = 0;
                return;
            }
        }
        self.mention_open = false;
        self.mention_query.clear();
    }

    pub(super) fn mention_candidates(&self) -> Vec<(String, String, Option<Value>)> {
        let q = self.mention_query.as_str();
        let mut out = Vec::new();
        if q.is_empty() || "全体成员all所有人".contains(q) {
            out.push(("全体成员".into(), "向项目所有启用员工发送".into(), None));
        }
        for e in rows(&self.model.info, "members") {
            if !yes(e, "enabled") || yes(e, "muted") {
                continue;
            }
            let name = s(e, "name");
            let eng = s(e, "engine");
            if q.is_empty()
                || name.to_lowercase().contains(q)
                || eng.to_lowercase().contains(q)
            {
                let eff = s(e, "effort");
                let sub = if eff.is_empty() {
                    s(e, "model")
                } else {
                    format!("{} · {eff}", s(e, "model"))
                };
                out.push((name, sub, Some(e.clone())));
            }
        }
        out
    }

    pub(super) fn apply_mention_choice(
        &mut self,
        name: &str,
        w: &mut Window,
        cx: &mut Context<Self>,
    ) {
        let cur = self.draft.read(cx).value().to_string();
        let replaced = if let Some(pos) = cur.rfind(['@', '＠']) {
            format!("{}@{name} ", &cur[..pos])
        } else {
            format!("{cur}@{name} ")
        };
        self.mention_open = false;
        self.mention_query.clear();
        self.draft.update(cx, |a, cx| {
            a.set_value(replaced, w, cx);
            a.focus(w, cx);
        });
        cx.notify();
    }

    fn receive(&mut self, v: Value, w: &mut Window, cx: &mut Context<Self>) {
        match v["type"].as_str().unwrap_or_default() {
            "state" => {
                let id = s(&v, "id");
                let old = s(&self.model.info, "id");
                if old.is_empty() {
                    self.compose_h = v["draft_height"].as_f64().unwrap_or(96.) as f32;
                    self.model.drafts =
                        serde_json::from_value(v["drafts"].clone()).unwrap_or_default();
                }
                let old_ids = rows(&self.model.info, "ids");
                let ids = rows(&v, "ids");
                let old_len =
                    old_ids.len() + usize::from(self.model.info["older"].as_u64().unwrap_or(0) > 0);
                let new_has_older = v["older"].as_u64().unwrap_or(0) > 0;
                let new_len = ids.len() + usize::from(new_has_older);
                if old != id {
                    if !old.is_empty() {
                        self.model.drafts.insert(
                            old,
                            (
                                self.draft.read(cx).value().to_string(),
                                std::mem::take(&mut self.model.files),
                            ),
                        );
                    }
                    let (draft, files) = self.model.drafts.remove(&id).unwrap_or_default();
                    self.model.files = files;
                    self.draft.update(cx, |a, cx| a.set_value(draft, w, cx));
                    self.list.reset(new_len);
                    self.page = "chat".into();
                    self.confirm = None;
                    self.close_preview(w, cx);
                    for p in self.loaded_thumbs.drain() {
                        evict_image(p, w, cx);
                    }
                    self.editor = None;
                    self.quick_emp = None;
                    self.mention_open = false;
                } else if ids != old_ids || old_len != new_len {
                    if ids.starts_with(old_ids) && old_len <= new_len {
                        self.list.splice(old_len..old_len, new_len - old_len);
                    } else if ids.ends_with(old_ids) && old_len <= new_len {
                        self.list.splice(0..0, new_len - old_len);
                    } else {
                        self.list.reset(new_len);
                    }
                }
                let req = s(&v["requests"][0], "id");
                if self.request_id != req {
                    self.answer.update(cx, |a, cx| {
                        a.set_value("", w, cx);
                        a.set_masked(yes(&v["requests"][0]["questions"][0], "is_secret"), w, cx);
                    });
                    self.question = 0;
                    self.request_id = req;
                    self.answers = json!({});
                }
                // Live-refresh open quota modal if backend pushed updated quota cache
                if let Some((ref eng, _, ref mut data)) = self.quota_modal
                    && v["quotas"][eng]["ok"] == true
                {
                    *data = v["quotas"][eng].clone();
                }
                self.model.apply(v);
            }
            "sent" => {
                if let Some((cid, text)) = self.sending.take() {
                    if cid == s(&self.model.info, "id") {
                        if self.draft.read(cx).value().as_ref() == text {
                            self.draft.update(cx, |a, cx| a.set_value("", w, cx));
                        }
                        self.model.files.clear();
                        let count = rows(&self.model.info, "ids").len()
                            + usize::from(self.model.info["older"].as_u64().unwrap_or(0) > 0);
                        self.list.scroll_to_reveal_item(count.saturating_sub(1));
                    } else {
                        self.model.drafts.remove(&cid);
                    }
                }
            }
            "error" => {
                self.sending = None;
                self.notice = s(&v, "error");
            }
            "result" => {
                let r = &v["result"];
                let key = s(&v, "key");
                if let Some(id) = key.strip_prefix("formula:") {
                    if let Some(m) = self.model.messages.get_mut(id) {
                        m["rendered"] = r.clone();
                    }
                } else if let Some(eng_or_id) = key.strip_prefix("quota:") {
                    let ename = rows(&self.model.info, "members")
                        .iter()
                        .find(|e| s(e, "engine") == eng_or_id || s(e, "id") == eng_or_id)
                        .map(|e| s(e, "name"))
                        .unwrap_or_else(|| eng_or_id.to_owned());
                    self.quota_modal = Some((eng_or_id.to_owned(), ename, r.clone()));
                } else if key == "external" {
                    self.model.result = r.clone();
                } else {
                    self.notice = if r.get("error").is_some() {
                        s(r, "error")
                    } else {
                        s(r, "text")
                    };
                }
            }
            "saved" => {
                self.notice.clear();
                self.editor = None;
            }
            "hide" => {
                self.save_drafts(cx);
                cx.quit();
            }
            "activate" => w.activate_window(),
            "page" => {
                self.page = s(&v, "page");
                self.editor = None;
                self.close_preview(w, cx);
            }
            _ => {}
        }
        cx.notify();
    }

    fn max_height(&self, w: &Window) -> f32 {
        let reserved = if self.model.files.is_empty() { 400. } else { 455. };
        (f32::from(w.viewport_size().height) - reserved).clamp(54., 640.)
    }
    fn input_height(&self, w: &Window) -> f32 {
        self.compose_h.clamp(54., self.max_height(w))
    }
    fn finish_resize(&mut self, cx: &mut Context<Self>) {
        if self.drag_height.take().is_some() {
            send(json!({"op": "draft_height", "height": self.compose_h}));
            cx.notify();
        }
    }
    fn submit(&mut self, cx: &mut Context<Self>) {
        let value = self.draft.read(cx).value().to_string();
        let cid = s(&self.model.info, "id");
        if self.sending.is_some()
            || (value.trim().is_empty() && self.model.files.is_empty())
            || cid.is_empty()
        {
            return;
        }
        self.mention_open = false;
        send(json!({
            "op": "send",
            "cid": cid,
            "arg": value,
            "files": self.model.files,
            "mode": if self.queue { "queue" } else { "auto" }
        }));
        self.sending = Some((cid, value));
        self.notice.clear();
        cx.notify();
    }

    pub(super) fn pick_dir_for_project(
        &mut self,
        op: &'static str,
        pid: String,
        w: &mut Window,
        cx: &mut Context<Self>,
    ) {
        let rx = native::pick(w, cx, true, false);
        cx.spawn(async move |this, cx| {
            let result = rx.await;
            let _ = this.update(cx, |this, cx| {
                match result {
                    Ok(paths) => {
                        if let Some(p) = paths.first() {
                            send(json!({"op": op, "pid": pid, "arg": p.to_string_lossy().to_string()}));
                        }
                    }
                    Err(e) => this.notice = format!("无法打开选择器：{e}"),
                }
                cx.notify();
            });
        })
        .detach();
    }

    fn paths(&mut self, op: &'static str, w: &mut Window, cx: &mut Context<Self>) {
        let file = op == "attach";
        let rx = native::pick(w, cx, !file, file);
        cx.spawn(async move |this, cx| {
            let result = rx.await;
            let _ = this.update(cx, |this, cx| {
                match result {
                    Ok(paths) => {
                        for path in paths {
                            let p = path.to_string_lossy().to_string();
                            if file {
                                this.add_attachment(p);
                            } else {
                                send(json!({"op": op, "arg": p}));
                            }
                        }
                    }
                    Err(e) => this.notice = format!("无法打开选择器：{e}"),
                }
                cx.notify();
            });
        })
        .detach();
    }
    fn add_attachment(&mut self, p: String) {
        if !self.model.files.contains(&p) {
            self.model.files.push(p);
        }
    }

    fn tab(&self, id: &'static str, i: I, t: &'static str, cx: &Context<Self>) -> Stateful<Div> {
        cell(id)
            .h(px(48.))
            .w(px(48.))
            .flex_col()
            .gap_0p5()
            .justify_center()
            .when(self.page == id, |d| d.bg(rgb(MINT)).text_color(rgb(GREEN)))
            .child(icon(i, 18.))
            .child(div().text_size(px(10.)).child(t))
            .on_click(cx.listener(move |this, _, _, cx| {
                this.preview = None;
                this.confirm = None;
                this.editor = None;
                this.quick_emp = None;
                this.nav_popup = None;
                this.text_popup = None;
                this.page = id.into();
                this.notice.clear();
                if id == "team" {
                    send(json!({"op": "detect"}));
                }
                if id == "external" {
                    send(json!({"op": "external", "engine": this.ext_engine, "arg": this.ext_search.read(cx).value().to_string()}));
                }
                cx.notify();
            }))
    }

    /// Unified full-width top titlebar spanning the entire window (never pushed down by notices).
    fn unified_titlebar(&self, cx: &Context<Self>) -> Div {
        let state = &self.model.info;
        let conv_pinned = yes(state, "conv_pinned");
        let dir_str = s(state, "directory");
        let status = s(state, "status");
        let app_icon_path = PathBuf::from(std::env::var_os("TEAM_ASSETS").unwrap_or_default())
            .join("app_icon.png");

        let mut bar = h_flex()
            .h(px(44.))
            .w_full()
            .flex_shrink_0()
            .bg(rgb(0xf6f9fa))
            .border_b_1()
            .border_color(rgb(LINE))
            .pl_2p5()
            .gap_1p5()
            .items_center()
            .child(tip(
                h_flex()
                    .id("app-about-btn")
                    .cursor_pointer()
                    .rounded(px(7.))
                    .p(px(2.))
                    .hover(|d| d.bg(rgb(0xe7eeef)))
                    .child(
                        img(app_icon_path)
                            .size(px(22.))
                            .rounded(px(6.))
                            .flex_shrink_0(),
                    )
                    .on_click(cx.listener(|this, _, _, cx| {
                        this.about_modal = true;
                        cx.notify();
                    })),
                "查看版本信息",
            ))
            .when(yes(state, "simulation"), |d| {
                d.child(
                    div()
                        .px_1p5()
                        .py(px(1.))
                        .rounded(px(4.))
                        .bg(rgb(MINT))
                        .text_size(px(10.))
                        .text_color(rgb(GREEN))
                        .child("模拟"),
                )
            })
            .child(tip(
                cell("side")
                    .h(px(28.))
                    .px_1p5()
                    .when(self.sidebar && self.page == "chat", |d| d.text_color(rgb(INK)))
                    .child(icon(I::PanelLeft, 16.))
                    .on_click(cx.listener(|this, _, _, cx| {
                        if this.page != "chat" {
                            this.page = "chat".into();
                            this.editor = None;
                            this.sidebar = true;
                        } else {
                            this.sidebar = !this.sidebar;
                        }
                        cx.notify();
                    })),
                "展开 / 收起侧边栏",
            ))
            .child(tip(
                cell("toggle-search")
                    .h(px(28.))
                    .px_1p5()
                    .when(self.search_open, |d| d.bg(rgb(MINT)).text_color(rgb(GREEN)))
                    .child(icon(I::Search, 15.))
                    .on_click(cx.listener(|this, _, w, cx| {
                        this.page = "chat".into();
                        this.editor = None;
                        if this.search_open && this.sidebar {
                            this.search_open = false;
                            this.nav_search.update(cx, |s, cx| s.set_value("", w, cx));
                        } else {
                            this.sidebar = true;
                            this.search_open = true;
                            this.nav_search.update(cx, |s, cx| s.focus(w, cx));
                        }
                        cx.notify();
                    })),
                "搜索会话与项目 (Ctrl+F)",
            ));

        if let Some(ed) = &self.editor {
            let heading = match ed.target.as_str() {
                "settings" => "偏好与远程接入配置",
                "project" => "编辑项目",
                "new_project" => "新建项目",
                "new_employee" => "添加自定义员工",
                _ => "编辑员工",
            };
            bar = bar
                .child(
                    cell("back-form")
                        .h(px(28.))
                        .child(icon(I::ArrowLeft, 15.))
                        .on_click(cx.listener(|this, _, _, cx| {
                            this.editor = None;
                            cx.notify();
                        })),
                )
                .child(
                    chrome::drag("editor-drag")
                        .child(label(heading, 14., INK).font_weight(FontWeight::SEMIBOLD)),
                )
                .child(
                    cell("apply")
                        .h(px(28.))
                        .bg(rgb(MINT))
                        .text_color(rgb(GREEN))
                        .child(icon(I::Check, 14.))
                        .child("保存")
                        .on_click(cx.listener(|this, _, _, cx| {
                            if let Some(ed) = &this.editor {
                                let mut d = json!({"op": "save_form", "arg": ed.target});
                                for (k, _, _, f) in &ed.fields {
                                    d[k] = json!(f.read(cx).value().to_string());
                                }
                                send(d);
                            }
                        })),
                );
        } else if self.page == "chat" {
            bar = bar
                .child(
                    chrome::drag("session-title")
                        .gap_2()
                        .pl_2()
                        .child(
                            label(s(state, "title"), 14., INK)
                                .font_weight(FontWeight::SEMIBOLD)
                                .truncate()
                                .min_w_0(),
                        )
                        .when(!status.is_empty(), |d| {
                            d.child(label(status, 12., GREEN).truncate())
                        }),
                )
                .when(!dir_str.is_empty(), |d| {
                    let is_scratch = yes(state, "is_scratch");
                    d.child(tip(
                        action("open-cwd", json!({"op": "open_path", "arg": dir_str}))
                            .h(px(28.))
                            .max_w(px(150.))
                            .child(icon(I::FolderOpen, 14.))
                            .child(
                                label(
                                    if is_scratch { "无项目临时目录".into() } else { s(state, "project") },
                                    12.,
                                    SOFT,
                                )
                                .truncate(),
                            ),
                        "打开当前对话工作目录",
                    ))
                })
                .child(tip(
                    action("pin", json!({"op": "pin"}))
                        .h(px(28.))
                        .px_1p5()
                        .when(conv_pinned, |d| {
                            d.bg(rgb(0xfff5d6)).text_color(rgb(AMBER))
                        })
                        .child(icon(I::Star, 15.)),
                    if conv_pinned { "取消置顶对话" } else { "置顶当前对话" },
                ));
        } else {
            let name = match self.page.as_str() {
                "team" => "员工管理",
                "external" => "导入本地对话",
                "mobile" => "手机互联",
                _ => "设置",
            };
            bar = bar
                .child(
                    cell("back")
                        .h(px(28.))
                        .child(icon(I::ArrowLeft, 15.))
                        .on_click(cx.listener(|this, _, _, cx| {
                            this.page = "chat".into();
                            this.notice.clear();
                            cx.notify();
                        })),
                )
                .child(
                    chrome::drag("page-drag")
                        .child(label(name, 14., INK).font_weight(FontWeight::SEMIBOLD)),
                )
                .when(self.page == "team", |d| {
                    d.child(tip(
                        action("redetect", json!({"op": "detect"}))
                            .h(px(28.))
                            .px_2()
                            .child(refresh_icon(14.))
                            .child("检测"),
                        "重新检测本机 CLI 与可用模型",
                    ))
                    .child(
                        cell("add-emp")
                            .h(px(28.))
                            .bg(rgb(MINT))
                            .text_color(rgb(GREEN))
                            .child(icon(I::Plus, 14.))
                            .child("添加自定义员工")
                            .on_click(cx.listener(|this, _, w, cx| {
                                this.edit("new_employee", w, cx);
                            })),
                    )
                });
        }

        bar.child(chrome::controls(self.max_window))
    }

    fn quota_overlay(&self, cx: &Context<Self>) -> Option<AnyElement> {
        let (eng, ename, data) = self.quota_modal.as_ref()?;
        let loading = rows(&self.model.info, "quota_loading")
            .iter()
            .any(|x| x.as_str() == Some(eng.as_str()))
            || data["loading"] == true;
        let eng_refresh = eng.clone();
        let mut card = v_flex()
            .w(px(460.))
            .max_h(px(500.))
            .bg(rgb(WHITE))
            .rounded(px(12.))
            .border_1()
            .border_color(rgb(LINE))
            .shadow_lg()
            .p_5()
            .gap_3()
            .child(
                h_flex()
                    .justify_between()
                    .gap_2()
                    .child(
                        label(format!("{ename} · 账号额度"), 16., INK)
                            .font_weight(FontWeight::SEMIBOLD)
                            .flex_1(),
                    )
                    .child(tip(
                        cell("refresh-quota-now")
                            .h(px(28.))
                            .w(px(30.))
                            .justify_center()
                            .px_0()
                            .bg(rgb(MINT))
                            .text_color(rgb(if loading { SOFT } else { GREEN }))
                            .child(refresh_icon(15.))
                            .on_click(cx.listener(move |_, _, _, cx| {
                                send(json!({"op": "quota", "arg": eng_refresh, "modal": true, "force": true}));
                                cx.notify();
                            })),
                        if loading { "正在刷新最新数据…" } else { "手动刷新最新额度" },
                    ))
                    .child(tip(
                        cell("close-quota")
                            .h(px(28.))
                            .w(px(28.))
                            .justify_center()
                            .px_0()
                            .child(icon(I::Close, 15.))
                            .on_click(cx.listener(|this, _, _, cx| {
                                this.quota_modal = None;
                                cx.notify();
                            })),
                        "关闭 (Esc)",
                    )),
            );
        if loading && data["ok"] != true && data["error"].is_null() {
            card = card.child(label("正在查询实时额度…", 13., SOFT));
        } else if let Some(err) = data["error"].as_str() {
            card = card.child(label(err.to_owned(), 13., RED));
        } else {
            let src = s(data, "source");
            if !src.is_empty() {
                card = card.child(label(src, 12., SOFT));
            }
            let mut rows_box = v_flex().gap_3();
            for w in rows(data, "windows") {
                if yes(w, "is_balance") {
                    let avail = w["is_available"].as_bool().unwrap_or(true);
                    let amt = w["amount"].as_f64().unwrap_or(0.0);
                    let val_color = if !avail || amt < 2.0 {
                        RED
                    } else if amt < 10.0 {
                        AMBER
                    } else {
                        GREEN
                    };
                    rows_box = rows_box.child(
                        v_flex()
                            .p_3()
                            .gap_1p5()
                            .rounded(px(8.))
                            .bg(rgb(0xf6faf9))
                            .border_1()
                            .border_color(rgb(LINE))
                            .child(
                                h_flex()
                                    .justify_between()
                                    .items_center()
                                    .child(
                                        label(format!("{} · {}", s(w, "group"), s(w, "window")), 13., INK)
                                            .font_weight(FontWeight::MEDIUM),
                                    )
                                    .child(
                                        label(s(w, "remaining"), 18., val_color)
                                            .font_weight(FontWeight::BOLD),
                                    ),
                            )
                            .when(!s(w, "detail").is_empty(), |d| {
                                d.child(label(s(w, "detail"), 12., SOFT))
                            })
                            .when(!s(w, "reset").is_empty(), |d| {
                                d.child(label(s(w, "reset"), 11.5, if avail { GREEN } else { RED }))
                            }),
                    );
                } else {
                    let pct = w["percent"].as_f64().unwrap_or(0.).clamp(0., 100.) as f32;
                    let bar_color = if pct >= 50. {
                        GREEN
                    } else if pct >= 20. {
                        AMBER
                    } else {
                        RED
                    };
                    rows_box = rows_box.child(
                        v_flex()
                            .gap_1()
                            .child(
                                h_flex()
                                    .justify_between()
                                    .child(
                                        label(format!("{} · {}", s(w, "group"), s(w, "window")), 13., INK)
                                            .font_weight(FontWeight::MEDIUM),
                                    )
                                    .child(
                                        label(format!("剩余 {}", s(w, "remaining")), 13., bar_color)
                                            .font_weight(FontWeight::SEMIBOLD),
                                    ),
                            )
                            .child(
                                div()
                                    .w_full()
                                    .h(px(8.))
                                    .rounded_full()
                                    .bg(rgb(0xe8eef0))
                                    .child(
                                        div()
                                            .h_full()
                                            .rounded_full()
                                            .bg(rgb(bar_color))
                                            .w(relative(pct / 100.)),
                                    ),
                            )
                            .when(!s(w, "reset").is_empty(), |d| {
                                d.child(label(s(w, "reset"), 11., SOFT))
                            }),
                    );
                }
            }
            card = card.child(
                v_flex()
                    .id("quota-scroll")
                    .max_h(px(340.))
                    .overflow_y_scrollbar()
                    .child(rows_box),
            );
        }
        Some(
            div()
                .id("quota-backdrop")
                .occlude()
                .absolute()
                .inset_0()
                .bg(rgba(0x00000044))
                .flex()
                .items_center()
                .justify_center()
                .on_mouse_down(MouseButton::Left, |_, _, cx| cx.stop_propagation())
                .on_click(cx.listener(|this, _, _, cx| {
                    this.quota_modal = None;
                    cx.stop_propagation();
                    cx.notify();
                }))
                .child(card.on_mouse_down(MouseButton::Left, |_, _, cx| cx.stop_propagation()))
                .into_any_element(),
        )
    }

    fn text_popup_overlay(&self, cx: &Context<Self>) -> Option<AnyElement> {
        let pop = self.text_popup.as_ref()?;
        let mut menu = v_flex()
            .id("text-actions")
            .occlude()
            .bg(rgb(WHITE))
            .p_1()
            .w(px(210.))
            .rounded_md()
            .shadow_lg()
            .border_1()
            .border_color(rgb(LINE))
            .on_mouse_down_out(cx.listener(|this, _, _, cx| {
                this.text_popup = None;
                cx.notify();
            }));
        if !pop.selected.is_empty() {
            let txt = pop.selected.clone();
            let html_opt = pop.selected_html.clone();
            menu = menu.child(
                cell("tm-sel")
                    .text_color(rgb(INK))
                    .child(icon(I::Copy, 13.))
                    .child(if html_opt.is_some() {
                        "复制选中内容（含公式/表格格式）"
                    } else {
                        "复制选中内容"
                    })
                    .on_click(cx.listener(move |this, _, w, cx| {
                        if let Some(ref html) = html_opt {
                            let _ = native::copy_html_and_text(html, &txt, w, cx);
                        } else {
                            cx.write_to_clipboard(ClipboardItem::new_string(txt.clone()));
                        }
                        this.text_popup = None;
                        cx.stop_propagation();
                        cx.notify();
                    })),
            );
        }
        if let Some(code) = pop.code.clone() {
            menu = menu.child(
                cell("tm-code")
                    .text_color(rgb(INK))
                    .child(icon(I::SquareTerminal, 13.))
                    .child("复制代码块")
                    .on_click(cx.listener(move |this, _, _, cx| {
                        cx.write_to_clipboard(ClipboardItem::new_string(code.clone()));
                        this.text_popup = None;
                        cx.stop_propagation();
                        cx.notify();
                    })),
            );
        }
        if let Some((tbl_html, tbl_tsv)) = pop.table_html_tsv.clone() {
            menu = menu.child(
                cell("tm-table-excel")
                    .text_color(rgb(INK))
                    .child(icon(I::Copy, 13.))
                    .child("复制表格（Excel / Word 格式）")
                    .on_click(cx.listener(move |this, _, w, cx| {
                        let _ = native::copy_html_and_text(&tbl_html, &tbl_tsv, w, cx);
                        this.text_popup = None;
                        cx.stop_propagation();
                        cx.notify();
                    })),
            );
        }
        if let Some(table) = pop.table.clone() {
            menu = menu.child(
                cell("tm-table")
                    .text_color(rgb(INK))
                    .child(icon(I::Copy, 13.))
                    .child("复制表格 (Markdown)")
                    .on_click(cx.listener(move |this, _, _, cx| {
                        cx.write_to_clipboard(ClipboardItem::new_string(table.clone()));
                        this.text_popup = None;
                        cx.stop_propagation();
                        cx.notify();
                    })),
            );
        }
        if let Some(tl) = pop.timeline_text.clone()
            && !tl.is_empty()
        {
            menu = menu.child(
                cell("tm-tl")
                    .text_color(rgb(INK))
                    .child(icon(I::Copy, 13.))
                    .child("复制完整思考与执行过程")
                    .on_click(cx.listener(move |this, _, _, cx| {
                        cx.write_to_clipboard(ClipboardItem::new_string(tl.clone()));
                        this.text_popup = None;
                        cx.stop_propagation();
                        cx.notify();
                    })),
            );
        }
        if let Some(full) = pop.full_message.clone()
            && !full.is_empty()
        {
            menu = menu.child(
                cell("tm-full")
                    .text_color(rgb(INK))
                    .child(icon(I::Copy, 13.))
                    .child("复制整条消息")
                    .on_click(cx.listener(move |this, _, _, cx| {
                        cx.write_to_clipboard(ClipboardItem::new_string(full.clone()));
                        this.text_popup = None;
                        cx.stop_propagation();
                        cx.notify();
                    })),
            );
        }
        Some(
            deferred(
                anchored()
                    .position(pop.pos)
                    .snap_to_window_with_margin(px(8.))
                    .child(menu),
            )
            .into_any_element(),
        )
    }

    fn nav_popup_overlay(&self, cx: &Context<Self>) -> Option<AnyElement> {
        let (pos, target) = self.nav_popup.as_ref()?;
        let mut menu = v_flex()
            .id("nav-actions")
            .occlude()
            .bg(rgb(WHITE))
            .p_1()
            .w(px(196.))
            .rounded_md()
            .shadow_lg()
            .border_1()
            .border_color(rgb(LINE))
            .on_mouse_down_out(cx.listener(|this, _, _, cx| {
                this.nav_popup = None;
                cx.notify();
            }));
        match target.clone() {
            NavTarget::Conversation { id, title, pinned } => {
                let id_pin = id.clone();
                let id_ren = id.clone();
                let t_ren = title.clone();
                let id_del = id;
                let t_del = title;
                menu = menu
                    .child(
                        cell("nc-pin")
                            .text_color(rgb(INK))
                            .child(icon(I::Star, 13.))
                            .child(if pinned { "取消置顶" } else { "置顶对话" })
                            .on_click(cx.listener(move |this, _, _, cx| {
                                this.nav_popup = None;
                                send(json!({"op": "pin", "arg": id_pin}));
                                cx.stop_propagation();
                                cx.notify();
                            })),
                    )
                    .child(
                        cell("nc-ren")
                            .text_color(rgb(INK))
                            .child(icon(I::Settings2, 13.))
                            .child("重命名对话")
                            .on_click(cx.listener(move |this, _, w, cx| {
                                this.nav_popup = None;
                                this.field.update(cx, |f, cx| {
                                    f.set_value(t_ren.clone(), w, cx);
                                    f.focus(w, cx);
                                });
                                this.rename_modal = Some((false, id_ren.clone(), "重命名对话".into()));
                                cx.stop_propagation();
                                cx.notify();
                            })),
                    )
                    .child(
                        cell("nc-del")
                            .text_color(rgb(RED))
                            .child(icon(I::Close, 13.))
                            .child("删除此对话")
                            .on_click(cx.listener(move |this, _, _, cx| {
                                this.nav_popup = None;
                                this.delete_modal = Some((false, id_del.clone(), t_del.clone()));
                                cx.stop_propagation();
                                cx.notify();
                            })),
                    );
            }
            NavTarget::Project { id, name, pinned } => {
                let p_new = id.clone();
                let p_open = id.clone();
                let p_add = id.clone();
                let p_chg = id.clone();
                let p_pin = id.clone();
                let p_ren = id.clone();
                let n_ren = name.clone();
                let p_del = id;
                let n_del = name;
                menu = menu
                    .child(
                        cell("np-new")
                            .text_color(rgb(INK))
                            .child(icon(I::Plus, 13.))
                            .child("在此项目新建对话")
                            .on_click(cx.listener(move |this, _, _, cx| {
                                this.nav_popup = None;
                                send(json!({"op": "new", "arg": p_new}));
                                cx.stop_propagation();
                                cx.notify();
                            })),
                    )
                    .child(
                        cell("np-open")
                            .text_color(rgb(INK))
                            .child(icon(I::FolderOpen, 13.))
                            .child("打开项目主目录")
                            .on_click(cx.listener(move |this, _, _, cx| {
                                this.nav_popup = None;
                                send(json!({"op": "open_project_dir", "arg": p_open}));
                                cx.stop_propagation();
                                cx.notify();
                            })),
                    )
                    .child(
                        cell("np-add")
                            .text_color(rgb(INK))
                            .child(icon(I::Folder, 13.))
                            .child("添加附加目录")
                            .on_click(cx.listener(move |this, _, w, cx| {
                                this.nav_popup = None;
                                this.pick_dir_for_project("add_extra_dir", p_add.clone(), w, cx);
                                cx.stop_propagation();
                                cx.notify();
                            })),
                    )
                    .child(
                        cell("np-chg")
                            .text_color(rgb(INK))
                            .child(icon(I::FolderOpen, 13.))
                            .child("更换项目主目录")
                            .on_click(cx.listener(move |this, _, w, cx| {
                                this.nav_popup = None;
                                this.pick_dir_for_project("change_project_dir", p_chg.clone(), w, cx);
                                cx.stop_propagation();
                                cx.notify();
                            })),
                    )
                    .child(
                        cell("np-pin")
                            .text_color(rgb(INK))
                            .child(icon(I::Star, 13.))
                            .child(if pinned { "取消置顶项目" } else { "置顶项目" })
                            .on_click(cx.listener(move |this, _, _, cx| {
                                this.nav_popup = None;
                                send(json!({"op": "pin_project", "arg": p_pin}));
                                cx.stop_propagation();
                                cx.notify();
                            })),
                    )
                    .child(
                        cell("np-ren")
                            .text_color(rgb(INK))
                            .child(icon(I::Settings2, 13.))
                            .child("重命名项目")
                            .on_click(cx.listener(move |this, _, w, cx| {
                                this.nav_popup = None;
                                this.field.update(cx, |f, cx| {
                                    f.set_value(n_ren.clone(), w, cx);
                                    f.focus(w, cx);
                                });
                                this.rename_modal = Some((true, p_ren.clone(), "重命名项目".into()));
                                cx.stop_propagation();
                                cx.notify();
                            })),
                    )
                    .child(
                        cell("np-del")
                            .text_color(rgb(RED))
                            .child(icon(I::Close, 13.))
                            .child("移除项目（保留文件）")
                            .on_click(cx.listener(move |this, _, _, cx| {
                                this.nav_popup = None;
                                this.delete_modal = Some((true, p_del.clone(), n_del.clone()));
                                cx.stop_propagation();
                                cx.notify();
                            })),
                    );
            }
        }
        Some(
            deferred(
                anchored()
                    .position(*pos)
                    .snap_to_window_with_margin(px(8.))
                    .child(menu),
            )
            .into_any_element(),
        )
    }

    fn rename_overlay(&self, cx: &Context<Self>) -> Option<AnyElement> {
        let (is_proj, target_id, heading) = self.rename_modal.as_ref()?;
        let is_proj = *is_proj;
        let target_id = target_id.clone();
        let card = v_flex()
            .w(px(380.))
            .bg(rgb(WHITE))
            .rounded(px(12.))
            .border_1()
            .border_color(rgb(LINE))
            .shadow_lg()
            .p_5()
            .gap_3()
            .child(label(heading.clone(), 15., INK).font_weight(FontWeight::SEMIBOLD))
            .child(Input::new(&self.field))
            .child(
                h_flex()
                    .justify_end()
                    .gap_2()
                    .child(
                        cell("ren-cancel")
                            .child("取消")
                            .on_click(cx.listener(|this, _, _, cx| {
                                this.rename_modal = None;
                                cx.notify();
                            })),
                    )
                    .child(
                        cell("ren-ok")
                            .bg(rgb(MINT))
                            .text_color(rgb(GREEN))
                            .child("保存")
                            .on_click(cx.listener(move |this, _, _, cx| {
                                let val = this.field.read(cx).value().trim().to_owned();
                                if !val.is_empty() {
                                    if is_proj {
                                        send(json!({"op": "rename_project", "pid": target_id, "arg": val}));
                                    } else {
                                        send(json!({"op": "rename_conv", "target": target_id, "arg": val}));
                                    }
                                    this.rename_modal = None;
                                    cx.notify();
                                }
                            })),
                    ),
            );
        Some(
            div()
                .id("rename-backdrop")
                .occlude()
                .absolute()
                .inset_0()
                .bg(rgba(0x00000044))
                .flex()
                .items_center()
                .justify_center()
                .on_mouse_down(MouseButton::Left, |_, _, cx| cx.stop_propagation())
                .on_click(cx.listener(|this, _, _, cx| {
                    this.rename_modal = None;
                    cx.stop_propagation();
                    cx.notify();
                }))
                .child(card.on_mouse_down(MouseButton::Left, |_, _, cx| cx.stop_propagation()))
                .into_any_element(),
        )
    }

    fn about_overlay(&self, cx: &Context<Self>) -> Option<AnyElement> {
        if !self.about_modal {
            return None;
        }
        let app_icon_path = PathBuf::from(std::env::var_os("TEAM_ASSETS").unwrap_or_default())
            .join("app_icon.png");
        let data_dir = s(&self.model.info, "data_dir");
        let arch = std::env::consts::ARCH;
        let os_label = if cfg!(windows) {
            format!("Windows {arch}")
        } else if cfg!(target_os = "macos") {
            format!("macOS {arch}")
        } else {
            format!("Linux {arch}")
        };
        let card = v_flex()
            .w(px(400.))
            .bg(rgb(WHITE))
            .rounded(px(14.))
            .border_1()
            .border_color(rgb(LINE))
            .shadow_lg()
            .p_5()
            .gap_3()
            .child(
                h_flex()
                    .justify_between()
                    .items_center()
                    .gap_3()
                    .child(
                        h_flex()
                            .gap_3()
                            .items_center()
                            .child(img(app_icon_path).size(px(42.)).rounded(px(10.)))
                            .child(
                                v_flex()
                                    .gap_0p5()
                                    .child(
                                        label("AI 员工群", 17., INK)
                                            .font_weight(FontWeight::BOLD),
                                    )
                                    .child(label("Rust + GPUI 原生工作台 · v2.0.0", 12., GREEN)),
                            ),
                    )
                    .child(tip(
                        cell("close-about")
                            .h(px(28.))
                            .w(px(28.))
                            .px_0()
                            .justify_center()
                            .child(icon(I::Close, 15.))
                            .on_click(cx.listener(|this, _, _, cx| {
                                this.about_modal = false;
                                cx.notify();
                            })),
                        "关闭 (Esc)",
                    )),
            )
            .child(div().h(px(1.)).w_full().bg(rgb(LINE)))
            .child(
                v_flex()
                    .gap_1p5()
                    .p_3()
                    .rounded(px(8.))
                    .bg(rgb(0xf6f9fa))
                    .child(
                        h_flex()
                            .justify_between()
                            .child(label("内核版本", 12., SOFT))
                            .child(label(format!("team-native {}", env!("CARGO_PKG_VERSION")), 12., INK)),
                    )
                    .child(
                        h_flex()
                            .justify_between()
                            .child(label("运行环境", 12., SOFT))
                            .child(label(os_label, 12., INK)),
                    )
                    .child(
                        h_flex()
                            .justify_between()
                            .child(label("内置通道", 12., SOFT))
                            .child(label("AGY · Codex · Claude (ConPTY) · DS", 12., INK)),
                    )
                    .when(!data_dir.is_empty(), |d| {
                        d.child(
                            h_flex()
                                .justify_between()
                                .gap_2()
                                .child(label("数据目录", 12., SOFT).flex_shrink_0())
                                .child(label(data_dir.clone(), 11.5, SOFT).truncate()),
                        )
                    }),
            )
            .child(
                h_flex()
                    .justify_end()
                    .gap_2()
                    .when(!data_dir.is_empty(), |d| {
                        d.child(
                            action("about-open-data", json!({"op": "open_path", "arg": data_dir}))
                                .child(icon(I::FolderOpen, 14.))
                                .child("打开数据目录"),
                        )
                    })
                    .child(
                        cell("about-ok")
                            .bg(rgb(MINT))
                            .text_color(rgb(GREEN))
                            .px_4()
                            .child("确定")
                            .on_click(cx.listener(|this, _, _, cx| {
                                this.about_modal = false;
                                cx.notify();
                            })),
                    ),
            );
        Some(
            div()
                .id("about-backdrop")
                .occlude()
                .absolute()
                .inset_0()
                .bg(rgba(0x00000044))
                .flex()
                .items_center()
                .justify_center()
                .on_mouse_down(MouseButton::Left, |_, _, cx| cx.stop_propagation())
                .on_click(cx.listener(|this, _, _, cx| {
                    this.about_modal = false;
                    cx.stop_propagation();
                    cx.notify();
                }))
                .child(card.on_mouse_down(MouseButton::Left, |_, _, cx| cx.stop_propagation()))
                .into_any_element(),
        )
    }

    fn delete_overlay(&self, cx: &Context<Self>) -> Option<AnyElement> {
        let (is_proj, target_id, display_name) = self.delete_modal.as_ref()?;
        let is_proj = *is_proj;
        let target_id = target_id.clone();
        let heading = if is_proj { "确认移除项目" } else { "确认删除对话" };
        let desc = if is_proj {
            format!("确定移除项目「{display_name}」及其聊天记录？本地文件夹不会被删除。")
        } else {
            format!("确定删除对话「{display_name}」？仅移除工作台记录。")
        };
        let card = v_flex()
            .w(px(400.))
            .bg(rgb(WHITE))
            .rounded(px(12.))
            .border_1()
            .border_color(rgb(LINE))
            .shadow_lg()
            .p_5()
            .gap_3()
            .child(label(heading, 15., INK).font_weight(FontWeight::SEMIBOLD))
            .child(label(desc, 13., SOFT))
            .child(
                h_flex()
                    .justify_end()
                    .gap_2()
                    .child(
                        cell("del-cancel")
                            .child("取消")
                            .on_click(cx.listener(|this, _, _, cx| {
                                this.delete_modal = None;
                                cx.notify();
                            })),
                    )
                    .child(
                        cell("del-ok")
                            .bg(rgb(0xfff0ef))
                            .text_color(rgb(RED))
                            .child("确认删除")
                            .on_click(cx.listener(move |this, _, _, cx| {
                                if is_proj {
                                    send(json!({"op": "delete_project", "arg": target_id}));
                                } else {
                                    send(json!({"op": "delete_chat", "arg": target_id}));
                                }
                                this.delete_modal = None;
                                cx.notify();
                            })),
                    ),
            );
        Some(
            div()
                .id("delete-backdrop")
                .occlude()
                .absolute()
                .inset_0()
                .bg(rgba(0x00000044))
                .flex()
                .items_center()
                .justify_center()
                .on_mouse_down(MouseButton::Left, |_, _, cx| cx.stop_propagation())
                .on_click(cx.listener(|this, _, _, cx| {
                    this.delete_modal = None;
                    cx.stop_propagation();
                    cx.notify();
                }))
                .child(card.on_mouse_down(MouseButton::Left, |_, _, cx| cx.stop_propagation()))
                .into_any_element(),
        )
    }
}

impl Render for Desk {
    fn render(&mut self, w: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
        self.max_window = w.is_maximized();
        let preview_ov = self
            .preview
            .clone()
            .map(|path| self.preview_view(&path, w, cx));
        let body = if self.editor.is_some() {
            self.form(cx)
        } else if self.page == "chat" {
            self.chat(w, cx)
        } else {
            self.panel(cx)
        };
        let modal = self.quota_overlay(cx);
        let about_mod = self.about_overlay(cx);
        let text_pop = self.text_popup_overlay(cx);
        let nav_pop = self.nav_popup_overlay(cx);
        let ren_mod = self.rename_overlay(cx);
        let del_mod = self.delete_overlay(cx);
        div()
            .id("workbench")
            .on_mouse_move(cx.listener(|this, e: &MouseMoveEvent, w, cx| {
                if let Some((y, h)) = this.drag_height {
                    if e.pressed_button != Some(MouseButton::Left) {
                        this.finish_resize(cx);
                        return;
                    }
                    this.compose_h =
                        (h + y - f32::from(e.position.y)).clamp(54., this.max_height(w));
                    cx.notify();
                }
            }))
            .on_mouse_up(
                MouseButton::Left,
                cx.listener(|this, _, _, cx| this.finish_resize(cx)),
            )
            .on_mouse_up_out(
                MouseButton::Left,
                cx.listener(|this, _, _, cx| this.finish_resize(cx)),
            )
            .relative()
            .size_full()
            .child(
                v_flex()
                    .size_full()
                    .bg(rgb(WHITE))
                    .text_color(rgb(INK))
                    .text_size(px(14.))
                    .when(cfg!(windows), |d| d.font_family("Microsoft YaHei UI"))
                    .when(!cfg!(windows), |d| {
                        d.child(
                            TitleBar::new()
                                .bg(rgb(LIGHT))
                                .child(label("AI 员工群", 13., INK)),
                        )
                    })
                    .child(self.unified_titlebar(cx))
                    .when(!self.notice.is_empty(), |d| {
                        d.child(
                            h_flex()
                                .w_full()
                                .flex_shrink_0()
                                .px_4()
                                .py_1p5()
                                .bg(rgb(0xfff6e5))
                                .border_b_1()
                                .border_color(rgb(0xf2e1b8))
                                .child(label(self.notice.clone(), 12., 0x81581d).flex_1())
                                .child(
                                    cell("dismiss")
                                        .h(px(22.))
                                        .px_1()
                                        .child(icon(I::Close, 14.))
                                        .on_click(cx.listener(|this, _, _, cx| {
                                            this.notice.clear();
                                            cx.notify();
                                        })),
                                ),
                        )
                    })
                    .child(
                        h_flex()
                            .flex_1()
                            .min_h_0()
                            .w_full()
                            .items_start()
                            .child(self.rail(cx))
                            .when(self.sidebar && self.page == "chat", |d| {
                                d.child(self.navigation(cx))
                            })
                            .child(v_flex().flex_1().min_w_0().h_full().child(body)),
                    ),
            )
            .when_some(modal, |d, m| d.child(m))
            .when_some(about_mod, |d, m| d.child(m))
            .when_some(ren_mod, |d, m| d.child(m))
            .when_some(del_mod, |d, m| d.child(m))
            .when_some(nav_pop, |d, m| d.child(m))
            .when_some(text_pop, |d, m| d.child(m))
            .when_some(self.link_popup.clone(), |d, (pos, path)| {
                d.child(files::popup(pos, path, cx))
            })
            .when_some(preview_ov, |d, m| d.child(m))
            .into_any_element()
    }
}

use super::*;
use gpui_component::menu::{ContextMenuExt, PopupMenuItem};
use sha2::{Digest, Sha256};
use std::{
    collections::HashMap,
    path::Path,
    sync::{Mutex, OnceLock},
    time::UNIX_EPOCH,
};

pub fn media(path: &Path) -> Option<bool> {
    match path.extension()?.to_str()?.to_ascii_lowercase().as_str() {
        "png" | "jpg" | "jpeg" | "webp" | "bmp" | "gif" => Some(false),
        "mp4" | "m4v" | "wmv" | "avi" | "webm" | "mov" | "mkv" | "mpeg" | "mpg" => Some(true),
        _ => None,
    }
}

/// Generate & cache a compact downscaled thumbnail on disk (`data/thumbs/*.png`) so chat bubbles
/// NEVER decode full 4K/HiDPI screenshots (~15 MB RGBA each) into permanent GPUI texture RAM!
pub fn thumb_path(path: &Path, data_dir: &Path, max_w: u32, max_h: u32) -> PathBuf {
    static MEM: OnceLock<Mutex<HashMap<(PathBuf, u32, u32), PathBuf>>> = OnceLock::new();
    let key = (path.to_path_buf(), max_w, max_h);
    let mem = MEM.get_or_init(|| Mutex::new(HashMap::new()));
    if let Some(hit) = mem.lock().unwrap().get(&key) {
        if hit.is_file() {
            return hit.clone();
        }
    }
    let Ok((w, h)) = image::image_dimensions(path) else {
        return path.to_path_buf();
    };
    if w <= max_w && h <= max_h {
        mem.lock().unwrap().insert(key, path.to_path_buf());
        return path.to_path_buf();
    }
    let mtime = path
        .metadata()
        .and_then(|m| m.modified())
        .ok()
        .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
        .map(|d| d.as_secs())
        .unwrap_or(0);
    let mut hasher = Sha256::new();
    hasher.update(path.to_string_lossy().as_bytes());
    hasher.update(format!(":{mtime}:{max_w}x{max_h}").as_bytes());
    let dir = data_dir.join("thumbs");
    let dest = dir.join(format!("{:x}.png", hasher.finalize()));
    if dest.is_file() {
        mem.lock().unwrap().insert(key, dest.clone());
        return dest;
    }
    let _ = std::fs::create_dir_all(&dir);
    if let Ok(dyn_img) = image::open(path) {
        let resized = dyn_img.resize(max_w, max_h, image::imageops::FilterType::Triangle);
        if resized.save(&dest).is_ok() {
            mem.lock().unwrap().insert(key, dest.clone());
            return dest;
        }
    }
    path.to_path_buf()
}

pub fn item(id: String, path: PathBuf, content: Stateful<Div>, cx: &Context<Desk>) -> AnyElement {
    let weak = cx.weak_entity();
    let file = path.clone();
    let content = content.on_click(cx.listener(move |this, _, w, cx| {
        if let Some(video) = media(&file) {
            this.open_preview(file.clone(), video, w, cx)
        } else {
            send(json!({"op": "open_path", "arg": file}))
        }
    }));
    div()
        .id(SharedString::from(id))
        .max_w_full()
        .child(content.context_menu(move |menu, _, _| {
            let (copy, open, folder, text, view) = (
                path.clone(),
                path.clone(),
                path.clone(),
                path.clone(),
                weak.clone(),
            );
            let open_lbl = if open.is_dir() { "打开文件夹" } else { "打开文件" };
            menu.item(PopupMenuItem::new("复制文件").on_click(move |_, w, cx| {
                if let Err(err) = native::copy_file(&copy, w, cx) {
                    let _ = view.update(cx, |this, cx| {
                        this.notice = err.to_string();
                        cx.notify()
                    });
                }
            }))
            .item(PopupMenuItem::new(open_lbl).on_click(move |_, _, _| {
                send(json!({"op": "open_path", "arg": open}))
            }))
            .item(
                PopupMenuItem::new("打开所在文件夹").on_click(move |_, _, cx| cx.reveal_path(&folder)),
            )
            .item(PopupMenuItem::new("复制文件路径").on_click(move |_, _, cx| {
                cx.write_to_clipboard(ClipboardItem::new_string(text.to_string_lossy().to_string()))
            }))
        }))
        .into_any_element()
}

pub fn tile(key: String, path: PathBuf, small: bool, data_dir: &Path, cx: &Context<Desk>) -> AnyElement {
    let icon_dir = data_dir.join("icon_cache");
    let path_str = path.to_string_lossy().to_string();
    let name = file_name(&path_str);
    let mut card = cell(format!("file-{key}"))
        .bg(rgb(WHITE))
        .border_1()
        .border_color(rgb(LINE))
        .max_w_full()
        .gap_2();
    card = match media(&path) {
        Some(false) => {
            let thumb = thumb_path(&path, data_dir, if small { 128 } else { 320 }, if small { 128 } else { 240 });
            card.h(px(if small { 52. } else { 116. })).child(
                img(thumb)
                    .size(px(if small { 44. } else { 102. }))
                    .rounded(px(5.))
                    .object_fit(ObjectFit::Contain),
            )
        }
        Some(true) => {
            let mut c = card;
            if let Some(sys_ic) = native::system_file_icon_png(&path_str, &icon_dir) {
                c = c.child(img(sys_ic).size(px(16.)).flex_shrink_0());
            } else {
                c = c.child(icon(I::GalleryVerticalEnd, 16.));
            }
            c.child(label("播放", 12., GREEN))
        }
        _ => {
            if let Some(sys_ic) = native::system_file_icon_png(&path_str, &icon_dir) {
                card.child(img(sys_ic).size(px(16.)).flex_shrink_0())
            } else {
                card.child(icon(if path.is_dir() { I::FolderOpen } else { I::File }, 15.))
            }
        }
    };
    item(
        key,
        path,
        card.child(
            label(name, 12., INK)
                .max_w(px(if small { 106. } else { 210. }))
                .truncate(),
        ),
        cx,
    )
}

pub fn popup(pos: Point<Pixels>, path: PathBuf, cx: &Context<Desk>) -> AnyElement {
    let mut menu = v_flex()
        .id("link-actions")
        .occlude()
        .bg(rgb(WHITE))
        .p_1()
        .w(px(182.))
        .rounded_md()
        .shadow_lg()
        .border_1()
        .border_color(rgb(LINE))
        .on_mouse_down_out(cx.listener(|this, _, _, cx| {
            this.link_popup = None;
            cx.notify()
        }));
    let open_lbl = if path.is_dir() { "打开文件夹" } else { "打开文件" };
    for (op, label) in ["复制文件", open_lbl, "打开所在文件夹", "复制文件路径"]
        .iter()
        .enumerate()
    {
        let file = path.clone();
        menu = menu.child(cell(format!("link-{op}")).text_color(rgb(INK)).child(*label).on_click(
            cx.listener(move |this, _, w, cx| {
                this.link_popup = None;
                match op {
                    0 => {
                        if let Err(e) = native::copy_file(&file, w, cx) {
                            this.notice = e.to_string()
                        }
                    }
                    1 => send(json!({"op": "open_path", "arg": file})),
                    2 => cx.reveal_path(&file),
                    _ => cx.write_to_clipboard(ClipboardItem::new_string(
                        file.to_string_lossy().into_owned(),
                    )),
                }
                cx.stop_propagation();
                cx.notify()
            }),
        ));
    }
    deferred(
        anchored()
            .position(pos)
            .snap_to_window_with_margin(px(8.))
            .child(menu),
    )
    .into_any_element()
}

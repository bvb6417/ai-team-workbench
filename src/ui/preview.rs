use super::*;
const BAR: f32 = 52.;

fn zoom_pan(
    pan: Point<Pixels>,
    cursor: Point<Pixels>,
    size: Size<Pixels>,
    ratio: f32,
) -> Point<Pixels> {
    let center = point(size.width * 0.5, size.height * 0.5);
    let offset = cursor - center;
    offset - (offset - pan) * ratio
}

/// Exact aspect-preserving rendered image size inside the preview canvas (matching `ObjectFit::Contain`),
/// so portrait and wide-strip images expose all surrounding letterbox margins as clickable blank backdrop.
fn fitted_image_size(dim: Option<(u32, u32)>, canvas_w: Pixels, canvas_h: Pixels) -> Size<Pixels> {
    let cw = f32::from(canvas_w).max(1.);
    let ch = f32::from(canvas_h).max(1.);
    if let Some((iw, ih)) = dim
        && iw > 0
        && ih > 0
    {
        let scale = (cw / iw as f32).min(ch / ih as f32);
        return size(
            px((iw as f32 * scale).max(1.)),
            px((ih as f32 * scale).max(1.)),
        );
    }
    size(canvas_w, canvas_h)
}

impl Desk {
    /// Open media preview as a Codex-style translucent frosted floating overlay on top of the app window.
    pub(super) fn open_preview(
        &mut self,
        path: PathBuf,
        video: bool,
        w: &mut Window,
        cx: &mut Context<Self>,
    ) {
        if !path.is_file() {
            self.notice = "文件不存在或已移动".into();
            cx.notify();
            return;
        }
        self.preview = Some(path.clone());
        self.preview_dim = if video {
            None
        } else {
            image::image_dimensions(&path).ok()
        };
        self.preview_popup = None;
        self.preview_backdrop_down = None;
        self.preview_zoom = 1.;
        self.pan = point(px(0.), px(0.));
        self.grab = None;
        self.video_mode = video;
        self.notice.clear();
        #[cfg(windows)]
        if video {
            match video::Player::new(&path, w) {
                Ok(player) => self.player = Some(player),
                Err(err) => self.notice = format!("此视频无法内嵌播放，可选择默认打开。{err}"),
            }
        }
        #[cfg(not(windows))]
        if video {
            self.notice = "此系统请使用默认播放器打开视频".into()
        }
        cx.notify();
    }

    pub(super) fn close_preview(&mut self, w: &mut Window, cx: &mut Context<Self>) {
        let Some(old) = self.preview.take() else {
            return;
        };
        if !self.video_mode {
            evict_image(old, w, cx);
        }
        #[cfg(windows)]
        {
            self.player = None;
        }
        self.preview_dim = None;
        self.preview_popup = None;
        self.preview_backdrop_down = None;
        self.grab = None;
        self.notice.clear();
    }

    fn zoom(&mut self, factor: f32, at: Option<Point<Pixels>>, w: &Window) {
        let old = self.preview_zoom;
        self.preview_zoom = (old * factor).clamp(0.1, 16.);
        let size = w.viewport_size();
        let center = point(size.width * 0.5, size.height * 0.5);
        self.pan = zoom_pan(self.pan, at.unwrap_or(center), size, self.preview_zoom / old);
        self.clamp_pan(size);
    }

    fn clamp_pan(&mut self, size: Size<Pixels>) {
        let dx = (size.width * (self.preview_zoom + 0.65)) * 0.5;
        let dy = (size.height * (self.preview_zoom + 0.65)) * 0.5;
        self.pan.x = self.pan.x.clamp(-dx, dx);
        self.pan.y = self.pan.y.clamp(-dy, dy);
    }

    fn copy_preview_image(&mut self, path: &PathBuf, cx: &mut Context<Self>) {
        let kind = match path
            .extension()
            .unwrap_or_default()
            .to_string_lossy()
            .to_ascii_lowercase()
            .as_str()
        {
            "jpg" | "jpeg" => ImageFormat::Jpeg,
            "webp" => ImageFormat::Webp,
            "gif" => ImageFormat::Gif,
            "bmp" => ImageFormat::Bmp,
            _ => ImageFormat::Png,
        };
        match std::fs::read(path) {
            Ok(data) => cx.write_to_clipboard(ClipboardItem::new_image(&gpui::Image::from_bytes(
                kind, data,
            ))),
            Err(e) => self.notice = e.to_string(),
        }
    }

    pub(super) fn preview_view(
        &self,
        path: &PathBuf,
        w: &Window,
        cx: &Context<Self>,
    ) -> AnyElement {
        let key = path.clone();
        let file = path.clone();
        let path_str = path.to_string_lossy().to_string();

        // Codex-style floating translucent pill toolbar pinned cleanly at top-left & top-right
        let pill = |id: &'static str| {
            cell(id)
                .h(px(32.))
                .rounded_full()
                .bg(rgb(WHITE))
                .border_1()
                .border_color(rgb(0xdbe3e7))
                .shadow_sm()
                .text_color(rgb(INK))
                .hover(|d| d.bg(rgb(0xf2f6f8)).text_color(rgb(INK)))
        };

        let mut right_bar = h_flex().gap_2().items_center();
        if self.video_mode {
            #[cfg(windows)]
            if let Some(player) = &self.player {
                player.layout(w);
                right_bar = right_bar
                    .child(tip(
                        pill("back10").px_3().child("−10s").on_click(cx.listener(|this, _, _, _| {
                            if let Some(p) = &this.player {
                                p.seek(-10);
                            }
                        })),
                        "后退 10 秒",
                    ))
                    .child(tip(
                        pill("play")
                            .px_3()
                            .child(if player.playing() { "暂停" } else { "播放" })
                            .on_click(cx.listener(|this, _, _, cx| {
                                if let Some(p) = &this.player {
                                    p.toggle();
                                }
                                cx.notify();
                            })),
                        "播放 / 暂停 (Space)",
                    ))
                    .child(tip(
                        pill("next10").px_3().child("+10s").on_click(cx.listener(|this, _, _, _| {
                            if let Some(p) = &this.player {
                                p.seek(10);
                            }
                        })),
                        "前进 10 秒",
                    ));
            }
        } else {
            let zoom_lbl = if (self.preview_zoom - 1.).abs() < 0.02 {
                "适应窗口".to_owned()
            } else {
                format!("{:.0}%", self.preview_zoom * 100.)
            };
            right_bar = right_bar
                .child(
                    h_flex()
                        .h(px(32.))
                        .rounded_full()
                        .bg(rgb(WHITE))
                        .border_1()
                        .border_color(rgb(0xdbe3e7))
                        .shadow_sm()
                        .px_1()
                        .gap_0p5()
                        .items_center()
                        .child(tip(
                            cell("zoom-out")
                                .h(px(26.))
                                .w(px(26.))
                                .rounded_full()
                                .justify_center()
                                .px_0()
                                .child("−")
                                .on_click(cx.listener(|this, _, w, cx| {
                                    this.zoom(0.8, None, w);
                                    cx.notify();
                                })),
                            "缩小",
                        ))
                        .child(tip(
                            cell("zoom-reset")
                                .h(px(26.))
                                .px_2()
                                .rounded_full()
                                .text_size(px(12.))
                                .text_color(rgb(INK))
                                .child(zoom_lbl)
                                .on_click(cx.listener(|this, _, _, cx| {
                                    this.preview_zoom = 1.;
                                    this.pan = point(px(0.), px(0.));
                                    cx.notify();
                                })),
                            "重置为适应窗口 (100%)",
                        ))
                        .child(tip(
                            cell("zoom-in")
                                .h(px(26.))
                                .w(px(26.))
                                .rounded_full()
                                .justify_center()
                                .px_0()
                                .child("+")
                                .on_click(cx.listener(|this, _, w, cx| {
                                    this.zoom(1.25, None, w);
                                    cx.notify();
                                })),
                            "放大",
                        )),
                )
                .child(tip(
                    pill("img-copy")
                        .px_3()
                        .child(icon(I::Copy, 14.))
                        .child("复制")
                        .on_click(cx.listener(move |this, _, _, cx| {
                            this.copy_preview_image(&key, cx);
                            cx.notify();
                        })),
                    "复制图片到剪贴板",
                ));
        }

        right_bar = right_bar
            .child(tip(
                pill("img-open")
                    .px_3()
                    .child(icon(I::ExternalLink, 14.))
                    .child("打开")
                    .on_click({
                        let arg = path_str.clone();
                        move |_, _, _| send(json!({"op": "open_path", "arg": arg}))
                    }),
                "使用系统默认程序打开",
            ))
            .child(tip(
                pill("img-folder")
                    .w(px(32.))
                    .px_0()
                    .justify_center()
                    .child(icon(I::FolderOpen, 15.))
                    .on_click(move |_, _, cx| cx.reveal_path(&file)),
                "打开所在文件夹",
            ))
            .child(tip(
                pill("img-close")
                    .w(px(32.))
                    .px_0()
                    .justify_center()
                    .hover(|d| d.bg(rgb(0xffe6e4)).text_color(rgb(RED)).border_color(rgb(0xf5b8b4)))
                    .child(icon(I::Close, 16.))
                    .on_click(cx.listener(|this, _, w, cx| {
                        this.close_preview(w, cx);
                        cx.notify();
                    })),
                "关闭预览 (Esc / 点击空白处)",
            ))
            .on_mouse_down(
                MouseButton::Left,
                cx.listener(|this, _, _, cx| {
                    this.preview_backdrop_down = None;
                    cx.stop_propagation();
                }),
            );

        let top_bar = h_flex()
            .h(px(BAR))
            .w_full()
            .px_5()
            .pt_2()
            .justify_between()
            .items_center()
            .flex_shrink_0()
            .child(
                h_flex()
                    .h(px(32.))
                    .max_w(px(420.))
                    .px_3()
                    .rounded_full()
                    .bg(rgb(WHITE))
                    .border_1()
                    .border_color(rgb(0xdbe3e7))
                    .shadow_sm()
                    .gap_2()
                    .items_center()
                    .on_mouse_down(
                        MouseButton::Left,
                        cx.listener(|this, _, _, cx| {
                            this.preview_backdrop_down = None;
                            cx.stop_propagation();
                        }),
                    )
                    .child(icon(if self.video_mode { I::GalleryVerticalEnd } else { I::Frame }, 14.))
                    .child(
                        label(file_name(&path_str), 12.5, INK)
                            .font_weight(FontWeight::MEDIUM)
                            .truncate(),
                    ),
            )
            .child(right_bar);

        let view = w.viewport_size();
        let canvas_w = (view.width - px(96.)).max(px(320.));
        let canvas_h = (view.height - px(BAR + 64.)).max(px(240.));
        let zoom = self.preview_zoom;
        let fit = fitted_image_size(self.preview_dim, canvas_w, canvas_h);
        let img_w = fit.width * zoom;
        let img_h = fit.height * zoom;

        let canvas = div()
            .id("media-canvas")
            .relative()
            .flex_1()
            .min_h_0()
            .w_full()
            .overflow_hidden()
            .on_mouse_down(
                MouseButton::Right,
                cx.listener(|this, e: &MouseDownEvent, _, cx| {
                    this.preview_backdrop_down = None;
                    this.preview_popup = Some(e.position);
                    cx.stop_propagation();
                    cx.notify();
                }),
            )
            .when(!self.video_mode, |d| {
                d.on_scroll_wheel(cx.listener(|this, ev: &ScrollWheelEvent, w, cx| {
                    this.preview_popup = None;
                    let y = f32::from(ev.delta.pixel_delta(px(30.)).y);
                    this.zoom((y * 0.004).clamp(-0.6, 0.6).exp(), Some(ev.position), w);
                    cx.stop_propagation();
                    cx.notify();
                }))
                .on_mouse_move(cx.listener(|this, e: &MouseMoveEvent, w, cx| {
                    if let Some(origin) = this.grab {
                        if e.pressed_button == Some(MouseButton::Left) {
                            this.pan = e.position - origin;
                            this.clamp_pan(w.viewport_size());
                        } else {
                            this.grab = None;
                        }
                        cx.notify();
                    }
                }))
                .child(
                    div()
                        .id("preview-image")
                        .absolute()
                        .w(img_w)
                        .h(img_h)
                        .left((view.width - img_w) * 0.5 + self.pan.x)
                        .top(((view.height - px(BAR)) - img_h) * 0.5 + self.pan.y)
                        .rounded(px(10.))
                        .overflow_hidden()
                        .border_1()
                        .border_color(rgba(0x1a2a3518))
                        .shadow_md()
                        .cursor(if self.grab.is_some() {
                            CursorStyle::ClosedHand
                        } else {
                            CursorStyle::OpenHand
                        })
                        .on_mouse_down(
                            MouseButton::Left,
                            cx.listener(|this, e: &MouseDownEvent, _, cx| {
                                this.preview_backdrop_down = None;
                                if this.preview_popup.is_some() {
                                    this.preview_popup = None;
                                    cx.stop_propagation();
                                    cx.notify();
                                    return;
                                }
                                if e.click_count == 2 {
                                    this.preview_zoom = 1.;
                                    this.pan = point(px(0.), px(0.));
                                    this.grab = None;
                                } else {
                                    this.grab = Some(e.position - this.pan);
                                }
                                cx.stop_propagation();
                                cx.notify();
                            }),
                        )
                        .child(img(path.clone()).size_full().object_fit(ObjectFit::Contain)),
                )
            })
            .when(!self.notice.is_empty(), |d| {
                d.child(label(self.notice.clone(), 14., RED).p_4())
            });

        let ctx_menu = self.preview_popup.map(|pos| {
            let p_img = path.clone();
            let p_file = path.clone();
            let p_open = path.clone();
            let p_dir = path.clone();
            let p_txt = path.to_string_lossy().to_string();
            let mut menu = v_flex()
                .id("preview-actions")
                .occlude()
                .bg(rgb(WHITE))
                .p_1()
                .w(px(188.))
                .rounded_md()
                .shadow_lg()
                .border_1()
                .border_color(rgb(LINE))
                .on_mouse_down(
                    MouseButton::Left,
                    cx.listener(|this, _, _, cx| {
                        this.preview_backdrop_down = None;
                        cx.stop_propagation();
                    }),
                )
                .on_mouse_down_out(cx.listener(|this, e: &MouseDownEvent, _, cx| {
                    this.preview_popup = None;
                    this.preview_backdrop_down = None;
                    if e.button == MouseButton::Left {
                        cx.stop_propagation();
                    }
                    cx.notify();
                }));
            if !self.video_mode {
                menu = menu.child(
                    cell("pm-copy-img")
                        .text_color(rgb(INK))
                        .child(icon(I::Copy, 13.))
                        .child("复制图片")
                        .on_click(cx.listener(move |this, _, _, cx| {
                            this.preview_popup = None;
                            this.copy_preview_image(&p_img, cx);
                            cx.stop_propagation();
                            cx.notify();
                        })),
                );
            }
            menu = menu
                .child(
                    cell("pm-copy-file")
                        .text_color(rgb(INK))
                        .child(icon(I::File, 13.))
                        .child("复制文件")
                        .on_click(cx.listener(move |this, _, w, cx| {
                            this.preview_popup = None;
                            if let Err(e) = native::copy_file(&p_file, w, cx) {
                                this.notice = e.to_string();
                            }
                            cx.stop_propagation();
                            cx.notify();
                        })),
                )
                .child(
                    cell("pm-open")
                        .text_color(rgb(INK))
                        .child(icon(I::ExternalLink, 13.))
                        .child("默认程序打开")
                        .on_click(cx.listener(move |this, _, _, cx| {
                            this.preview_popup = None;
                            send(json!({"op": "open_path", "arg": p_open}));
                            cx.stop_propagation();
                            cx.notify();
                        })),
                )
                .child(
                    cell("pm-dir")
                        .text_color(rgb(INK))
                        .child(icon(I::FolderOpen, 13.))
                        .child("打开所在文件夹")
                        .on_click(cx.listener(move |this, _, _, cx| {
                            this.preview_popup = None;
                            cx.reveal_path(&p_dir);
                            cx.stop_propagation();
                            cx.notify();
                        })),
                )
                .child(
                    cell("pm-path")
                        .text_color(rgb(INK))
                        .child(icon(I::Copy, 13.))
                        .child("复制文件路径")
                        .on_click(cx.listener(move |this, _, _, cx| {
                            this.preview_popup = None;
                            cx.write_to_clipboard(ClipboardItem::new_string(p_txt.clone()));
                            cx.stop_propagation();
                            cx.notify();
                        })),
                );
            if !self.video_mode {
                menu = menu
                    .child(div().h(px(1.)).my_1().bg(rgb(LINE)))
                    .child(
                        cell("pm-zin")
                            .text_color(rgb(INK))
                            .child("放大 (+25%)")
                            .on_click(cx.listener(|this, _, w, cx| {
                                this.preview_popup = None;
                                this.zoom(1.25, None, w);
                                cx.stop_propagation();
                                cx.notify();
                            })),
                    )
                    .child(
                        cell("pm-zout")
                            .text_color(rgb(INK))
                            .child("缩小 (−20%)")
                            .on_click(cx.listener(|this, _, w, cx| {
                                this.preview_popup = None;
                                this.zoom(0.8, None, w);
                                cx.stop_propagation();
                                cx.notify();
                            })),
                    )
                    .child(
                        cell("pm-reset")
                            .text_color(rgb(INK))
                            .child("适应窗口 (100%)")
                            .on_click(cx.listener(|this, _, _, cx| {
                                this.preview_popup = None;
                                this.preview_zoom = 1.;
                                this.pan = point(px(0.), px(0.));
                                cx.stop_propagation();
                                cx.notify();
                            })),
                    );
            }
            menu = menu
                .child(div().h(px(1.)).my_1().bg(rgb(LINE)))
                .child(
                    cell("pm-close")
                        .text_color(rgb(RED))
                        .child(icon(I::Close, 13.))
                        .child("关闭预览 (Esc)")
                        .on_click(cx.listener(|this, _, w, cx| {
                            this.close_preview(w, cx);
                            cx.stop_propagation();
                            cx.notify();
                        })),
                );
            deferred(
                anchored()
                    .position(pos)
                    .snap_to_window_with_margin(px(8.))
                    .child(menu),
            )
            .into_any_element()
        });

        div()
            .id("preview-overlay")
            .absolute()
            .inset_0()
            .occlude()
            .bg(rgba(0xf5f8faec))
            .text_color(rgb(INK))
            .when(cfg!(windows), |d| d.font_family("Microsoft YaHei UI"))
            .on_mouse_down(
                MouseButton::Left,
                cx.listener(|this, e: &MouseDownEvent, _, cx| {
                    if this.preview_popup.is_some() {
                        this.preview_popup = None;
                        this.preview_backdrop_down = None;
                    } else {
                        this.preview_backdrop_down = Some(e.position);
                    }
                    cx.stop_propagation();
                    cx.notify();
                }),
            )
            .on_mouse_up(
                MouseButton::Left,
                cx.listener(|this, e: &MouseUpEvent, w, cx| {
                    let down = this.preview_backdrop_down.take();
                    let was_grab = this.grab.take().is_some();
                    if !was_grab
                        && let Some(origin) = down
                        && f32::from(e.position.x - origin.x).abs() <= 6.
                        && f32::from(e.position.y - origin.y).abs() <= 6.
                    {
                        this.close_preview(w, cx);
                    }
                    cx.stop_propagation();
                    cx.notify();
                }),
            )
            .on_mouse_up_out(
                MouseButton::Left,
                cx.listener(|this, _, _, cx| {
                    this.preview_backdrop_down = None;
                    this.grab = None;
                    cx.notify();
                }),
            )
            .child(v_flex().size_full().child(top_bar).child(canvas))
            .when_some(ctx_menu, |d, m| d.child(m))
            .into_any_element()
    }
}

#[cfg(test)]
mod tests {
    use super::{fitted_image_size, zoom_pan};
    use gpui::{point, px, size};
    #[test]
    fn zoom_keeps_anchor() {
        let a = point(px(50.), px(40.));
        let size = size(px(800.), px(656.));
        let from = point(px(0.), px(0.));
        let zoomed = zoom_pan(from, a, size, 2.);
        assert_eq!(zoom_pan(zoomed, a, size, 0.5), from);
    }

    #[test]
    fn fitted_image_size_hugs_portrait_and_landscape_aspect() {
        let portrait = fitted_image_size(Some((500, 1000)), px(1200.), px(800.));
        assert!((f32::from(portrait.width) - 400.).abs() < 0.5);
        assert!((f32::from(portrait.height) - 800.).abs() < 0.5);

        let wide = fitted_image_size(Some((1600, 200)), px(1200.), px(800.));
        assert!((f32::from(wide.width) - 1200.).abs() < 0.5);
        assert!((f32::from(wide.height) - 150.).abs() < 0.5);
    }
}

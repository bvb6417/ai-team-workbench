#![recursion_limit = "256"]
#![cfg_attr(windows, windows_subsystem = "windows")]
use gpui::*;
use gpui_component::{Root, Theme, ThemeMode, TitleBar};
use gpui_component_assets::Assets;
#[cfg(windows)]
mod claude_pty;
mod desktop;
mod engines;
mod host;
mod http_srv;
mod ipc;
mod math;
mod mobile;
mod peer;
mod scheduler;
mod settings;
mod speech;
mod state;
mod storage;
#[cfg(test)]
mod tests;
mod timeline;
mod tools;
mod transfer;
mod tunnel;
mod ui;

fn main() {
    if std::env::args().any(|s| s == "--window") {
        window_main();
        return;
    }
    if let Err(e) = host::run() {
        eprintln!("{e:#}");
        #[cfg(windows)]
        if !std::env::args().any(|s| s == "--stdio") {
            let msg = format!("{e:#}\0").encode_utf16().collect::<Vec<_>>();
            unsafe {
                windows_sys::Win32::UI::WindowsAndMessaging::MessageBoxW(
                    std::ptr::null_mut(),
                    msg.as_ptr(),
                    windows_sys::core::w!("AI 员工群"),
                    16,
                );
            }
        }
        std::process::exit(1)
    }
}

fn parse_saved_bounds(cx: &App) -> WindowBounds {
    if let Ok(raw) = std::env::var("TEAM_BOUNDS")
        && let Ok(v) = serde_json::from_str::<serde_json::Value>(&raw)
    {
        let raw_w = v["w"].as_f64().unwrap_or(1440.);
        let raw_h = v["h"].as_f64().unwrap_or(900.);
        let maximized = v["maximized"].as_bool().unwrap_or(false);
        // Upgrade old untouched default (1220x790) smoothly to the new roomier default (1440x900)
        if !maximized && (raw_w - 1220.).abs() <= 10. && (raw_h - 790.).abs() <= 10. {
            return WindowBounds::Windowed(Bounds::centered(None, size(px(1440.), px(900.)), cx));
        }
        let w = raw_w.clamp(900., 3200.) as f32;
        let h = raw_h.clamp(580., 2000.) as f32;
        let bounds = if let (Some(x), Some(y)) = (v["x"].as_f64(), v["y"].as_f64()) {
            Bounds::new(point(px(x as f32), px(y as f32)), size(px(w), px(h)))
        } else {
            Bounds::centered(None, size(px(w), px(h)), cx)
        };
        if maximized {
            return WindowBounds::Maximized(bounds);
        }
        return WindowBounds::Windowed(bounds);
    }
    WindowBounds::Windowed(Bounds::centered(None, size(px(1440.), px(900.)), cx))
}

fn window_main() {
    Application::new().with_assets(Assets).run(|cx| {
        gpui_component::init(cx);
        Theme::change(ThemeMode::Light, None, cx);
        cx.on_window_closed(|cx| {
            if cx.windows().is_empty() {
                cx.quit()
            }
        })
        .detach();
        let window_bounds = parse_saved_bounds(cx);
        let opts = WindowOptions {
            titlebar: Some(TitlebarOptions {
                title: Some("AI 员工群 · Rust".into()),
                ..TitleBar::title_bar_options()
            }),
            window_min_size: Some(size(px(900.), px(580.))),
            window_bounds: Some(window_bounds),
            ..Default::default()
        };
        cx.open_window(opts, |window, cx| {
            let desk = cx.new(|cx| ui::Desk::new(window, cx));
            cx.new(|cx| Root::new(desk, window, cx))
        })
        .expect("GPUI window");
        cx.activate(true);
    });
}

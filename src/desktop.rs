//! Window, single-instance wake, OS file opening, system tray, and clickable notifications.
use crate::{engines::cmd, host::Event};
use anyhow::Result;
use crossbeam_channel::Sender;
use serde_json::{Value as V, json};
use std::{
    fs,
    io::{self, BufRead, Write},
    path::Path,
    process::{Child, Stdio},
    sync::Mutex,
    thread,
    time::Duration,
};

static LAST_NOTIFY_CONV: std::sync::OnceLock<Mutex<String>> = std::sync::OnceLock::new();

pub struct WindowHost {
    child: Option<Child>,
    pub tx: Sender<Event>,
    stdio: bool,
    pub opened: bool,
    generation: u64,
}

impl WindowHost {
    pub fn new(tx: Sender<Event>, stdio: bool) -> Self {
        Self {
            child: None,
            tx,
            stdio,
            opened: false,
            generation: 0,
        }
    }

    pub fn show(&mut self, assets: &Path, data_dir: &Path) -> Result<()> {
        self.show_with_bounds(assets, data_dir, &V::Null)
    }

    pub fn show_with_bounds(&mut self, assets: &Path, data_dir: &Path, bounds: &V) -> Result<()> {
        if cfg!(test) {
            return Ok(());
        }
        if self.opened {
            self.emit(json!({"type": "activate"}));
            return Ok(());
        }
        let reader: Box<dyn BufRead + Send> = if self.stdio {
            Box::new(io::BufReader::new(io::stdin()))
        } else {
            let mut c = cmd(std::env::current_exe()?);
            c.arg("--window")
                .env("TEAM_ASSETS", assets)
                .env("TEAM_DATA_DIR", data_dir)
                .stdin(Stdio::piped())
                .stdout(Stdio::piped());
            if bounds.is_object() {
                c.env("TEAM_BOUNDS", bounds.to_string());
            }
            let mut child = c.spawn()?;
            let r = child.stdout.take().unwrap();
            self.child = Some(child);
            Box::new(io::BufReader::new(r))
        };
        self.generation += 1;
        self.opened = true;
        let gen_id = self.generation;
        let tx = self.tx.clone();
        thread::spawn(move || {
            for line in reader.lines().map_while(Result::ok) {
                if let Ok(value) = serde_json::from_str::<V>(&line)
                    && value["op"].is_string()
                    && tx.send(Event::Input(value)).is_err()
                {
                    break;
                }
            }
            let _ = tx.send(Event::Closed(gen_id));
        });
        Ok(())
    }

    pub fn close(&mut self, gen_id: u64) -> bool {
        if self.generation != gen_id {
            return false;
        }
        self.opened = false;
        if let Some(mut c) = self.child.take() {
            drop(c.stdin.take());
            let _ = c.wait();
        }
        self.stdio
    }

    pub fn emit(&mut self, v: V) {
        if self.stdio {
            println!("{v}");
            let _ = io::stdout().flush();
        } else if let Some(w) = self.child.as_mut().and_then(|c| c.stdin.as_mut()) {
            let _ = writeln!(w, "{v}");
        }
    }
}

/// Safely open a file or directory with the OS default handler (immune to `#`/`%`/CJK/`/` URL issues).
pub fn open_path(path: &Path) {
    #[cfg(windows)]
    let path_buf = {
        let raw = path.to_string_lossy();
        let norm = raw.strip_prefix(r"\\?\").unwrap_or(&raw).replace('/', "\\");
        std::path::PathBuf::from(norm)
    };
    #[cfg(not(windows))]
    let path_buf = path.to_path_buf();
    if !path_buf.exists() {
        return;
    }
    #[cfg(windows)]
    {
        use std::os::windows::ffi::OsStrExt;
        let wide = path_buf.as_os_str().encode_wide().chain([0]).collect::<Vec<_>>();
        std::thread::spawn(move || unsafe {
            windows_sys::Win32::UI::Shell::ShellExecuteW(
                std::ptr::null_mut(),
                std::ptr::null(),
                wide.as_ptr(),
                std::ptr::null(),
                std::ptr::null(),
                1,
            );
        });
    }
    #[cfg(target_os = "macos")]
    {
        let _ = cmd("open").arg(path).spawn();
    }
    #[cfg(target_os = "linux")]
    {
        let _ = cmd("xdg-open").arg(path).spawn();
    }
}

#[cfg(windows)]
fn wake_event_name(home: &Path) -> Vec<u16> {
    use sha2::{Digest, Sha256};
    let hash = format!("{:x}", Sha256::digest(home.to_string_lossy().to_lowercase().as_bytes()));
    format!("Local\\AITeamNativeWake_{}\0", &hash[..16])
        .encode_utf16()
        .collect()
}

pub fn single_instance(home: &Path, tx: Sender<Event>) -> Result<Option<fs::File>> {
    fs::create_dir_all(home)?;
    let lock = fs::OpenOptions::new()
        .create(true)
        .read(true)
        .write(true)
        .truncate(false)
        .open(home.join("instance.lock"))?;
    let path = home.join("activate");
    if let Err(e) = fs2::FileExt::try_lock_exclusive(&lock) {
        if e.kind() != io::ErrorKind::WouldBlock && e.raw_os_error() != Some(33) {
            return Err(e.into());
        }
        #[cfg(windows)]
        unsafe {
            use windows_sys::Win32::Foundation::CloseHandle;
            use windows_sys::Win32::System::Threading::{EVENT_MODIFY_STATE, OpenEventW, SetEvent};
            let name = wake_event_name(home);
            let ev = OpenEventW(EVENT_MODIFY_STATE, 0, name.as_ptr());
            if !ev.is_null() {
                SetEvent(ev);
                CloseHandle(ev);
            }
        }
        let _ = fs::write(path, crate::storage::id());
        return Ok(None);
    }

    // Instant Win32 event wakeup thread (0ms latency)
    #[cfg(windows)]
    {
        let name = wake_event_name(home);
        let tx_ev = tx.clone();
        thread::spawn(move || unsafe {
            use windows_sys::Win32::System::Threading::{CreateEventW, INFINITE, WaitForSingleObject};
            let ev = CreateEventW(std::ptr::null(), 0, 0, name.as_ptr());
            if ev.is_null() {
                return;
            }
            while WaitForSingleObject(ev, INFINITE) == 0 {
                if tx_ev.send(Event::Show).is_err() {
                    break;
                }
            }
        });
    }

    // Cross-platform file watcher fallback
    thread::spawn(move || {
        let mut last = fs::read(&path).ok();
        loop {
            thread::sleep(Duration::from_millis(650));
            let current = fs::read(&path).ok();
            if current != last {
                last = current;
                if tx.send(Event::Show).is_err() {
                    break;
                }
            }
        }
    });
    Ok(Some(lock))
}

#[cfg(not(windows))]
pub fn tray(_: Sender<Event>) -> bool {
    false
}

#[cfg(windows)]
pub fn tray(tx: Sender<Event>) -> bool {
    use tray_icon::{
        Icon, MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent,
        menu::{Menu, MenuEvent, MenuItem},
    };
    use windows_sys::Win32::UI::WindowsAndMessaging::*;
    const NIN_BALLOONUSERCLICK: usize = 0x0405;
    let (notify_ready, rx) = crossbeam_channel::bounded(1);
    thread::spawn(move || {
        let menu = Menu::new();
        let open = MenuItem::new("打开 AI 员工群", true, None);
        let hide = MenuItem::new("隐藏到托盘", true, None);
        let exit = MenuItem::new("退出", true, None);
        let _ = menu.append_items(&[&open, &hide, &exit]);
        let image = image::load_from_memory(include_bytes!("../assets/app_icon.png"))
            .unwrap()
            .thumbnail_exact(32, 32)
            .into_rgba8();
        let icon = Icon::from_rgba(image.into_raw(), 32, 32).unwrap();
        let Ok(_item) = TrayIconBuilder::new()
            .with_icon(icon)
            .with_tooltip("AI 员工群 · Rust")
            .with_menu(Box::new(menu))
            .with_menu_on_left_click(false)
            .build()
        else {
            return;
        };
        TRAY.store(
            _item.window_handle() as usize,
            std::sync::atomic::Ordering::Release,
        );
        let _ = notify_ready.send(true);
        unsafe {
            let mut msg: MSG = std::mem::zeroed();
            while GetMessageW(&mut msg, std::ptr::null_mut(), 0, 0) > 0 {
                if msg.lParam as usize == NIN_BALLOONUSERCLICK {
                    let cid = LAST_NOTIFY_CONV
                        .get_or_init(|| Mutex::new(String::new()))
                        .lock()
                        .unwrap()
                        .clone();
                    if !cid.is_empty() {
                        let _ = tx.send(Event::ShowConversation(cid));
                    } else {
                        let _ = tx.send(Event::Show);
                    }
                }
                TranslateMessage(&msg);
                DispatchMessageW(&msg);
                while let Ok(e) = MenuEvent::receiver().try_recv() {
                    if &e.id == exit.id() {
                        let _ = tx.send(Event::Input(json!({"op": "quit"})));
                        return;
                    }
                    if &e.id == open.id() {
                        let _ = tx.send(Event::Show);
                    }
                    if &e.id == hide.id() {
                        let _ = tx.send(Event::Input(json!({"op": "hide_window"})));
                    }
                }
                while let Ok(e) = TrayIconEvent::receiver().try_recv() {
                    if matches!(
                        e,
                        TrayIconEvent::Click {
                            button: MouseButton::Left,
                            button_state: MouseButtonState::Up,
                            ..
                        }
                    ) {
                        let _ = tx.send(Event::Show);
                    }
                }
            }
        }
    });
    rx.recv_timeout(Duration::from_secs(2)).unwrap_or(false)
}

#[cfg(windows)]
static TRAY: std::sync::atomic::AtomicUsize = std::sync::atomic::AtomicUsize::new(0);

pub fn notify(title: &str, body: &str, conv_id: &str) {
    if let Ok(mut slot) = LAST_NOTIFY_CONV.get_or_init(|| Mutex::new(String::new())).lock() {
        *slot = conv_id.to_owned();
    }
    #[cfg(windows)]
    unsafe {
        use windows_sys::Win32::UI::Shell::*;
        let hwnd = TRAY.load(std::sync::atomic::Ordering::Acquire);
        if hwnd == 0 {
            return;
        }
        let mut n: NOTIFYICONDATAW = std::mem::zeroed();
        n.cbSize = std::mem::size_of_val(&n) as u32;
        n.hWnd = hwnd as _;
        n.uFlags = NIF_INFO;
        n.dwInfoFlags = NIIF_INFO;
        for (a, c) in n.szInfoTitle.iter_mut().zip(title.encode_utf16().take(63)) {
            *a = c;
        }
        for (a, c) in n.szInfo.iter_mut().zip(body.encode_utf16().take(255)) {
            *a = c;
        }
        for i in 1..=2 {
            n.uID = i;
            if Shell_NotifyIconW(NIM_MODIFY, &n) != 0 {
                break;
            }
        }
    }
    #[cfg(target_os = "linux")]
    let _ = cmd("notify-send").args([title, body]).status();
    #[cfg(target_os = "macos")]
    let _ = cmd("osascript")
        .args([
            "-e",
            &format!(
                "display notification \"{}\" with title \"{}\"",
                body.replace('"', "'"),
                title.replace('"', "'")
            ),
        ])
        .status();
}

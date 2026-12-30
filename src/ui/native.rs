//! Windows integration for the application's own window, file dialogs and clipboard.
use super::*;
use anyhow::{Result,ensure,Context as _};
use std::path::Path;

pub fn pick(w:&Window,cx:&App,dirs:bool,multiple:bool)->impl std::future::Future<Output=Result<Vec<PathBuf>>>+use<>{
    #[cfg(windows)] {
        let _=cx;
        let (tx,rx)=async_channel::bounded(1);
        let owner=win::handle(w) as usize;
        std::thread::spawn(move||{let _=tx.send_blocking(win::dialog(owner,dirs,multiple));});
        async move{rx.recv().await?}
    }
    #[cfg(not(windows))] {
        let rx=cx.prompt_for_paths(PathPromptOptions{files:!dirs,directories:dirs,multiple,prompt:None});
        async move{Ok(rx.await??.unwrap_or_default())}
    }
}

#[cfg(windows)]
pub mod win {
    use super::*;
    use std::{cell::Cell,os::windows::ffi::{OsStringExt,OsStrExt}};
    use windows_sys::Win32::{Foundation::HWND,System::{DataExchange::*,Memory::*},UI::{Shell::*,WindowsAndMessaging::*,Input::Ime::*}};
    use raw_window_handle::{HasWindowHandle,RawWindowHandle};
    pub fn handle(w:&Window)->HWND{
        if let Ok(h)=HasWindowHandle::window_handle(w) && let RawWindowHandle::Win32(raw)=h.as_raw(){return raw.hwnd.get() as HWND}
        std::ptr::null_mut()
    }
    thread_local!{static COMPOSING:Cell<bool>=const{Cell::new(false)};}
    pub fn composing()->bool{COMPOSING.get()}
    unsafe fn translate_ime(hwnd:HWND,msg:u32,wp:usize,lp:isize){
        let m=MSG{
            hwnd,
            message:msg,
            wParam:wp,
            lParam:lp,
            time:0,
            pt:windows_sys::Win32::Foundation::POINT{x:0,y:0},
        };
        unsafe{TranslateMessage(&m);}
    }
    unsafe extern "system" fn proc(hwnd:HWND,msg:u32,wp:usize,lp:isize,_:usize,_:usize)->isize{
        const VK_PROCESSKEY:usize=0xE5;
        unsafe{
            match msg{
                WM_IME_STARTCOMPOSITION=>COMPOSING.set(true),
                WM_IME_ENDCOMPOSITION|WM_KILLFOCUS=>COMPOSING.set(false),
                WM_IME_COMPOSITION if lp==0=>COMPOSING.set(false),
                // Windows sets VK_PROCESSKEY whenever an IME (e.g. Sogou / MS Pinyin) claims a key.
                // GPUI 0.2.2 unwraps VK_PROCESSKEY via ImmGetVirtualKey and routes Backspace/Enter to
                // InputState if marked_text_range is empty (floating IME popups), stealing IME focus.
                // Forward directly to TranslateMessage so the IME handles it untouched.
                WM_KEYDOWN if wp==VK_PROCESSKEY=>{
                    translate_ime(hwnd,msg,wp,lp);
                    return 0;
                }
                WM_KEYUP if wp==VK_PROCESSKEY=>return 0,
                WM_KEYDOWN if matches!(wp,8|9|13|27|32|33..=40|46)=>{
                    let ctx=ImmGetContext(hwnd);
                    let mut active=composing();
                    if !ctx.is_null(){
                        active|=ImmGetCompositionStringW(ctx,GCS_COMPSTR,std::ptr::null_mut(),0)>0;
                        ImmReleaseContext(hwnd,ctx);
                    }
                    if active{
                        translate_ime(hwnd,msg,wp,lp);
                        return 0;
                    }
                    if wp==13 && lp&(1<<30)!=0{return 0}
                }
                WM_CHAR if matches!(wp,8|13|27)=>{
                    let ctx=ImmGetContext(hwnd);
                    let mut active=composing();
                    if !ctx.is_null(){
                        active|=ImmGetCompositionStringW(ctx,GCS_COMPSTR,std::ptr::null_mut(),0)>0;
                        ImmReleaseContext(hwnd,ctx);
                    }
                    if active{return 0}
                }
                WM_NCDESTROY=>{RemoveWindowSubclass(hwnd,Some(proc),1);}
                _=>{}
            }
            DefSubclassProc(hwnd,msg,wp,lp)
        }
    }
    pub fn install(w:&Window){
        unsafe{SetWindowSubclass(handle(w),Some(proc),1,0);}
    }

    pub fn dialog(owner:usize,dir:bool,multiple:bool)->Result<Vec<PathBuf>>{
        use windows::Win32::{System::Com::{CoInitializeEx,CoUninitialize,COINIT_APARTMENTTHREADED,CoCreateInstance,CLSCTX_INPROC_SERVER,CoTaskMemFree},UI::Shell::{FileOpenDialog,IFileOpenDialog,FOS_FORCEFILESYSTEM,FOS_NOCHANGEDIR,FOS_DONTADDTORECENT,FOS_ALLOWMULTISELECT,FOS_PICKFOLDERS,FOS_FILEMUSTEXIST,SIGDN_FILESYSPATH}};
        struct Sta;
        impl Drop for Sta{fn drop(&mut self){unsafe{CoUninitialize()}}}
        unsafe{
            CoInitializeEx(None,COINIT_APARTMENTTHREADED).ok()?;
            let _sta=Sta;
            let picker:IFileOpenDialog=CoCreateInstance(&FileOpenDialog,None,CLSCTX_INPROC_SERVER)?;
            let mut options=picker.GetOptions()?|FOS_FORCEFILESYSTEM|FOS_NOCHANGEDIR|FOS_DONTADDTORECENT;
            if dir{options|=FOS_PICKFOLDERS}else{options|=FOS_FILEMUSTEXIST}
            if multiple{options|=FOS_ALLOWMULTISELECT}
            picker.SetOptions(options)?;
            if let Err(e)=picker.Show(Some(windows::Win32::Foundation::HWND(owner as _))){
                if e.code().0 as u32==0x800704c7{return Ok(vec![])}
                return Err(e.into())
            }
            let items=picker.GetResults()?;
            let mut paths=Vec::new();
            for i in 0..items.GetCount()?{
                let name=items.GetItemAt(i)?.GetDisplayName(SIGDN_FILESYSPATH)?;
                paths.push(PathBuf::from(std::ffi::OsString::from_wide(name.as_wide())));
                CoTaskMemFree(Some(name.0.cast()));
            }
            Ok(paths)
        }
    }
    struct Clip;
    impl Clip{
        fn acquire(w:&Window)->Result<Self>{
            for _ in 0..4{
                if unsafe{OpenClipboard(handle(w))}!=0{return Ok(Clip)}
                std::thread::sleep(std::time::Duration::from_millis(15));
            }
            anyhow::bail!("剪贴板正忙")
        }
    }
    impl Drop for Clip{fn drop(&mut self){unsafe{CloseClipboard();}}}

    /// Extract a 32x32 HiDPI native Windows Shell icon for any file extension or folder via
    /// `SHGetFileInfoW(SHGFI_USEFILEATTRIBUTES)`, returning top-down 32-bit BGRA bytes.
    pub fn shell_icon_bgra(ext_or_dir: &str) -> Option<(u32, u32, Vec<u8>)> {
        use windows_sys::Win32::{
            Graphics::Gdi::*,
            Storage::FileSystem::{FILE_ATTRIBUTE_DIRECTORY, FILE_ATTRIBUTE_NORMAL},
        };
        let is_dir = ext_or_dir == "__dir__";
        let dummy_name = if is_dir {
            "folder".to_owned()
        } else if ext_or_dir.starts_with('.') {
            format!("file{ext_or_dir}")
        } else {
            "file".to_owned()
        };
        let wide: Vec<u16> = dummy_name.encode_utf16().chain(std::iter::once(0)).collect();
        let attrs = if is_dir {
            FILE_ATTRIBUTE_DIRECTORY
        } else {
            FILE_ATTRIBUTE_NORMAL
        };
        let flags = SHGFI_ICON | SHGFI_LARGEICON | SHGFI_USEFILEATTRIBUTES;
        unsafe {
            let mut sfi: SHFILEINFOW = std::mem::zeroed();
            let ok = SHGetFileInfoW(
                wide.as_ptr(),
                attrs,
                &mut sfi,
                std::mem::size_of::<SHFILEINFOW>() as u32,
                flags,
            );
            if ok == 0 || sfi.hIcon.is_null() {
                return None;
            }
            let hicon = sfi.hIcon;
            let mut ii: ICONINFO = std::mem::zeroed();
            if GetIconInfo(hicon, &mut ii) == 0 {
                DestroyIcon(hicon);
                return None;
            }
            let res = (|| -> Option<(u32, u32, Vec<u8>)> {
                let mut bm: BITMAP = std::mem::zeroed();
                let bmp_handle = if !ii.hbmColor.is_null() { ii.hbmColor } else { ii.hbmMask };
                if bmp_handle.is_null()
                    || GetObjectW(bmp_handle as _, std::mem::size_of::<BITMAP>() as i32, &mut bm as *mut _ as _) == 0
                {
                    return None;
                }
                let w = bm.bmWidth.max(1) as u32;
                let h = if ii.hbmColor.is_null() {
                    (bm.bmHeight / 2).max(1) as u32
                } else {
                    bm.bmHeight.max(1) as u32
                };
                let hdc = GetDC(std::ptr::null_mut());
                if hdc.is_null() {
                    return None;
                }
                let mut bmi: BITMAPINFO = std::mem::zeroed();
                bmi.bmiHeader.biSize = std::mem::size_of::<BITMAPINFOHEADER>() as u32;
                bmi.bmiHeader.biWidth = w as i32;
                bmi.bmiHeader.biHeight = -(h as i32); // top-down
                bmi.bmiHeader.biPlanes = 1;
                bmi.bmiHeader.biBitCount = 32;
                bmi.bmiHeader.biCompression = BI_RGB;

                let mut bgra = vec![0u8; (w * h * 4) as usize];
                if !ii.hbmColor.is_null() {
                    GetDIBits(hdc, ii.hbmColor, 0, h, bgra.as_mut_ptr() as _, &mut bmi, DIB_RGB_COLORS);
                }
                // If icon uses legacy 0-alpha color bitmap + 1-bit monochrome AND mask, reconstruct alpha!
                let has_alpha = bgra.chunks_exact(4).any(|px| px[3] != 0);
                if !has_alpha && !ii.hbmMask.is_null() {
                    let mut mask = vec![0u8; (w * h * 4) as usize];
                    GetDIBits(hdc, ii.hbmMask, 0, h, mask.as_mut_ptr() as _, &mut bmi, DIB_RGB_COLORS);
                    for (px, mpx) in bgra.chunks_exact_mut(4).zip(mask.chunks_exact(4)) {
                        px[3] = if mpx[0] == 0 { 255 } else { 0 };
                    }
                }
                ReleaseDC(std::ptr::null_mut(), hdc);
                Some((w, h, bgra))
            })();
            if !ii.hbmColor.is_null() {
                DeleteObject(ii.hbmColor as _);
            }
            if !ii.hbmMask.is_null() {
                DeleteObject(ii.hbmMask as _);
            }
            DestroyIcon(hicon);
            res
        }
    }

    // Write BOTH `HTML Format` (CF_HTML) and `CF_UNICODETEXT` atomically so Excel pastes
    // formatted cells/borders and Word converts embedded MathML into native OMML equations!
    pub fn copy_html_and_text(html_fragment: &str, plain: &str, w: &Window) -> Result<()> {
        let cf_html_bytes = build_cf_html(html_fragment);
        let wide: Vec<u16> = plain.encode_utf16().chain(std::iter::once(0)).collect();
        let wide_bytes_len = wide.len() * 2;
        let _clip = Clip::acquire(w)?;
        unsafe {
            let cf_html = RegisterClipboardFormatW(windows_sys::core::w!("HTML Format"));
            ensure!(cf_html != 0, "无法注册 HTML 剪贴板格式");
            ensure!(EmptyClipboard() != 0, "无法清空剪贴板");

            // 1. CF_HTML (UTF-8 with NUL terminator)
            let h_html = GlobalAlloc(GMEM_MOVEABLE, cf_html_bytes.len() + 1);
            ensure!(!h_html.is_null(), "无法分配 HTML 剪贴板内存");
            let p_html = GlobalLock(h_html);
            if !p_html.is_null() {
                std::ptr::copy_nonoverlapping(cf_html_bytes.as_ptr(), p_html.cast(), cf_html_bytes.len());
                *(p_html as *mut u8).add(cf_html_bytes.len()) = 0;
                GlobalUnlock(h_html);
                if SetClipboardData(cf_html, h_html).is_null() {
                    windows_sys::Win32::Foundation::GlobalFree(h_html);
                    anyhow::bail!("写入 HTML 剪贴板失败");
                }
            } else {
                windows_sys::Win32::Foundation::GlobalFree(h_html);
                anyhow::bail!("锁定 HTML 剪贴板内存失败");
            }

            // 2. CF_UNICODETEXT (13)
            let h_txt = GlobalAlloc(GMEM_MOVEABLE, wide_bytes_len);
            if !h_txt.is_null() {
                let p_txt = GlobalLock(h_txt);
                if !p_txt.is_null() {
                    std::ptr::copy_nonoverlapping(wide.as_ptr() as *const u8, p_txt.cast(), wide_bytes_len);
                    GlobalUnlock(h_txt);
                    if SetClipboardData(13, h_txt).is_null() {
                        windows_sys::Win32::Foundation::GlobalFree(h_txt);
                    }
                } else {
                    windows_sys::Win32::Foundation::GlobalFree(h_txt);
                }
            }
        }
        Ok(())
    }

    // CF_HDROP stores a DROPFILES header followed by double-NUL terminated UTF-16 paths.
    pub fn copy_file(path:&Path,w:&Window)->Result<()>{
        ensure!(path.exists(),"文件已不存在");
        let mut data=vec![0u8;20];
        data[0]=20;data[16]=1;
        for word in path.as_os_str().encode_wide().chain([0,0]){data.extend(word.to_le_bytes());}
        let _clip=Clip::acquire(w)?;
        unsafe{
            let h=GlobalAlloc(GMEM_MOVEABLE,data.len());
            ensure!(!h.is_null(),"无法分配剪贴板内存");
            let p=GlobalLock(h);
            if !p.is_null(){
                std::ptr::copy_nonoverlapping(data.as_ptr(),p.cast(),data.len());GlobalUnlock(h);
                if EmptyClipboard()!=0&&!SetClipboardData(15,h).is_null(){return Ok(())}
            }
            windows_sys::Win32::Foundation::GlobalFree(h);
        }
        anyhow::bail!("复制文件失败")
    }
    pub fn paste(w:&Window)->Result<Option<Payload>>{
        let _clip=Clip::acquire(w)?;
        unsafe{
            let drop=GetClipboardData(15);
            if !drop.is_null(){
                let count=DragQueryFileW(drop,u32::MAX,std::ptr::null_mut(),0);
                let mut paths=vec![];
                for i in 0..count{
                    let n=DragQueryFileW(drop,i,std::ptr::null_mut(),0);
                    let mut name=vec![0u16;n as usize+1];
                    if DragQueryFileW(drop,i,name.as_mut_ptr(),n+1)>0{
                        paths.push(std::ffi::OsString::from_wide(&name[..n as usize]).to_string_lossy().to_string())
                    }
                }
                return Ok(Some(Payload::Files(paths)))
            }
            let png=RegisterClipboardFormatW(windows_sys::core::w!("PNG"));
            for format in [png,17,8]{
                if format==0||IsClipboardFormatAvailable(format)==0{continue}
                let h=GetClipboardData(format);if h.is_null(){continue}
                let len=GlobalSize(h);
                ensure!(len<=128*1024*1024,"剪贴板图片过大");
                let p=GlobalLock(h);
                if p.is_null(){continue}
                let bytes=std::slice::from_raw_parts(p as *const u8,len).to_vec();
                GlobalUnlock(h);
                if format==png && bytes.starts_with(b"\x89PNG"){return Ok(Some(Payload::Image(bytes,"png".into())))}
                if format!=png{return Ok(Some(Payload::Image(dib_to_png(&bytes)?,"png".into())))}
            }
        }
        Ok(None)
    }
}
pub enum Payload{Files(Vec<String>),Image(Vec<u8>,String)}

fn icon_cache_key(url_or_path: &str) -> String {
    let clean = crate::tools::clean_link_path(url_or_path);
    let trimmed = clean.trim();
    if trimmed.ends_with('/') || trimmed.ends_with('\\') {
        return "__dir__".into();
    }
    let p = Path::new(trimmed);
    if p.is_dir() {
        return "__dir__".into();
    }
    if let Some(ext) = p.extension().and_then(|e| e.to_str()) {
        let low = ext.to_ascii_lowercase();
        if !low.is_empty() && low.len() <= 12 && low.chars().all(|c| c.is_ascii_alphanumeric()) {
            return format!(".{low}");
        }
    }
    if !p.exists() && !trimmed.contains('.') {
        return "__dir__".into();
    }
    "__file__".into()
}

/// Cached native Windows system file-type icon as a GPUI `RenderImage` (for inline Markdown file links).
pub fn system_file_icon_render_image(url_or_path: &str) -> Option<std::sync::Arc<gpui::RenderImage>> {
    #[cfg(windows)]
    {
        use std::collections::HashMap;
        use std::sync::{Arc, Mutex, OnceLock};
        static CACHE: OnceLock<Mutex<HashMap<String, Option<Arc<gpui::RenderImage>>>>> =
            OnceLock::new();
        let key = icon_cache_key(url_or_path);
        let cache = CACHE.get_or_init(|| Mutex::new(HashMap::new()));
        if let Some(hit) = cache.lock().unwrap().get(&key) {
            return hit.clone();
        }
        let built = win::shell_icon_bgra(&key).and_then(|(w, h, bgra)| {
            let buf = image::RgbaImage::from_raw(w, h, bgra)?;
            let frame = image::Frame::new(buf);
            Some(Arc::new(gpui::RenderImage::new(vec![frame])))
        });
        cache.lock().unwrap().insert(key, built.clone());
        built
    }
    #[cfg(not(windows))]
    {
        let _ = url_or_path;
        None
    }
}

/// Cached native Windows system file-type icon written once to `cache_dir` as PNG (for `files::tile` chips).
pub fn system_file_icon_png(url_or_path: &str, cache_dir: &Path) -> Option<PathBuf> {
    #[cfg(windows)]
    {
        use std::collections::HashMap;
        use std::sync::{Mutex, OnceLock};
        static PNG_CACHE: OnceLock<Mutex<HashMap<String, Option<PathBuf>>>> = OnceLock::new();
        let key = icon_cache_key(url_or_path);
        let cache = PNG_CACHE.get_or_init(|| Mutex::new(HashMap::new()));
        if let Some(hit) = cache.lock().unwrap().get(&key) {
            return hit.clone();
        }
        let dest = cache_dir.join(format!("sys_{}.png", key.trim_start_matches('.')));
        if dest.is_file() {
            cache.lock().unwrap().insert(key, Some(dest.clone()));
            return Some(dest);
        }
        let _ = std::fs::create_dir_all(cache_dir);
        let built = win::shell_icon_bgra(&key).and_then(|(w, h, mut bgra)| {
            // Convert BGRA -> RGBA for standard PNG file output
            for px in bgra.chunks_exact_mut(4) {
                px.swap(0, 2);
            }
            let img = image::RgbaImage::from_raw(w, h, bgra)?;
            image::DynamicImage::ImageRgba8(img).save(&dest).ok()?;
            Some(dest)
        });
        cache.lock().unwrap().insert(key, built.clone());
        built
    }
    #[cfg(not(windows))]
    {
        let _ = (url_or_path, cache_dir);
        None
    }
}

/// Build standard Windows `CF_HTML` v0.9 payload with exact UTF-8 byte offsets.
pub fn build_cf_html(fragment: &str) -> Vec<u8> {
    let prefix = "<!DOCTYPE html>\r\n<html><head><meta charset=\"utf-8\"></head><body><!--StartFragment-->";
    let suffix = "<!--EndFragment--></body></html>";
    // Fixed-width 10-digit header offsets = 105 bytes total:
    // Version:0.9\r\n (13) + StartHTML:0000000000\r\n (22) + EndHTML:0000000000\r\n (20)
    // + StartFragment:0000000000\r\n (26) + EndFragment:0000000000\r\n (24) = 105
    let header_len = 105usize;
    let start_html = header_len;
    let start_frag = start_html + prefix.len();
    let end_frag = start_frag + fragment.len();
    let end_html = end_frag + suffix.len();
    let header = format!(
        "Version:0.9\r\nStartHTML:{start_html:010}\r\nEndHTML:{end_html:010}\r\nStartFragment:{start_frag:010}\r\nEndFragment:{end_frag:010}\r\n"
    );
    debug_assert_eq!(header.len(), header_len);
    let mut out = Vec::with_capacity(end_html);
    out.extend_from_slice(header.as_bytes());
    out.extend_from_slice(prefix.as_bytes());
    out.extend_from_slice(fragment.as_bytes());
    out.extend_from_slice(suffix.as_bytes());
    out
}

pub fn copy_html_and_text(html_fragment: &str, plain: &str, w: &Window, cx: &mut App) -> Result<()> {
    #[cfg(windows)]
    {
        let _ = cx;
        win::copy_html_and_text(html_fragment, plain, w)
    }
    #[cfg(not(windows))]
    {
        let _ = (html_fragment, w);
        cx.write_to_clipboard(ClipboardItem::new_string(plain.to_owned()));
        Ok(())
    }
}

pub fn copy_file(path:&Path,w:&Window,cx:&mut App)->Result<()>{
    #[cfg(windows)]{let _=cx;win::copy_file(path,w)}
    #[cfg(not(windows))]{let _=w;cx.write_to_clipboard(ClipboardItem::new_string(path.to_string_lossy().to_string()));Ok(())}
}
pub fn paste(w:&Window,cx:&App)->Result<Option<Payload>>{
    #[cfg(windows)]
    if let Some(p)=win::paste(w)?{return Ok(Some(p))}
    let Some(clip)=cx.read_from_clipboard()else{return Ok(None)};
    Ok(clip.entries().iter().find_map(|entry|match entry{
        ClipboardEntry::Image(im)=>Some(Payload::Image(im.bytes.clone(),im.format.mime_type().trim_start_matches("image/").into())),
        _=>None
    }))
}
#[cfg(any(windows,test))]
pub(crate) fn dib_to_png(data:&[u8])->Result<Vec<u8>>{
    ensure!(data.len()>=40,"剪贴板位图头不完整");
    let read_u32=|o:usize|u32::from_le_bytes(data[o..o+4].try_into().unwrap());
    let read_i32=|o:usize|i32::from_le_bytes(data[o..o+4].try_into().unwrap());
    let hdr_size=read_u32(0) as usize;
    let width_i=read_i32(4);
    let height_i=read_i32(8);
    let bpp=u16::from_le_bytes([data[14],data[15]]);
    let comp=read_u32(16);
    let used_colors=read_u32(32) as usize;
    ensure!(hdr_size>=40 && hdr_size<=data.len() && width_i>0 && height_i!=0,"无效的剪贴板位图头");
    let w=width_i as u32;
    let h=height_i.unsigned_abs();
    ensure!(w<=16384 && h<=16384,"剪贴板图片尺寸超出限制");
    let colors=if used_colors==0 && bpp<=8{1usize<<bpp}else{used_colors};
    let extra_masks=if hdr_size==40 && comp==3{12}else{0};
    let pixel_off=hdr_size.checked_add(extra_masks).and_then(|x|x.checked_add(colors.checked_mul(4)?)).context("无效的位图偏移")?;
    ensure!(pixel_off<data.len(),"无效的剪贴板位图数据");

    // Fast path: decode uncompressed 24/32-bit DIB/DIBV4/DIBV5 directly to RGBA -> PNG.
    // Handles BITMAPV5HEADER + BI_BITFIELDS + negative height (common in Windows screenshots/PixPin).
    if matches!(bpp,24|32) && matches!(comp,0|3){
        let stride=((w as usize * bpp as usize + 31)/32)*4;
        if let Some(need)=stride.checked_mul(h as usize) && pixel_off+need<=data.len(){
            let pixels=&data[pixel_off..pixel_off+need];
            let top_down=height_i<0;
            let mut rgba=vec![0u8;(w as usize)*(h as usize)*4];
            let mut any_nonzero_alpha=false;
            for y in 0..h as usize{
                let src_y=if top_down{y}else{h as usize-1-y};
                let row=&pixels[src_y*stride..src_y*stride+stride];
                for x in 0..w as usize{
                    let dst=(y*w as usize+x)*4;
                    if bpp==32{
                        let s=x*4;
                        let a=row[s+3];
                        if a!=0{any_nonzero_alpha=true}
                        rgba[dst]=row[s+2];
                        rgba[dst+1]=row[s+1];
                        rgba[dst+2]=row[s];
                        rgba[dst+3]=a;
                    }else{
                        let s=x*3;
                        rgba[dst]=row[s+2];
                        rgba[dst+1]=row[s+1];
                        rgba[dst+2]=row[s];
                        rgba[dst+3]=255;
                    }
                }
            }
            // Many Win32 screenshots leave the 4th byte of 32-bit RGBX as 0; treat all-zero alpha as opaque.
            if bpp==32 && !any_nonzero_alpha{
                for px in rgba.chunks_exact_mut(4){px[3]=255;}
            }
            let img=image::RgbaImage::from_raw(w,h,rgba).context("位图像素转换失败")?;
            let mut out=std::io::Cursor::new(Vec::new());
            image::DynamicImage::ImageRgba8(img).write_to(&mut out,image::ImageFormat::Png)?;
            return Ok(out.into_inner());
        }
    }
    // Fallback for indexed/16-bit/RLE BMP via image crate -> PNG
    let mut bmp=b"BM".to_vec();
    for n in [14+data.len(),0,14+pixel_off]{bmp.extend((n as u32).to_le_bytes());}
    bmp.extend(data);
    let dyn_img=image::load_from_memory_with_format(&bmp,image::ImageFormat::Bmp).context("无法解码剪贴板位图")?;
    let mut out=std::io::Cursor::new(Vec::new());
    dyn_img.write_to(&mut out,image::ImageFormat::Png)?;
    Ok(out.into_inner())
}
#[cfg(test)]
mod tests{
    use super::dib_to_png;
    #[test]
    fn dib_v5_top_down_and_24bit_convert_to_valid_png(){
        // 1. 2x2 32-bit top-down BITMAPV5HEADER (124 bytes) with zero alpha (typical Win32 screenshot)
        let mut v5=vec![0u8;124+2*2*4];
        v5[0..4].copy_from_slice(&124u32.to_le_bytes());
        v5[4..8].copy_from_slice(&2i32.to_le_bytes());
        v5[8..12].copy_from_slice(&(-2i32).to_le_bytes());
        v5[12..14].copy_from_slice(&1u16.to_le_bytes());
        v5[14..16].copy_from_slice(&32u16.to_le_bytes());
        v5[16..20].copy_from_slice(&3u32.to_le_bytes()); // BI_BITFIELDS
        v5[124..128].copy_from_slice(&[0x10,0x80,0x20,0x00]); // BGR0
        let png=dib_to_png(&v5).unwrap();
        assert!(png.starts_with(b"\x89PNG"));
        let decoded=image::load_from_memory(&png).unwrap().to_rgba8();
        assert_eq!(decoded.dimensions(),(2,2));
        assert_eq!(decoded.get_pixel(0,0).0,[0x20,0x80,0x10,255]);

        // 2. 2x1 24-bit bottom-up BITMAPINFOHEADER (40 bytes, 8-byte padded stride)
        let mut dib24=vec![0u8;40+8];
        dib24[0..4].copy_from_slice(&40u32.to_le_bytes());
        dib24[4..8].copy_from_slice(&2i32.to_le_bytes());
        dib24[8..12].copy_from_slice(&1i32.to_le_bytes());
        dib24[12..14].copy_from_slice(&1u16.to_le_bytes());
        dib24[14..16].copy_from_slice(&24u16.to_le_bytes());
        dib24[40..46].copy_from_slice(&[1,2,3,4,5,6]);
        let png2=dib_to_png(&dib24).unwrap();
        let dec2=image::load_from_memory(&png2).unwrap().to_rgba8();
        assert_eq!(dec2.dimensions(),(2,1));
        assert_eq!(dec2.get_pixel(0,0).0,[3,2,1,255]);
    }
}

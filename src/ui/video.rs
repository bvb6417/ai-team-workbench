//! Media Foundation playback on a child surface owned by the GPUI window.
use super::*;
use windows::{core::HSTRING,Win32::{Foundation::HWND,Media::MediaFoundation::*,System::Com::StructuredStorage::PROPVARIANT}};
use windows_sys::Win32::UI::WindowsAndMessaging as wm;
pub struct Player{
    surface:windows_sys::Win32::Foundation::HWND,
    inner:IMFPMediaPlayer,
    size:std::cell::Cell<(i32,i32,i32)>,
}
impl Player{
    pub fn new(path:&std::path::Path,w:&Window)->anyhow::Result<Self>{
        let owner=native::win::handle(w);
        anyhow::ensure!(!owner.is_null(),"无法获取视频窗口");
        unsafe{
            let surface=wm::CreateWindowExW(0,windows_sys::core::w!("STATIC"),std::ptr::null(),wm::WS_CHILD|wm::WS_VISIBLE|wm::WS_CLIPSIBLINGS,0,0,16,16,owner,std::ptr::null_mut(),std::ptr::null_mut(),std::ptr::null());
            anyhow::ensure!(!surface.is_null(),"视频画布创建失败");
            let mut player=None;
            let result=MFPCreateMediaPlayer(&HSTRING::from(path.as_os_str()),true,MFP_OPTION_NONE,None,Some(HWND(surface)),Some(&mut player));
            if let Some(inner)=player{
                Ok(Self{surface,inner,size:std::cell::Cell::new((0,0,0))})
            }else{
                wm::DestroyWindow(surface);result?;anyhow::bail!("未找到可用解码器")
            }
        }
    }
    pub fn layout(&self,w:&Window){
        let s=w.scale_factor();
        let v=w.viewport_size();
        let top=(56.*s).round() as i32;
        let width=(f32::from(v.width)*s).round()as i32;
        let height=(f32::from(v.height)*s).round()as i32-top;
        if self.size.replace((top,width,height))!=(top,width,height){
            unsafe {wm::SetWindowPos(self.surface,wm::HWND_TOP,0,top,width,height,wm::SWP_NOACTIVATE);
                let _=self.inner.UpdateVideo();}
        }
    }
    pub fn playing(&self)->bool{unsafe{self.inner.GetState().ok()==Some(MFP_MEDIAPLAYER_STATE_PLAYING)}}
    pub fn toggle(&self){unsafe{
        if self.playing(){let _=self.inner.Pause();}else{let _=self.inner.Play();}
    }}
    pub fn seek(&self,seconds:i64){unsafe{
        let guid=&MFP_POSITIONTYPE_100NS;
        if let (Ok(pos),Ok(end))=(self.inner.GetPosition(guid),self.inner.GetDuration(guid))
            && let (Ok(t),Ok(max))=(i64::try_from(&pos),i64::try_from(&end)){
            let p=PROPVARIANT::from((t+seconds*10_000_000).clamp(0,max.max(0)));
            let _=self.inner.SetPosition(guid,&p);
        }
    }}
}
impl Drop for Player{
    fn drop(&mut self){unsafe{let _=self.inner.Shutdown();wm::DestroyWindow(self.surface);}}
}

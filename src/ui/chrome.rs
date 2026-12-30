use super::*;
// Only the blank/title part is draggable. Buttons keep normal client hit testing.
pub fn drag(id:&'static str)->Stateful<Div>{
    h_flex().id(id).flex_1().min_w_0().h_full().window_control_area(WindowControlArea::Drag)
}
pub fn controls(max:bool)->Div{
    let mut bar=h_flex().h_full().flex_shrink_0().ml_2();
    if cfg!(windows){
        for (id,area,glyph) in [
            ("caption-min",WindowControlArea::Min,I::WindowMinimize),
            ("caption-max",WindowControlArea::Max,if max{I::WindowRestore}else{I::WindowMaximize}),
            ("caption-close",WindowControlArea::Close,I::WindowClose)]{
            bar=bar.child(h_flex().id(id).w(px(42.)).h_full().justify_center()
                .window_control_area(area).text_color(rgb(SOFT))
                .hover(move|d|if id=="caption-close"{d.bg(rgb(0xd92836)).text_color(rgb(WHITE))}else{d.bg(rgb(LINE)).text_color(rgb(INK))})
                .child(icon(glyph,14.)));
        }
    }bar
}

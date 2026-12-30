mod format;
mod inline;
mod node;
mod style;
mod text_view;
mod utils;

use gpui::App;
pub use style::*;
pub use text_view::*;

pub(crate) fn init(cx: &mut App) {
    text_view::init(cx);
}

// Local application hooks for GPUI Component 0.5.1.
#[derive(Clone)]
pub struct LocalLinkHandler(
    pub std::rc::Rc<
        dyn Fn(&str, gpui::MouseButton, gpui::Point<gpui::Pixels>, &mut gpui::Window, &mut gpui::App)
            -> bool,
    >,
);
impl gpui::Global for LocalLinkHandler {}

/// Right-click hook for TextView:
/// `(position, selected_text, selected_html, code_block, table_markdown, table_html_tsv, window, cx)`.
#[derive(Clone)]
pub struct LocalTextMenuHandler(
    pub std::rc::Rc<
        dyn Fn(
            gpui::Point<gpui::Pixels>,
            String,
            Option<String>,
            Option<String>,
            Option<String>,
            Option<(String, String)>,
            &mut gpui::Window,
            &mut App,
        ) -> bool,
    >,
);
impl gpui::Global for LocalTextMenuHandler {}

/// Rich copy hook for Ctrl+C inside TextView: `(plain_text, optional_html_fragment, window, cx)`.
#[derive(Clone)]
pub struct LocalCopyHandler(
    pub std::rc::Rc<dyn Fn(&str, Option<&str>, &mut gpui::Window, &mut App) -> bool>,
);
impl gpui::Global for LocalCopyHandler {}

/// Pure-Rust LaTeX -> Presentation MathML converter injected by host app for native Word paste.
#[derive(Clone)]
pub struct LocalMathMlConverter(pub std::rc::Rc<dyn Fn(&str, bool) -> String>);
impl gpui::Global for LocalMathMlConverter {}

/// Native OS Shell file-type icon provider injected by host app for inline Markdown file links.
#[derive(Clone)]
pub struct LocalFileIconProvider(
    pub std::rc::Rc<dyn Fn(&str) -> Option<std::sync::Arc<gpui::RenderImage>>>,
);
impl gpui::Global for LocalFileIconProvider {}

/// Downscaled thumbnail resolver for inline Markdown `![](local_path)` images so raw 4K photos
/// are never decoded directly into GPU texture RAM.
#[derive(Clone)]
pub struct LocalThumbResolver(pub std::rc::Rc<dyn Fn(&str) -> Option<std::path::PathBuf>>);
impl gpui::Global for LocalThumbResolver {}

/// A glyph belongs to the range iff its midpoint follows exactly one endpoint
/// in reading order. Works in both directions, including adjacent wrapped rows.
pub fn selected_glyph(pos:gpui::Point<gpui::Pixels>,width:gpui::Pixels,
    a:gpui::Point<gpui::Pixels>,b:gpui::Point<gpui::Pixels>,height:gpui::Pixels)->bool{
    let after=|cursor:gpui::Point<gpui::Pixels>|{
        pos.y>cursor.y || (pos.y+height>cursor.y && pos.x+width*0.5>=cursor.x)
    };
    after(a)!=after(b)
}

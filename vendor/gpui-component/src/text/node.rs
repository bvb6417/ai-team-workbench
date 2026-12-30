use std::{
    collections::HashMap,
    ops::Range,
    sync::{Arc, Mutex},
};

use gpui::{
    AnyElement, App, BorderStyle, Bounds, DefiniteLength, Div, Edges, Element, ElementId,
    FontStyle, FontWeight, GlobalElementId, Half, HighlightStyle, InspectorElementId,
    InteractiveElement as _, IntoElement, LayoutId, ListState, ObjectFit, ParentElement, Pixels,
    SharedString, SharedUri, StatefulInteractiveElement, Styled, StyledImage as _, Window, div,
    img, prelude::FluentBuilder as _, px, quad, relative, rems,
};
use markdown::mdast;
use ropey::Rope;

use crate::{
    ActiveTheme as _, Icon, IconName, StyledExt, h_flex,
    highlighter::{HighlightTheme, SyntaxHighlighter},
    text::{
        CodeBlockActionsFn,
        inline::{Inline, InlineState},
    },
    tooltip::Tooltip,
    v_flex,
};

use super::{TextViewStyle, utils::list_item_prefix};

#[allow(unused)]
#[derive(Debug, Default, Clone, PartialEq)]
pub struct LinkMark {
    pub url: SharedString,
    /// Optional identifier for footnotes.
    pub identifier: Option<SharedString>,
    pub title: Option<SharedString>,
}

#[derive(Debug, Default, Clone, PartialEq)]
pub struct TextMark {
    pub bold: bool,
    pub italic: bool,
    pub strikethrough: bool,
    pub code: bool,
    pub link: Option<LinkMark>,
}

impl TextMark {
    pub fn bold(mut self) -> Self {
        self.bold = true;
        self
    }

    pub fn italic(mut self) -> Self {
        self.italic = true;
        self
    }

    pub fn strikethrough(mut self) -> Self {
        self.strikethrough = true;
        self
    }

    pub fn code(mut self) -> Self {
        self.code = true;
        self
    }

    pub fn link(mut self, link: impl Into<LinkMark>) -> Self {
        self.link = Some(link.into());
        self
    }
}

#[derive(Debug, Default, Copy, Clone, PartialEq)]
pub struct Span {
    pub start: usize,
    pub end: usize,
}

impl From<Span> for ElementId {
    fn from(value: Span) -> Self {
        ElementId::Name(format!("md-{}:{}", value.start, value.end).into())
    }
}

#[allow(unused)]
#[derive(Debug, Default, Clone)]
pub struct ImageNode {
    pub url: SharedUri,
    pub link: Option<LinkMark>,
    pub title: Option<SharedString>,
    pub alt: Option<SharedString>,
    pub width: Option<DefiniteLength>,
    pub height: Option<DefiniteLength>,
}

impl ImageNode {
    pub fn title(&self) -> String {
        self.title
            .clone()
            .unwrap_or_else(|| self.alt.clone().unwrap_or_default())
            .to_string()
    }
}

impl PartialEq for ImageNode {
    fn eq(&self, other: &Self) -> bool {
        self.url == other.url
            && self.link == other.link
            && self.title == other.title
            && self.alt == other.alt
            && self.width == other.width
            && self.height == other.height
    }
}

#[derive(Default, Clone, Debug)]
pub(crate) struct InlineNode {
    /// The text content.
    pub(crate) text: SharedString,
    pub(crate) image: Option<ImageNode>,
    /// The text styles, each tuple contains the range of the text and the style.
    pub(crate) marks: Vec<(Range<usize>, TextMark)>,

    state: Arc<Mutex<InlineState>>,
}

impl PartialEq for InlineNode {
    fn eq(&self, other: &Self) -> bool {
        self.text == other.text && self.image == other.image && self.marks == other.marks
    }
}

impl InlineNode {
    pub(crate) fn new(text: impl Into<SharedString>) -> Self {
        Self {
            text: text.into(),
            image: None,
            marks: vec![],
            state: Arc::new(Mutex::new(InlineState::default())),
        }
    }

    pub(crate) fn image(image: ImageNode) -> Self {
        let mut this = Self::new("");
        this.image = Some(image);
        this
    }

    pub(crate) fn marks(mut self, marks: Vec<(Range<usize>, TextMark)>) -> Self {
        self.marks = marks;
        self
    }
}

/// The paragraph element, contains multiple text nodes.
///
/// Unlike other Element, this is cloneable, because it is used in the Node AST.
/// We are keep the selection state inside this AST Nodes.
#[derive(Debug, Clone, Default)]
pub(crate) struct Paragraph {
    pub(super) span: Option<Span>,
    pub(super) children: Vec<InlineNode>,
    /// The link references in this paragraph, used for reference links.
    ///
    /// The key is the identifier, the value is the url.
    pub(super) link_refs: HashMap<SharedString, SharedString>,

    pub(crate) state: Arc<Mutex<InlineState>>,
}

impl PartialEq for Paragraph {
    fn eq(&self, other: &Self) -> bool {
        self.span == other.span
            && self.children == other.children
            && self.link_refs == other.link_refs
    }
}

fn hex_decode(hex: &str) -> Option<String> {
    let bytes = hex.as_bytes();
    if bytes.len() % 2 != 0 {
        return None;
    }
    let mut out = Vec::with_capacity(bytes.len() / 2);
    for chunk in bytes.chunks_exact(2) {
        let hi = (chunk[0] as char).to_digit(16)?;
        let lo = (chunk[1] as char).to_digit(16)?;
        out.push(((hi << 4) | lo) as u8);
    }
    String::from_utf8(out).ok()
}

fn html_escape(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    for c in s.chars() {
        match c {
            '&' => out.push_str("&amp;"),
            '<' => out.push_str("&lt;"),
            '>' => out.push_str("&gt;"),
            '"' => out.push_str("&quot;"),
            _ => out.push(c),
        }
    }
    out
}

fn parse_math_image_meta(image: &ImageNode) -> Option<(bool, String, f32, f32)> {
    let alt = image.alt.as_deref()?;
    let (display, hex) = if let Some(h) = alt.strip_prefix("ai-math-display:") {
        (true, h)
    } else if let Some(h) = alt.strip_prefix("ai-math-inline-img:") {
        (false, h)
    } else {
        return None;
    };
    let latex = hex_decode(hex)?;
    let mut w = 80.0f32;
    let mut h = 24.0f32;
    if let Some(title) = image.title.as_deref() {
        for part in title.split(',') {
            if let Some(v) = part.trim().strip_prefix("w=")
                && let Ok(n) = v.parse::<f32>()
            {
                w = n;
            } else if let Some(v) = part.trim().strip_prefix("h=")
                && let Ok(n) = v.parse::<f32>()
            {
                h = n;
            }
        }
    }
    Some((display, latex, w, h))
}

fn uri_to_local_path(uri: &str) -> std::path::PathBuf {
    let mut s = uri.trim().to_owned();
    if let Some(rest) = s.strip_prefix("file:///") {
        s = rest.to_owned();
    } else if let Some(rest) = s.strip_prefix("file://") {
        s = rest.to_owned();
    }
    s = s.replace("%20", " ");
    if cfg!(windows) {
        s = s.replace('/', "\\");
    }
    std::path::PathBuf::from(s)
}

fn local_file_icon(url: &str) -> &'static str {
    let lower = url.to_ascii_lowercase();
    let clean = lower
        .split('#')
        .next()
        .unwrap_or(&lower)
        .split('?')
        .next()
        .unwrap_or(&lower)
        .trim_end_matches('/');
    if lower.ends_with('/') || lower.ends_with('\\') {
        return "📁 ";
    }
    let last = clean.rsplit(['/', '\\']).next().unwrap_or(clean);
    let Some((_, ext)) = last.rsplit_once('.') else {
        return "📁 ";
    };
    match ext {
        "png" | "jpg" | "jpeg" | "webp" | "gif" | "bmp" | "svg" => "🖼 ",
        "mp4" | "webm" | "mov" | "mkv" | "avi" | "m4v" => "🎬 ",
        "xlsx" | "xls" | "csv" | "json" | "yaml" | "yml" | "toml" => "📊 ",
        "md" | "markdown" | "txt" | "doc" | "docx" | "pdf" => "📝 ",
        "zip" | "7z" | "rar" | "tar" | "gz" | "exe" | "apk" => "📦 ",
        _ => "📄 ",
    }
}

struct SelectableFormula {
    id: ElementId,
    state: Arc<Mutex<InlineState>>,
    inner: AnyElement,
}

impl IntoElement for SelectableFormula {
    type Element = Self;
    fn into_element(self) -> Self::Element {
        self
    }
}

impl Element for SelectableFormula {
    type RequestLayoutState = ();
    type PrepaintState = ();

    fn id(&self) -> Option<ElementId> {
        Some(self.id.clone())
    }

    fn source_location(&self) -> Option<&'static std::panic::Location<'static>> {
        None
    }

    fn request_layout(
        &mut self,
        _: Option<&GlobalElementId>,
        _: Option<&InspectorElementId>,
        window: &mut Window,
        cx: &mut App,
    ) -> (LayoutId, Self::RequestLayoutState) {
        (self.inner.request_layout(window, cx), ())
    }

    fn prepaint(
        &mut self,
        _: Option<&GlobalElementId>,
        _: Option<&InspectorElementId>,
        _: Bounds<Pixels>,
        _: &mut Self::RequestLayoutState,
        window: &mut Window,
        cx: &mut App,
    ) -> Self::PrepaintState {
        self.inner.prepaint(window, cx);
    }

    fn paint(
        &mut self,
        _: Option<&GlobalElementId>,
        _: Option<&InspectorElementId>,
        bounds: Bounds<Pixels>,
        _: &mut Self::RequestLayoutState,
        _: &mut Self::PrepaintState,
        window: &mut Window,
        cx: &mut App,
    ) {
        self.inner.paint(window, cx);
        let selected = crate::global_state::GlobalState::global(cx)
            .text_view_state()
            .and_then(|tv| {
                let s = tv.read(cx);
                if !s.has_selection() {
                    return None;
                }
                s.selection_ends()
            })
            .is_some_and(|(a, b)| {
                let (top_p, bot_p) = if a.y < b.y || (a.y == b.y && a.x <= b.x) {
                    (a, b)
                } else {
                    (b, a)
                };
                let v_overlap = bot_p.y >= bounds.top() && top_p.y <= bounds.bottom();
                if !v_overlap {
                    return false;
                }
                // Full vertical crossing or horizontal overlap on the formula's own band
                if top_p.y < bounds.top() && bot_p.y > bounds.bottom() {
                    return true;
                }
                let h_hit = super::selected_glyph(
                    bounds.origin,
                    bounds.size.width,
                    a,
                    b,
                    bounds.size.height,
                );
                let single_band_hit = top_p.y >= bounds.top()
                    && bot_p.y <= bounds.bottom()
                    && bot_p.x >= bounds.left()
                    && top_p.x <= bounds.right();
                h_hit || single_band_hit
            });

        self.state.lock().unwrap().image_selected = selected;
        if selected {
            window.paint_quad(quad(
                bounds,
                px(4.),
                cx.theme().selection,
                Edges::default(),
                gpui::transparent_black(),
                BorderStyle::default(),
            ));
        }
    }
}

impl Paragraph {
    pub(crate) fn new(text: String) -> Self {
        Self {
            span: None,
            children: vec![InlineNode::new(&text)],
            link_refs: HashMap::new(),
            state: Arc::new(Mutex::new(InlineState::default())),
        }
    }

    fn extract_inline_slice(
        state: &InlineState,
        math_to_ml: &dyn Fn(&str, bool) -> String,
    ) -> (String, String, bool) {
        let Some(selection) = &state.selection else {
            return (String::new(), String::new(), false);
        };
        let s = selection.start.min(state.text.len());
        let e = selection.end.min(state.text.len());
        if s >= e {
            return (String::new(), String::new(), false);
        }
        let all = state.text.as_ref();
        if state.inline_maths.is_empty() {
            let seg = all[s..e].replace(['\u{2002}', '\u{2006}'], "");
            return (seg.clone(), html_escape(&seg), false);
        }
        let mut plain = String::new();
        let mut html = String::new();
        let mut has_math = false;
        let mut pos = s;
        for (mr, latex) in &state.inline_maths {
            if mr.end <= s || mr.start >= e {
                continue;
            }
            if mr.start > pos {
                let before = all[pos..mr.start.min(e)].replace(['\u{2002}', '\u{2006}'], "");
                plain.push_str(&before);
                html.push_str(&html_escape(&before));
            }
            has_math = true;
            plain.push('$');
            plain.push_str(latex);
            plain.push('$');
            html.push_str(&math_to_ml(latex, false));
            pos = mr.end.min(e);
        }
        if pos < e {
            let tail = all[pos..e].replace(['\u{2002}', '\u{2006}'], "");
            plain.push_str(&tail);
            html.push_str(&html_escape(&tail));
        }
        (plain, html, has_math)
    }

    #[allow(dead_code)]
    pub(super) fn selected_text(&self) -> String {
        let (plain, _, _) = self.selected_rich(&|s, _| html_escape(s));
        plain
    }

    pub(super) fn selected_rich(
        &self,
        math_to_ml: &dyn Fn(&str, bool) -> String,
    ) -> (String, String, bool) {
        let mut plain = String::new();
        let mut html = String::new();
        let mut has_rich = false;

        for c in self.children.iter() {
            let state = c.state.lock().unwrap();
            let (p, h, m) = Self::extract_inline_slice(&state, math_to_ml);
            if !p.is_empty() {
                plain.push_str(&p);
                html.push_str(&h);
                has_rich |= m;
            }
            if state.image_selected
                && let Some(ref image) = c.image
                && let Some((is_disp, latex, _, _)) = parse_math_image_meta(image)
            {
                has_rich = true;
                if is_disp {
                    if !plain.is_empty() && !plain.ends_with('\n') {
                        plain.push('\n');
                    }
                    plain.push_str("$$");
                    plain.push_str(&latex);
                    plain.push_str("$$\n");
                } else {
                    plain.push('$');
                    plain.push_str(&latex);
                    plain.push('$');
                }
                html.push_str(&math_to_ml(&latex, is_disp));
            }
        }

        let state = self.state.lock().unwrap();
        let (p, h, m) = Self::extract_inline_slice(&state, math_to_ml);
        if !p.is_empty() {
            plain.push_str(&p);
            html.push_str(&h);
            has_rich |= m;
        }

        (plain, html, has_rich)
    }

    fn full_plain_and_html(&self, math_to_ml: &dyn Fn(&str, bool) -> String) -> (String, String) {
        let mut plain = String::new();
        let mut html = String::new();
        for c in &self.children {
            if let Some(ref image) = c.image
                && let Some((is_disp, latex, _, _)) = parse_math_image_meta(image)
            {
                plain.push_str(&latex);
                html.push_str(&math_to_ml(&latex, is_disp));
                continue;
            }
            let txt = c.text.as_ref();
            let mut handled_math = false;
            for (_, mark) in &c.marks {
                if let Some(ref lm) = mark.link
                    && let Some(hex) = lm.url.strip_prefix("ai-math-inline:")
                    && let Some(latex) = hex_decode(hex)
                {
                    plain.push_str(txt);
                    html.push_str(&math_to_ml(&latex, false));
                    handled_math = true;
                    break;
                }
            }
            if !handled_math {
                plain.push_str(txt);
                let mut h = html_escape(txt);
                let is_bold = c.marks.iter().any(|(_, m)| m.bold);
                let is_italic = c.marks.iter().any(|(_, m)| m.italic);
                let is_code = c.marks.iter().any(|(_, m)| m.code);
                if is_code {
                    h = format!("<code>{h}</code>");
                }
                if is_italic {
                    h = format!("<i>{h}</i>");
                }
                if is_bold {
                    h = format!("<b>{h}</b>");
                }
                html.push_str(&h);
            }
        }
        (plain, html)
    }
}

#[derive(Debug, Clone, Default, PartialEq)]
pub(crate) struct Table {
    pub children: Vec<TableRow>,
    pub column_aligns: Vec<ColumnumnAlign>,
}

impl Table {
    pub(crate) fn column_align(&self, index: usize) -> ColumnumnAlign {
        self.column_aligns.get(index).copied().unwrap_or_default()
    }
}

#[derive(Debug, Default, Copy, Clone, PartialEq)]
pub(crate) enum ColumnumnAlign {
    #[default]
    Left,
    Center,
    Right,
}

impl From<mdast::AlignKind> for ColumnumnAlign {
    fn from(value: mdast::AlignKind) -> Self {
        match value {
            mdast::AlignKind::None => ColumnumnAlign::Left,
            mdast::AlignKind::Left => ColumnumnAlign::Left,
            mdast::AlignKind::Center => ColumnumnAlign::Center,
            mdast::AlignKind::Right => ColumnumnAlign::Right,
        }
    }
}

#[derive(Debug, Clone, Default, PartialEq)]
pub(crate) struct TableRow {
    pub children: Vec<TableCell>,
}

#[derive(Debug, Clone, Default, PartialEq)]
pub(crate) struct TableCell {
    pub children: Paragraph,
    pub width: Option<DefiniteLength>,
}

impl Paragraph {
    pub(crate) fn take(&mut self) -> Paragraph {
        std::mem::replace(
            self,
            Paragraph {
                span: None,
                children: vec![],
                link_refs: Default::default(),
                state: Arc::new(Mutex::new(InlineState::default())),
            },
        )
    }

    pub(crate) fn is_image(&self) -> bool {
        false
    }

    pub(crate) fn set_span(&mut self, span: Span) {
        self.span = Some(span);
    }

    pub(crate) fn push_str(&mut self, text: &str) {
        self.children.push(
            InlineNode::new(text.to_string()).marks(vec![(0..text.len(), TextMark::default())]),
        );
    }

    pub(crate) fn push(&mut self, text: InlineNode) {
        self.children.push(text);
    }

    pub(crate) fn push_image(&mut self, image: ImageNode) {
        self.children.push(InlineNode::image(image));
    }

    pub(crate) fn is_empty(&self) -> bool {
        self.children.is_empty()
            || self
                .children
                .iter()
                .all(|node| node.text.is_empty() && node.image.is_none())
    }

    /// Return visual display width of children text (CJK = 2, ASCII = 1).
    pub(crate) fn text_len(&self) -> usize {
        self.children
            .iter()
            .map(|node| {
                node.text
                    .chars()
                    .map(|c| if c.is_ascii() { 1 } else { 2 })
                    .sum::<usize>()
            })
            .sum::<usize>()
    }

    pub(crate) fn merge(&mut self, other: Self) {
        self.children.extend(other.children);
    }
}

#[derive(Debug, Clone)]
pub struct CodeBlock {
    lang: Option<SharedString>,
    styles: Vec<(Range<usize>, HighlightStyle)>,
    state: Arc<Mutex<InlineState>>,
}

impl PartialEq for CodeBlock {
    fn eq(&self, other: &Self) -> bool {
        self.lang == other.lang && self.styles == other.styles
    }
}

impl CodeBlock {
    /// Get the language of the code block.
    pub fn lang(&self) -> Option<SharedString> {
        self.lang.clone()
    }

    /// Get the code content of the code block.
    pub fn code(&self) -> SharedString {
        self.state.lock().unwrap().text.clone()
    }

    pub(crate) fn new(
        code: SharedString,
        lang: Option<SharedString>,
        _: &TextViewStyle,
        highlight_theme: &HighlightTheme,
    ) -> Self {
        let mut styles = vec![];
        if let Some(lang) = &lang {
            let mut highlighter = SyntaxHighlighter::new(&lang);
            highlighter.update(None, &Rope::from_str(code.as_str()));
            styles = highlighter.styles(&(0..code.len()), highlight_theme);
        };

        let state = Arc::new(Mutex::new(InlineState::default()));
        state.lock().unwrap().set_text(code);

        Self {
            lang,
            styles,
            state,
        }
    }

    #[allow(dead_code)]
    pub(super) fn selected_text(&self) -> String {
        let mut text = String::new();
        let state = self.state.lock().unwrap();
        if let Some(selection) = &state.selection {
            let part_text = state.text.clone();
            text.push_str(&part_text[selection.start..selection.end]);
        }
        text
    }

    fn render(
        &self,
        options: &NodeRenderOptions,
        node_cx: &NodeContext,
        window: &mut Window,
        cx: &mut App,
    ) -> AnyElement {
        let style = &node_cx.style;
        let lang_lbl = self
            .lang
            .as_ref()
            .filter(|s| !s.trim().is_empty())
            .cloned()
            .unwrap_or_else(|| SharedString::from("code"));
        let code_for_copy = self.code().to_string();
        let code_for_menu = code_for_copy.clone();
        let tv_state = crate::global_state::GlobalState::global(cx)
            .text_view_state()
            .cloned();

        div()
            .w_full()
            .min_w_0()
            .when(!options.is_last, |this| this.pb(style.paragraph_gap))
            .child(
                v_flex()
                    .id("codeblock")
                    .w_full()
                    .min_w_0()
                    .rounded(px(8.))
                    .border_1()
                    .border_color(gpui::rgb(0xdce5e8))
                    .bg(gpui::rgb(0xf6f9fa))
                    .overflow_hidden()
                    .on_mouse_down(gpui::MouseButton::Right, move |ev, window, cx| {
                        let (sel, sel_html) = tv_state
                            .as_ref()
                            .and_then(|s| s.read(cx).selection_rich(cx))
                            .unwrap_or((String::new(), None));
                        if let Some(handler) = cx.try_global::<super::LocalTextMenuHandler>().cloned()
                            && (handler.0)(
                                ev.position,
                                sel.trim().to_owned(),
                                sel_html,
                                Some(code_for_menu.clone()),
                                None,
                                None,
                                window,
                                cx,
                            )
                        {
                            cx.stop_propagation();
                        }
                    })
                    .child(
                        h_flex()
                            .w_full()
                            .justify_between()
                            .px_3()
                            .py(px(5.))
                            .bg(gpui::rgb(0xeaf1f3))
                            .border_b_1()
                            .border_color(gpui::rgb(0xdce5e8))
                            .child(
                                div()
                                    .text_size(px(11.))
                                    .font_weight(FontWeight::MEDIUM)
                                    .text_color(gpui::rgb(0x4b5d69))
                                    .child(lang_lbl),
                            )
                            .child(
                                h_flex()
                                    .gap_1()
                                    .child(
                                        h_flex()
                                            .id("copy-code-btn")
                                            .cursor_pointer()
                                            .gap_1()
                                            .px_2()
                                            .py(px(2.))
                                            .rounded(px(5.))
                                            .text_size(px(11.))
                                            .text_color(gpui::rgb(0x008667))
                                            .hover(|d| d.bg(gpui::rgb(0xdcf0e8)))
                                            .child(Icon::new(IconName::Copy).size(px(12.)))
                                            .child("复制代码")
                                            .on_mouse_down(gpui::MouseButton::Left, |_, _, cx| cx.stop_propagation())
                                            .on_click(move |_, _, cx| {
                                                cx.write_to_clipboard(gpui::ClipboardItem::new_string(
                                                    code_for_copy.clone(),
                                                ));
                                                cx.stop_propagation();
                                            }),
                                    )
                                    .when_some(node_cx.code_block_actions.clone(), |this, actions| {
                                        this.child(actions(&self, window, cx))
                                    }),
                            ),
                    )
                    .child(
                        div()
                            .w_full()
                            .min_w_0()
                            .p_3()
                            .font_family(cx.theme().mono_font_family.clone())
                            .text_size(cx.theme().mono_font_size)
                            .refine_style(&style.code_block)
                            .child(Inline::new(
                                "code",
                                self.state.clone(),
                                vec![],
                                self.styles.clone(),
                                vec![],
                            )),
                    ),
            )
            .into_any_element()
    }
}

/// A context for rendering nodes, contains link references.
#[derive(Default, Clone)]
pub(crate) struct NodeContext {
    pub(crate) link_refs: HashMap<SharedString, LinkMark>,
    pub(crate) style: TextViewStyle,
    pub(crate) code_block_actions: Option<Arc<CodeBlockActionsFn>>,
}

impl NodeContext {
    pub(super) fn add_ref(&mut self, identifier: SharedString, link: LinkMark) {
        self.link_refs.insert(identifier, link);
    }
}

impl PartialEq for NodeContext {
    fn eq(&self, other: &Self) -> bool {
        self.link_refs == other.link_refs && self.style == other.style
        // Note: code_block_buttons is intentionally not compared (closures can't be compared)
    }
}

/// The AST Node of the rich text.
#[derive(Debug, Clone, PartialEq)]
pub(crate) enum Node {
    Root {
        children: Vec<Node>,
    },
    Paragraph(Paragraph),
    Heading {
        level: u8,
        children: Paragraph,
    },
    Blockquote {
        children: Vec<Node>,
    },
    List {
        /// Only contains ListItem, others will be ignored
        children: Vec<Node>,
        ordered: bool,
    },
    ListItem {
        children: Vec<Node>,
        spread: bool,
        /// Whether the list item is checked, if None, it's not a checkbox
        checked: Option<bool>,
    },
    CodeBlock(CodeBlock),
    Table(Table),
    Break {
        html: bool,
    },
    Divider,
    /// Use for to_markdown get raw definition
    Definition {
        identifier: SharedString,
        url: SharedString,
        title: Option<SharedString>,
    },
    Unknown,
}

impl Node {
    pub(super) fn is_list_item(&self) -> bool {
        matches!(self, Self::ListItem { .. })
    }

    pub(super) fn is_break(&self) -> bool {
        matches!(self, Self::Break { .. })
    }

    /// Combine all children, omitting the empt parent nodes.
    pub(super) fn compact(self) -> Node {
        match self {
            Self::Root { mut children } if children.len() == 1 => children.remove(0).compact(),
            _ => self,
        }
    }

    #[allow(dead_code)]
    pub(super) fn selected_text(&self) -> String {
        self.selected_rich(&|s, _| html_escape(s)).0
    }

    pub(super) fn table_to_html_and_tsv(
        &self,
        math_to_ml: &dyn Fn(&str, bool) -> String,
    ) -> Option<(String, String)> {
        let Node::Table(table) = self else {
            return None;
        };
        let mut html = String::from(
            "<table style=\"border-collapse:collapse;font-family:'Microsoft YaHei UI',Calibri,sans-serif;font-size:10.5pt;\">",
        );
        let mut tsv_rows = Vec::with_capacity(table.children.len());
        for (rix, row) in table.children.iter().enumerate() {
            let is_hdr = rix == 0;
            let mut row_cells = Vec::with_capacity(row.children.len());
            html.push_str("<tr>");
            for (cix, cell) in row.children.iter().enumerate() {
                let (p, h) = cell.children.full_plain_and_html(math_to_ml);
                row_cells.push(p.replace('\t', " ").replace(['\r', '\n'], " ").trim().to_owned());
                let align = match table.column_align(cix) {
                    ColumnumnAlign::Center => "center",
                    ColumnumnAlign::Right => "right",
                    ColumnumnAlign::Left => "left",
                };
                if is_hdr {
                    html.push_str(&format!(
                        "<th style=\"background:#E6F3EF;color:#144B40;font-weight:bold;border:1px solid #C6D4D8;padding:4px 8px;text-align:{align};\">{h}</th>"
                    ));
                } else {
                    let bg = if rix % 2 == 0 { "background:#F7FBFA;" } else { "" };
                    html.push_str(&format!(
                        "<td style=\"{bg}border:1px solid #D8E2E6;padding:4px 8px;text-align:{align};\">{h}</td>"
                    ));
                }
            }
            html.push_str("</tr>");
            tsv_rows.push(row_cells.join("\t"));
        }
        html.push_str("</table>");
        Some((html, tsv_rows.join("\r\n")))
    }

    /// Return `(plain_text, Some(html_fragment))` when selection includes tables or math formulas;
    /// otherwise `(plain_text, None)`. Tables use `\t` cell separators in plain text for Excel.
    pub(super) fn selected_rich(
        &self,
        math_to_ml: &dyn Fn(&str, bool) -> String,
    ) -> (String, Option<String>) {
        let mut plain = String::new();
        let mut html = String::new();
        let mut has_rich = false;

        match self {
            Node::Root { children } => {
                for c in children.iter() {
                    let (p, h_opt) = c.selected_rich(math_to_ml);
                    if !p.is_empty() {
                        plain.push_str(&p);
                        if let Some(h) = h_opt {
                            has_rich = true;
                            html.push_str(&h);
                        } else {
                            html.push_str("<p>");
                            html.push_str(&html_escape(p.trim_end_matches('\n')).replace('\n', "<br/>"));
                            html.push_str("</p>");
                        }
                    }
                }
            }
            Node::Paragraph(paragraph) => {
                let (p, h, rich) = paragraph.selected_rich(math_to_ml);
                if !p.is_empty() {
                    plain.push_str(&p);
                    plain.push('\n');
                    if rich {
                        has_rich = true;
                        html.push_str("<p>");
                        html.push_str(&h);
                        html.push_str("</p>");
                    }
                }
            }
            Node::Heading { level, children } => {
                let (p, h, rich) = children.selected_rich(math_to_ml);
                if !p.is_empty() {
                    plain.push_str(&p);
                    plain.push('\n');
                    if rich {
                        has_rich = true;
                        html.push_str(&format!("<h{level}>{h}</h{level}>"));
                    }
                }
            }
            Node::List { children, .. } => {
                let mut inner_html = String::new();
                for c in children.iter() {
                    let (p, h_opt) = c.selected_rich(math_to_ml);
                    if !p.is_empty() {
                        plain.push_str(&p);
                        if let Some(h) = h_opt {
                            has_rich = true;
                            inner_html.push_str(&format!("<li>{h}</li>"));
                        } else {
                            inner_html.push_str(&format!(
                                "<li>{}</li>",
                                html_escape(p.trim_end_matches('\n'))
                            ));
                        }
                    }
                }
                if has_rich {
                    html.push_str(&format!("<ul>{inner_html}</ul>"));
                }
            }
            Node::ListItem { children, .. } => {
                for c in children.iter() {
                    let (p, h_opt) = c.selected_rich(math_to_ml);
                    if !p.is_empty() {
                        plain.push_str(&p);
                        if let Some(h) = h_opt {
                            has_rich = true;
                            html.push_str(&h);
                        } else {
                            html.push_str(&html_escape(p.trim_end_matches('\n')));
                        }
                    }
                }
            }
            Node::Blockquote { children } => {
                for c in children.iter() {
                    let (p, h_opt) = c.selected_rich(math_to_ml);
                    if !p.is_empty() {
                        plain.push_str(&p);
                        if let Some(h) = h_opt {
                            has_rich = true;
                            html.push_str(&format!("<blockquote>{h}</blockquote>"));
                        } else {
                            html.push_str(&format!(
                                "<blockquote>{}</blockquote>",
                                html_escape(p.trim_end_matches('\n'))
                            ));
                        }
                    }
                }
            }
            Node::Table(table) => {
                let mut tbl_html = String::from(
                    "<table style=\"border-collapse:collapse;font-family:'Microsoft YaHei UI',Calibri,sans-serif;font-size:10.5pt;\">",
                );
                let mut row_count = 0usize;
                for (rix, row) in table.children.iter().enumerate() {
                    let mut row_plain = Vec::new();
                    let mut row_html = String::new();
                    let mut any_in_row = false;
                    for (cix, cell) in row.children.iter().enumerate() {
                        let (cp, ch, _) = cell.children.selected_rich(math_to_ml);
                        if !cp.is_empty() {
                            any_in_row = true;
                        }
                        row_plain.push(cp.replace('\t', " ").replace(['\r', '\n'], " "));
                        let align = match table.column_align(cix) {
                            ColumnumnAlign::Center => "center",
                            ColumnumnAlign::Right => "right",
                            ColumnumnAlign::Left => "left",
                        };
                        if rix == 0 {
                            row_html.push_str(&format!(
                                "<th style=\"background:#E6F3EF;color:#144B40;font-weight:bold;border:1px solid #C6D4D8;padding:4px 8px;text-align:{align};\">{ch}</th>"
                            ));
                        } else {
                            row_html.push_str(&format!(
                                "<td style=\"border:1px solid #D8E2E6;padding:4px 8px;text-align:{align};\">{ch}</td>"
                            ));
                        }
                    }
                    if any_in_row {
                        row_count += 1;
                        // Trim trailing empty cells only if just a single cell was selected
                        let non_empty: Vec<&String> =
                            row_plain.iter().filter(|s| !s.is_empty()).collect();
                        if non_empty.len() == 1 && row_count == 1 && table.children.len() > 1 {
                            plain.push_str(non_empty[0]);
                        } else {
                            plain.push_str(&row_plain.join("\t"));
                        }
                        plain.push('\n');
                        tbl_html.push_str("<tr>");
                        tbl_html.push_str(&row_html);
                        tbl_html.push_str("</tr>");
                    }
                }
                tbl_html.push_str("</table>");
                if row_count > 0 {
                    // Only emit rich table HTML if multiple cells or multiple rows were selected
                    let multi_cell = plain.contains('\t') || row_count > 1;
                    if multi_cell {
                        has_rich = true;
                        html.push_str(&tbl_html);
                    }
                }
            }
            Node::CodeBlock(code_block) => {
                let block_text = code_block.selected_text();
                if !block_text.is_empty() {
                    plain.push_str(&block_text);
                    plain.push('\n');
                }
            }
            Node::Definition { .. } | Node::Break { .. } | Node::Divider | Node::Unknown => {}
        }

        (plain, has_rich.then_some(html))
    }
}

impl Paragraph {
    fn visual_units(&self) -> f32 {
        let mut units = 0.0f32;
        for c in &self.children {
            for ch in c.text.chars() {
                units += if ch.is_ascii() { 1.0 } else { 2.0 };
            }
        }
        units
    }

    fn render(
        &self,
        node_cx: &NodeContext,
        window: &mut Window,
        cx: &mut App,
    ) -> impl IntoElement {
        self.render_inner(node_cx, window, cx, true)
    }

    fn render_inner(
        &self,
        node_cx: &NodeContext,
        _window: &mut Window,
        cx: &mut App,
        fill_width: bool,
    ) -> impl IntoElement {
        let span = self.span;
        let children = &self.children;
        let icon_provider = cx.try_global::<super::LocalFileIconProvider>().cloned();

        let mut child_nodes: Vec<AnyElement> = vec![];

        let mut text = String::new();
        let mut highlights: Vec<(Range<usize>, HighlightStyle)> = vec![];
        let mut links: Vec<(Range<usize>, LinkMark)> = vec![];
        let mut inline_maths: Vec<(Range<usize>, String)> = vec![];
        let mut inline_icons: Vec<(usize, Arc<gpui::RenderImage>)> = vec![];
        let mut offset = 0;

        let mut ix = 0;
        for inline_node in children {
            if let Some(image) = &inline_node.image {
                if !text.is_empty() {
                    let mut st = inline_node.state.lock().unwrap();
                    st.set_text(text.clone().into());
                    st.set_inline_maths(inline_maths.clone());
                    drop(st);
                    child_nodes.push(
                        Inline::new(
                            ix,
                            inline_node.state.clone(),
                            links.clone(),
                            highlights.clone(),
                            inline_icons.clone(),
                        )
                        .into_any_element(),
                    );
                }
                if let Some((is_disp, _, mw, mh)) = parse_math_image_meta(image) {
                    let local_path = uri_to_local_path(&image.url);
                    let pic = img(local_path)
                        .w(px(mw))
                        .max_w_full()
                        .h(px(mh))
                        .object_fit(ObjectFit::Contain);
                    let wrapped = h_flex()
                        .when(is_disp, |d| d.w_full().justify_center().py_1())
                        .child(pic)
                        .into_any_element();
                    child_nodes.push(
                        SelectableFormula {
                            id: ElementId::from(ix),
                            state: inline_node.state.clone(),
                            inner: wrapped,
                        }
                        .into_any_element(),
                    );
                } else {
                    let resolved_img: gpui::ImageSource = cx
                        .try_global::<super::LocalThumbResolver>()
                        .and_then(|r| (r.0)(image.url.as_ref()))
                        .map(gpui::ImageSource::from)
                        .unwrap_or_else(|| gpui::ImageSource::from(image.url.clone()));
                    child_nodes.push(
                        img(resolved_img)
                            .id(ix)
                            .object_fit(ObjectFit::Contain)
                            .max_w(relative(1.))
                            .when_some(image.width, |this, width| this.w(width))
                            .when_some(image.link.clone(), |this, link| {
                                let title = image.title();
                                this.cursor_pointer()
                                    .tooltip(move |window, cx| {
                                        Tooltip::new(title.clone()).build(window, cx)
                                    })
                                    .on_click(move |_, _, cx| {
                                        cx.stop_propagation();
                                        cx.open_url(&link.url);
                                    })
                            })
                            .into_any_element(),
                    );
                }

                text.clear();
                links.clear();
                highlights.clear();
                inline_maths.clear();
                inline_icons.clear();
                offset = 0;
            } else {
                // Detect local file reference links -> paint native Windows OS file-type icon inline!
                let mut local_icon_prefix: &'static str = "";
                for (_, style) in &inline_node.marks {
                    if let Some(mut lm) = style.link.clone() {
                        if let Some(identifier) = lm.identifier.as_ref()
                            && let Some(mark) = node_cx.link_refs.get(identifier)
                        {
                            lm = mark.clone();
                        }
                        let u = lm.url.as_ref();
                        let is_local = !u.is_empty()
                            && !u.starts_with("http://")
                            && !u.starts_with("https://")
                            && !u.starts_with("mailto:")
                            && !u.starts_with('#')
                            && !u.starts_with("ai-math-");
                        if is_local {
                            let first = inline_node.text.chars().next();
                            let has_icon = first.is_some_and(|c| {
                                matches!(c, '📄' | '📁' | '🖼' | '🎬' | '📝' | '📊' | '📦' | '📎')
                            });
                            if !has_icon {
                                if let Some(ref prov) = icon_provider
                                    && let Some(rimg) = (prov.0)(u)
                                {
                                    // Reserve ~16px inline slot for the native OS shell icon
                                    local_icon_prefix = "\u{2002}\u{2002}\u{2006}";
                                    inline_icons.push((offset, rimg));
                                } else {
                                    local_icon_prefix = local_file_icon(u);
                                }
                            }
                        }
                        break;
                    }
                }
                let prefix_len = local_icon_prefix.len();
                if prefix_len > 0 {
                    text.push_str(local_icon_prefix);
                }
                let text_len = inline_node.text.len();
                text.push_str(&inline_node.text);

                let mut node_highlights = vec![];
                for (range, style) in &inline_node.marks {
                    let inner_range = if prefix_len > 0 && range.start == 0 {
                        offset..(offset + prefix_len + range.end)
                    } else {
                        (offset + prefix_len + range.start)..(offset + prefix_len + range.end)
                    };

                    let mut highlight = HighlightStyle::default();
                    if style.bold {
                        highlight.font_weight = Some(FontWeight::BOLD);
                    }
                    if style.italic {
                        highlight.font_style = Some(FontStyle::Italic);
                    }
                    if style.strikethrough {
                        highlight.strikethrough = Some(gpui::StrikethroughStyle {
                            thickness: gpui::px(1.),
                            ..Default::default()
                        });
                    }
                    if style.code {
                        highlight.background_color = Some(cx.theme().accent);
                    }

                    if let Some(mut link_mark) = style.link.clone() {
                        if let Some(identifier) = link_mark.identifier.as_ref()
                            && let Some(mark) = node_cx.link_refs.get(identifier)
                        {
                            link_mark = mark.clone();
                        }

                        if let Some(hex) = link_mark.url.strip_prefix("ai-math-inline:") {
                            if let Some(latex) = hex_decode(hex) {
                                inline_maths.push((inner_range.clone(), latex));
                            }
                        } else {
                            let is_local = !link_mark.url.starts_with("http://")
                                && !link_mark.url.starts_with("https://")
                                && !link_mark.url.starts_with("mailto:")
                                && !link_mark.url.starts_with('#');
                            if is_local {
                                highlight.color = Some(gpui::rgb(0x006b52).into());
                                highlight.background_color = Some(gpui::rgba(0x00866714).into());
                            } else {
                                highlight.color = Some(cx.theme().link);
                            }
                            highlight.underline = Some(gpui::UnderlineStyle {
                                thickness: gpui::px(1.),
                                ..Default::default()
                            });
                            links.push((inner_range.clone(), link_mark));
                        }
                    }

                    node_highlights.push((inner_range, highlight));
                }

                highlights = gpui::combine_highlights(highlights, node_highlights).collect();
                offset += prefix_len + text_len;
            }
            ix += 1;
        }

        // Add the last text node
        if !text.is_empty() {
            let mut st = self.state.lock().unwrap();
            st.set_text(text.into());
            st.set_inline_maths(inline_maths);
            drop(st);
            child_nodes.push(
                Inline::new(ix, self.state.clone(), links, highlights, inline_icons)
                    .into_any_element(),
            );
        }

        div()
            .id(span.unwrap_or_default())
            .min_w_0()
            .max_w_full()
            .when(fill_width, |d| d.w_full())
            .children(child_nodes)
    }
}

#[derive(Default, Clone, Copy)]
struct NodeRenderOptions {
    in_list: bool,
    todo: bool,
    ordered: bool,
    depth: usize,
    is_last: bool,
}

impl NodeRenderOptions {
    fn is_last(mut self, is_last: bool) -> Self {
        self.is_last = is_last;
        self
    }
}

impl Paragraph {
    fn to_markdown(&self) -> String {
        let mut text = self
            .children
            .iter()
            .map(|text_node| {
                let mut text = text_node.text.to_string();
                for (range, style) in &text_node.marks {
                    if style.bold {
                        text = format!("**{}**", &text_node.text[range.clone()]);
                    }
                    if style.italic {
                        text = format!("*{}*", &text_node.text[range.clone()]);
                    }
                    if style.strikethrough {
                        text = format!("~~{}~~", &text_node.text[range.clone()]);
                    }
                    if style.code {
                        text = format!("`{}`", &text_node.text[range.clone()]);
                    }
                    if let Some(link) = &style.link {
                        text = format!("[{}]({})", &text_node.text[range.clone()], link.url);
                    }
                }

                if let Some(image) = &text_node.image {
                    let alt = image.alt.clone().unwrap_or_default();
                    let title = image
                        .title
                        .clone()
                        .map_or(String::new(), |t| format!(" \"{}\"", t));
                    text.push_str(&format!("![{}]({}{})", alt, image.url, title))
                }

                text
            })
            .collect::<Vec<_>>()
            .join("");

        text.push_str("\n\n");
        text
    }
}

impl Node {
    /// Converts the node to markdown format.
    ///
    /// This is used to generate markdown for test.
    #[allow(dead_code)]
    pub(crate) fn to_markdown(&self) -> String {
        match self {
            Node::Root { children } => children
                .iter()
                .map(|child| child.to_markdown())
                .collect::<Vec<_>>()
                .join("\n\n"),
            Node::Paragraph(paragraph) => paragraph.to_markdown(),
            Node::Heading { level, children } => {
                let hashes = "#".repeat(*level as usize);
                format!("{} {}", hashes, children.to_markdown())
            }
            Node::Blockquote { children } => {
                let content = children
                    .iter()
                    .map(|child| child.to_markdown())
                    .collect::<Vec<_>>()
                    .join("\n\n");

                content
                    .lines()
                    .map(|line| format!("> {}", line))
                    .collect::<Vec<_>>()
                    .join("\n")
            }
            Node::List { children, ordered } => children
                .iter()
                .enumerate()
                .map(|(i, child)| {
                    let prefix = if *ordered {
                        format!("{}. ", i + 1)
                    } else {
                        "- ".to_string()
                    };
                    format!("{}{}", prefix, child.to_markdown())
                })
                .collect::<Vec<_>>()
                .join("\n"),
            Node::ListItem {
                children, checked, ..
            } => {
                let checkbox = if let Some(checked) = checked {
                    if *checked { "[x] " } else { "[ ] " }
                } else {
                    ""
                };
                format!(
                    "{}{}",
                    checkbox,
                    children
                        .iter()
                        .map(|child| child.to_markdown())
                        .collect::<Vec<_>>()
                        .join("\n")
                )
            }
            Node::CodeBlock(code_block) => {
                format!(
                    "```{}\n{}\n```",
                    code_block.lang.clone().unwrap_or_default(),
                    code_block.code()
                )
            }
            Node::Table(table) => {
                let header = table
                    .children
                    .first()
                    .map(|row| {
                        row.children
                            .iter()
                            .map(|cell| cell.children.to_markdown())
                            .collect::<Vec<_>>()
                            .join(" | ")
                    })
                    .unwrap_or_default();
                let alignments = table
                    .column_aligns
                    .iter()
                    .map(|align| {
                        match align {
                            ColumnumnAlign::Left => ":--",
                            ColumnumnAlign::Center => ":-:",
                            ColumnumnAlign::Right => "--:",
                        }
                        .to_string()
                    })
                    .collect::<Vec<_>>()
                    .join(" | ");
                let rows = table
                    .children
                    .iter()
                    .skip(1)
                    .map(|row| {
                        row.children
                            .iter()
                            .map(|cell| cell.children.to_markdown())
                            .collect::<Vec<_>>()
                            .join(" | ")
                    })
                    .collect::<Vec<_>>()
                    .join("\n");
                format!("{}\n{}\n{}", header, alignments, rows)
            }
            Node::Break { html } => {
                if *html {
                    "<br>".to_string()
                } else {
                    "\n".to_string()
                }
            }
            Node::Divider => "---".to_string(),
            Node::Definition {
                identifier,
                url,
                title,
            } => {
                if let Some(title) = title {
                    format!("[{}]: {} \"{}\"", identifier, url, title)
                } else {
                    format!("[{}]: {}", identifier, url)
                }
            }
            Node::Unknown => "".to_string(),
        }
        .trim()
        .to_string()
    }
}

impl Node {
    fn render_list_item(
        item: &Node,
        ix: usize,
        options: NodeRenderOptions,
        node_cx: &NodeContext,
        window: &mut Window,
        cx: &mut App,
    ) -> AnyElement {
        match item {
            Node::ListItem {
                children,
                spread,
                checked,
            } => v_flex()
                .id("li")
                .w_full()
                .min_w_0()
                .when(*spread, |this| this.child(div()))
                .children({
                    let mut items: Vec<Div> = Vec::with_capacity(children.len());

                    for (child_ix, child) in children.iter().enumerate() {
                        match child {
                            Node::Paragraph(_) => {
                                let last_not_list = child_ix > 0
                                    && !matches!(children[child_ix - 1], Node::List { .. });

                                let text = child.render_block(
                                    NodeRenderOptions {
                                        depth: options.depth + 1,
                                        todo: checked.is_some(),
                                        is_last: true,
                                        ..options
                                    },
                                    node_cx,
                                    window,
                                    cx,
                                );

                                // merge content into last item.
                                if last_not_list {
                                    if let Some(item_item) = items.last_mut() {
                                        item_item.extend(vec![
                                            div()
                                                .flex_1()
                                                .min_w_0()
                                                .overflow_hidden()
                                                .child(text)
                                                .into_any_element(),
                                        ]);
                                        continue;
                                    }
                                }

                                items.push(
                                    h_flex()
                                        .w_full()
                                        .min_w_0()
                                        .relative()
                                        .items_start()
                                        .content_start()
                                        .when(!options.todo && checked.is_none(), |this| {
                                            this.child(div().flex_shrink_0().child(
                                                list_item_prefix(
                                                    ix,
                                                    options.ordered,
                                                    options.depth,
                                                ),
                                            ))
                                        })
                                        .when_some(*checked, |this, checked| {
                                            // Todo list checkbox
                                            this.child(
                                                div()
                                                    .flex()
                                                    .flex_shrink_0()
                                                    .mt(rems(0.4))
                                                    .mr_1p5()
                                                    .size(rems(0.875))
                                                    .items_center()
                                                    .justify_center()
                                                    .rounded(cx.theme().radius.half())
                                                    .border_1()
                                                    .border_color(cx.theme().primary)
                                                    .text_color(cx.theme().primary_foreground)
                                                    .when(checked, |this| {
                                                        this.bg(cx.theme().primary).child(
                                                            Icon::new(IconName::Check)
                                                                .size_2()
                                                                .text_xs(),
                                                        )
                                                    }),
                                            )
                                        })
                                        .child(
                                            div()
                                                .flex_1()
                                                .min_w_0()
                                                .overflow_hidden()
                                                .child(text),
                                        ),
                                );
                            }
                            Node::List { .. } => {
                                items.push(
                                    div()
                                        .w_full()
                                        .min_w_0()
                                        .ml(rems(1.))
                                        .child(child.render_block(
                                            NodeRenderOptions {
                                                depth: options.depth + 1,
                                                todo: checked.is_some(),
                                                is_last: true,
                                                ..options
                                            },
                                            node_cx,
                                            window,
                                            cx,
                                        )),
                                );
                            }
                            _ => {}
                        }
                    }
                    items
                })
                .into_any_element(),
            _ => div().into_any_element(),
        }
    }

    fn render_table(
        item: &Node,
        node_cx: &NodeContext,
        window: &mut Window,
        cx: &mut App,
    ) -> impl IntoElement {
        let (col_fracs, col_mins): (Vec<f32>, Vec<f32>) = match item {
            Node::Table(table) => {
                let mut max_units: Vec<f32> = vec![];
                for row in table.children.iter() {
                    for (ix, cell) in row.children.iter().enumerate() {
                        if max_units.len() <= ix {
                            max_units.push(2.0);
                        }
                        let u = cell.children.visual_units().clamp(2.0, 48.0);
                        if u > max_units[ix] {
                            max_units[ix] = u;
                        }
                    }
                }
                let weights: Vec<f32> = max_units
                    .iter()
                    .map(|&u| (u + 2.2).powf(0.88).max(3.6))
                    .collect();
                let sum: f32 = weights.iter().sum::<f32>().max(1.0);
                let fracs: Vec<f32> = weights.into_iter().map(|w| w / sum).collect();
                let mins: Vec<f32> = max_units
                    .iter()
                    .map(|&u| (u.min(14.0) * 7.8 + 22.0).clamp(38.0, 134.0))
                    .collect();
                (fracs, mins)
            }
            _ => (vec![], vec![]),
        };
        let table_md = item.to_markdown();
        let math_conv = cx.try_global::<super::LocalMathMlConverter>().cloned();
        let table_html_tsv = item.table_to_html_and_tsv(&|latex, disp| {
            if let Some(ref conv) = math_conv {
                (conv.0)(latex, disp)
            } else {
                html_escape(latex)
            }
        });
        let tv_state = crate::global_state::GlobalState::global(cx)
            .text_view_state()
            .cloned();

        match item {
            Node::Table(table) => div()
                .pt(px(6.))
                .pb(px(10.))
                .w_full()
                .min_w_0()
                .child(
                    v_flex()
                        .id("table")
                        .w_full()
                        .min_w_0()
                        .overflow_hidden()
                        .border_1()
                        .border_color(gpui::rgb(0xd8e2e6))
                        .rounded(px(8.))
                        .on_mouse_down(gpui::MouseButton::Right, move |ev, window, cx| {
                            let (sel, sel_html) = tv_state
                                .as_ref()
                                .and_then(|s| s.read(cx).selection_rich(cx))
                                .unwrap_or((String::new(), None));
                            if let Some(handler) = cx.try_global::<super::LocalTextMenuHandler>().cloned()
                                && (handler.0)(
                                    ev.position,
                                    sel.trim().to_owned(),
                                    sel_html,
                                    None,
                                    Some(table_md.clone()),
                                    table_html_tsv.clone(),
                                    window,
                                    cx,
                                )
                            {
                                cx.stop_propagation();
                            }
                        })
                        .children({
                            let mut rows = Vec::with_capacity(table.children.len());
                            for (row_ix, row) in table.children.iter().enumerate() {
                                rows.push(
                                    div()
                                        .id(("table-row", row_ix))
                                        .bg(gpui::rgb(match row_ix {
                                            0 => 0xe6f3ef,
                                            n if n % 2 == 0 => 0xf7fbfa,
                                            _ => 0xffffff,
                                        }))
                                        .when(row_ix == 0, |d| {
                                            d.font_weight(FontWeight::SEMIBOLD)
                                                .text_color(gpui::rgb(0x144b40))
                                        })
                                        .w_full()
                                        .min_w_0()
                                        .when(row_ix < table.children.len() - 1, |this| {
                                            this.border_b_1()
                                        })
                                        .border_color(gpui::rgb(0xd8e2e6))
                                        .flex()
                                        .flex_row()
                                        .children({
                                            let mut cells = Vec::with_capacity(row.children.len());
                                            let n_cols = row.children.len().max(1);
                                            for (ix, cell) in row.children.iter().enumerate() {
                                                let align = table.column_align(ix);
                                                let is_last_col = ix == row.children.len() - 1;
                                                let frac = col_fracs
                                                    .get(ix)
                                                    .copied()
                                                    .unwrap_or(1.0 / n_cols as f32);
                                                let min_w = col_mins.get(ix).copied().unwrap_or(64.0);

                                                cells.push(
                                                    v_flex()
                                                        .id(("col", ix))
                                                        .w(relative(frac))
                                                        .min_w(px(min_w))
                                                        .overflow_hidden()
                                                        .px_2p5()
                                                        .py(px(7.))
                                                        .when(!is_last_col, |this| {
                                                            this.border_r_1()
                                                                .border_color(gpui::rgb(0xd8e2e6))
                                                        })
                                                        .whitespace_normal()
                                                        .when(
                                                            align == ColumnumnAlign::Center,
                                                            |this| this.text_center(),
                                                        )
                                                        .when(
                                                            align == ColumnumnAlign::Right,
                                                            |this| this.text_right(),
                                                        )
                                                        .child(
                                                            cell.children.render(node_cx, window, cx),
                                                        ),
                                                )
                                            }
                                            cells
                                        }),
                                )
                            }
                            rows
                        }),
                )
                .into_any_element(),
            _ => div().into_any_element(),
        }
    }

    pub(super) fn render_root(
        &self,
        list_state: Option<ListState>,
        node_cx: &NodeContext,
        window: &mut Window,
        cx: &mut App,
    ) -> impl IntoElement {
        let options = NodeRenderOptions {
            is_last: true,
            ..Default::default()
        };

        let Some(list_state) = list_state else {
            return self
                .render_block(options, node_cx, window, cx)
                .into_any_element();
        };

        let children = match self {
            Node::Root { children } => children,
            _ => return div().into_any_element(),
        };

        let children = children.clone();
        let node_cx = node_cx.clone();

        if list_state.item_count() != children.len() {
            list_state.reset(children.len());
        }

        gpui::list(list_state, move |ix, window, cx| {
            let is_last = ix + 1 == children.len();
            children[ix]
                .render_block(options.is_last(is_last), &node_cx, window, cx)
                .into_any_element()
        })
        .size_full()
        .into_any()
    }

    fn render_block(
        &self,
        options: NodeRenderOptions,
        node_cx: &NodeContext,
        window: &mut Window,
        cx: &mut App,
    ) -> AnyElement {
        let mb = if options.in_list || options.is_last {
            rems(0.)
        } else {
            node_cx.style.paragraph_gap
        };

        match self {
            Node::Root { children } => div()
                .id("div")
                .w_full()
                .min_w_0()
                .children(
                    children
                        .into_iter()
                        .enumerate().map(move |(ix,node)|{
                            let block=node.render_block(options.is_last(ix+1==children.len()),node_cx,window,cx);
                            match node {
                                Node::Heading { level, .. } if ix > 0 => {
                                    let top = if *level <= 2 { px(14.) } else { px(11.) };
                                    div().w_full().pt(top).child(block).into_any_element()
                                }
                                _ => block,
                            }
                        }),
                )
                .into_any_element(),
            Node::Paragraph(paragraph) => div()
                .id("p")
                .w_full()
                .min_w_0()
                .pb(mb)
                .child(paragraph.render(node_cx, window, cx))
                .into_any_element(),
            Node::Heading { level, children } => {
                let (text_size, font_weight) = match level {
                    1 => (rems(2.), FontWeight::BOLD),
                    2 => (rems(1.5), FontWeight::SEMIBOLD),
                    3 => (rems(1.25), FontWeight::SEMIBOLD),
                    4 => (rems(1.125), FontWeight::SEMIBOLD),
                    5 => (rems(1.), FontWeight::SEMIBOLD),
                    6 => (rems(1.), FontWeight::MEDIUM),
                    _ => (rems(1.), FontWeight::NORMAL),
                };

                let mut text_size = text_size.to_pixels(node_cx.style.heading_base_font_size);
                if let Some(f) = node_cx.style.heading_font_size.as_ref() {
                    text_size = (f)(*level, node_cx.style.heading_base_font_size);
                }

                h_flex()
                    .id(("h", *level as usize))
                    .w_full()
                    .min_w_0()
                    .pb(px(6.)).line_height(text_size*1.38)
                    .whitespace_normal()
                    .text_size(text_size)
                    .font_weight(font_weight)
                    .child(children.render(node_cx, window, cx))
                    .into_any_element()
            }
            Node::Blockquote { children } => div()
                .w_full()
                .min_w_0()
                .pb(mb)
                .child(
                    div()
                        .id("blockquote")
                        .w_full()
                        .min_w_0()
                        .text_color(cx.theme().muted_foreground)
                        .border_l_3()
                        .border_color(cx.theme().secondary_active)
                        .px_4()
                        .children({
                            let children_len = children.len();
                            children.into_iter().enumerate().map(move |(index, c)| {
                                let is_last = index == children_len - 1;
                                c.render_block(options.is_last(is_last), node_cx, window, cx)
                            })
                        }),
                )
                .into_any_element(),
            Node::List { children, ordered } => v_flex()
                .id(if *ordered { "ol" } else { "ul" })
                .w_full()
                .min_w_0()
                .pb(mb)
                .children({
                    let mut items = Vec::with_capacity(children.len());
                    let mut ix = 0;
                    for item in children.into_iter() {
                        let is_item = item.is_list_item();

                        items.push(Self::render_list_item(
                            item,
                            ix,
                            NodeRenderOptions {
                                ordered: *ordered,
                                ..options
                            },
                            node_cx,
                            window,
                            cx,
                        ));

                        if is_item {
                            ix += 1;
                        }
                    }
                    items
                })
                .into_any_element(),
            Node::CodeBlock(code_block) => code_block.render(&options, node_cx, window, cx),
            Node::Table { .. } => Self::render_table(self, node_cx, window, cx).into_any_element(),
            Node::Divider => div()
                .w_full()
                .pb(mb)
                .child(div().id("divider").w_full().bg(cx.theme().border).h(px(2.)))
                .into_any_element(),
            Node::Break { .. } => div().id("break").into_any_element(),
            Node::Unknown | Node::Definition { .. } => div().into_any_element(),
            _ => {
                if cfg!(debug_assertions) {
                    tracing::warn!("unknown implementation: {:?}", self);
                }

                div().into_any_element()
            }
        }
    }
}

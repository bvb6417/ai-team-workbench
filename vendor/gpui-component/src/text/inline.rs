use std::{
    ops::Range,
    rc::Rc,
    sync::{Arc, Mutex},
};

use gpui::{
    point, px, quad, App, BorderStyle, Bounds, CursorStyle, Edges, Element, ElementId,
    GlobalElementId, Half, HighlightStyle, Hitbox, HitboxBehavior, InspectorElementId, IntoElement,
    LayoutId, MouseMoveEvent, MouseUpEvent, Pixels, Point, SharedString, StyledText, TextLayout,
    Window,
};

use crate::{global_state::GlobalState, input::Selection, text::node::LinkMark, ActiveTheme};

/// A inline element used to render a inline text and support selectable.
///
/// All text in TextView (including the CodeBlock) used this for text rendering.
pub(super) struct Inline {
    id: ElementId,
    text: SharedString,
    links: Rc<Vec<(Range<usize>, LinkMark)>>,
    highlights: Vec<(Range<usize>, HighlightStyle)>,
    inline_icons: Vec<(usize, Arc<gpui::RenderImage>)>,
    styled_text: StyledText,
    text_align: gpui::TextAlign,

    state: Arc<Mutex<InlineState>>,
}

/// The inline text state, used RefCell to keep the selection state.
#[derive(Debug, Default, PartialEq)]
pub(crate) struct InlineState {
    hovered_index: Option<usize>,
    /// The text that actually rendering, matched with selection.
    pub(super) text: SharedString,
    pub(super) selection: Option<Selection>,
    /// Inline math spans `(byte_range_in_text, raw_latex)` for seamless Word MathML copy.
    pub(super) inline_maths: Vec<(Range<usize>, String)>,
    /// True when a rendered formula image node intersects the current drag selection.
    pub(super) image_selected: bool,
}

impl InlineState {
    /// Save actually rendered text for selected text to use.
    pub(crate) fn set_text(&mut self, text: SharedString) {
        self.text = text;
    }

    pub(crate) fn set_inline_maths(&mut self, maths: Vec<(Range<usize>, String)>) {
        self.inline_maths = maths;
    }
}

impl Inline {
    pub(super) fn new(
        id: impl Into<ElementId>,
        state: Arc<Mutex<InlineState>>,
        links: Vec<(Range<usize>, LinkMark)>,
        highlights: Vec<(Range<usize>, HighlightStyle)>,
        inline_icons: Vec<(usize, Arc<gpui::RenderImage>)>,
    ) -> Self {
        let text = state.lock().unwrap().text.clone();
        Self {
            id: id.into(),
            links: Rc::new(links),
            highlights,
            inline_icons,
            text: text.clone(),
            styled_text: StyledText::new(text),
            text_align: gpui::TextAlign::Left,
            state,
        }
    }

    /// Compute the exact horizontal paint offset GPUI applies to a wrapped line at `row_y`
    /// for `TextAlign::Center` / `TextAlign::Right` (compensating for GPUI 0.2.2's
    /// `TextLayout::position_for_index`, which always returns unaligned left-based coordinates).
    fn row_align_dx(
        text: &str,
        text_layout: &TextLayout,
        bounds: &Bounds<Pixels>,
        align: gpui::TextAlign,
        row_y: Pixels,
    ) -> Pixels {
        if matches!(align, gpui::TextAlign::Left) {
            return px(0.);
        }
        let mut max_x = bounds.left();
        let mut off = 0usize;
        for ch in text.chars() {
            let next_off = off + ch.len_utf8();
            if let Some(p) = text_layout.position_for_index(off) {
                if let Some(np) = text_layout.position_for_index(next_off) {
                    if np.y == p.y {
                        if (p.y - row_y).abs() < px(1.) && np.x > max_x {
                            max_x = np.x;
                        }
                    } else if ch != '\n' && np.y > p.y && np.x > bounds.left() + px(0.5) {
                        if (np.y - row_y).abs() < px(1.) && np.x > max_x {
                            max_x = np.x;
                        }
                    } else if (p.y - row_y).abs() < px(1.) && p.x > max_x {
                        max_x = p.x;
                    }
                } else if (p.y - row_y).abs() < px(1.) && p.x > max_x {
                    max_x = p.x;
                }
            }
            off = next_off;
        }
        if let Some(end_p) = text_layout.position_for_index(text.len())
            && (end_p.y - row_y).abs() < px(1.)
            && end_p.x > max_x
        {
            max_x = end_p.x;
        }
        let line_w = (max_x - bounds.left()).max(px(0.));
        match align {
            gpui::TextAlign::Left => px(0.),
            gpui::TextAlign::Center => ((bounds.size.width - line_w) * 0.5).max(px(0.)),
            gpui::TextAlign::Right => (bounds.size.width - line_w).max(px(0.)),
        }
    }

    /// Get link at given mouse position (accounting for text alignment).
    fn link_for_position(
        text: &str,
        layout: &TextLayout,
        bounds: &Bounds<Pixels>,
        align: gpui::TextAlign,
        links: &Vec<(Range<usize>, LinkMark)>,
        position: Point<Pixels>,
    ) -> Option<LinkMark> {
        let mut adj = position;
        if !matches!(align, gpui::TextAlign::Left) && bounds.contains(&position) {
            let lh = layout.line_height().max(px(1.));
            let row_ix = ((position.y - bounds.top()) / lh).floor().max(0.);
            let row_y = bounds.top() + lh * row_ix;
            let dx = Self::row_align_dx(text, layout, bounds, align, row_y);
            adj.x -= dx;
        }
        let offset = layout.index_for_position(adj).ok()?;
        for (range, link) in links.iter() {
            if range.contains(&offset) {
                return Some(link.clone());
            }
        }

        None
    }

    /// Paint selected bounds for debug.
    #[allow(unused)]
    fn paint_selected_bounds(&self, bounds: Bounds<Pixels>, window: &mut Window, cx: &mut App) {
        window.paint_quad(gpui::PaintQuad {
            bounds,
            background: cx.theme().blue.alpha(0.01).into(),
            corner_radii: gpui::Corners::default(),
            border_color: gpui::transparent_black(),
            border_style: BorderStyle::default(),
            border_widths: gpui::Edges::all(px(0.)),
        });
    }

    fn layout_selections(
        &self,
        text_layout: &TextLayout,
        bounds: &Bounds<Pixels>,
        _window: &mut Window,
        cx: &mut App,
    ) -> (bool, bool, Option<Selection>) {
        let Some(text_view_state) = GlobalState::global(cx).text_view_state() else {
            return (false, false, None);
        };

        let text_view_state = text_view_state.read(cx);
        let is_selectable = text_view_state.is_selectable();
        if !text_view_state.has_selection() {
            return (is_selectable, false, None);
        }

        let line_height = text_layout.line_height();
        let Some((anchor, head)) = text_view_state.selection_ends() else {
            return (true, false, None);
        };

        let mut selection: Option<Selection> = None;
        let mut offset = 0;
        let mut chars = self.text.chars().peekable();
        while let Some(c) = chars.next() {
            let Some(mut pos) = text_layout.position_for_index(offset) else {
                offset += c.len_utf8();
                continue;
            };

            let mut char_width = if c.len_utf8() > 1 {
                line_height * 0.85
            } else {
                line_height.half()
            };
            if let Some(next_pos) = text_layout.position_for_index(offset + c.len_utf8()) {
                if next_pos.y == pos.y {
                    char_width = (next_pos.x - pos.x).max(px(1.));
                } else if c != '\n' && next_pos.y > pos.y && next_pos.x > bounds.left() + px(0.5) {
                    // GPUI's TextLayout maps soft-wrap boundary byte indices to the trailing edge
                    // of the previous row. Snap the first glyph of each wrapped row to bounds.left()
                    // on next_pos.y so it can be selected cleanly on lines 2+.
                    pos = point(bounds.left(), next_pos.y);
                    char_width = (next_pos.x - bounds.left()).max(px(1.));
                }
            }

            let dx = Self::row_align_dx(&self.text, text_layout, bounds, self.text_align, pos.y);
            pos.x += dx;

            if super::selected_glyph(pos, char_width, anchor, head, line_height) {
                if selection.is_none() {
                    selection = Some((offset..offset).into());
                }

                let next_offset = offset + c.len_utf8();
                selection.as_mut().unwrap().end = next_offset;
            }

            offset += c.len_utf8();
        }

        (true, true, selection)
    }

    /// Paint the selection background (honoring TextAlign::Left / Center / Right).
    fn paint_selection(
        text: &str,
        selection: &Selection,
        text_layout: &TextLayout,
        bounds: &Bounds<Pixels>,
        align: gpui::TextAlign,
        window: &mut Window,
        cx: &mut App,
    ) {
        let mut start = selection.start;
        let mut end = selection.end;
        if end < start {
            std::mem::swap(&mut start, &mut end);
        }
        let Some(mut start_position) = text_layout.position_for_index(start) else {
            return;
        };
        if let Some(ch) = text.get(start..).and_then(|s| s.chars().next())
            && ch != '\n'
            && let Some(np) = text_layout.position_for_index(start + ch.len_utf8())
            && np.y > start_position.y
            && np.x > bounds.left() + px(0.5)
        {
            start_position = point(bounds.left(), np.y);
        }
        let Some(mut end_position) = text_layout.position_for_index(end) else {
            return;
        };

        let start_dx = Self::row_align_dx(text, text_layout, bounds, align, start_position.y);
        let end_dx = Self::row_align_dx(text, text_layout, bounds, align, end_position.y);
        start_position.x += start_dx;
        end_position.x += end_dx;

        let line_height = text_layout.line_height();
        if start_position.y == end_position.y {
            window.paint_quad(quad(
                Bounds::from_corners(
                    start_position,
                    point(end_position.x, end_position.y + line_height),
                ),
                px(0.),
                cx.theme().selection,
                Edges::default(),
                gpui::transparent_black(),
                BorderStyle::default(),
            ));
        } else {
            window.paint_quad(quad(
                Bounds::from_corners(
                    start_position,
                    point(bounds.right(), start_position.y + line_height),
                ),
                px(0.),
                cx.theme().selection,
                Edges::default(),
                gpui::transparent_black(),
                BorderStyle::default(),
            ));

            if end_position.y > start_position.y + line_height {
                window.paint_quad(quad(
                    Bounds::from_corners(
                        point(bounds.left(), start_position.y + line_height),
                        point(bounds.right(), end_position.y),
                    ),
                    px(0.),
                    cx.theme().selection,
                    Edges::default(),
                    gpui::transparent_black(),
                    BorderStyle::default(),
                ));
            }

            window.paint_quad(quad(
                Bounds::from_corners(
                    point(bounds.left() + end_dx, end_position.y),
                    point(end_position.x, end_position.y + line_height),
                ),
                px(0.),
                cx.theme().selection,
                Edges::default(),
                gpui::transparent_black(),
                BorderStyle::default(),
            ));
        }
    }
}

impl IntoElement for Inline {
    type Element = Self;

    fn into_element(self) -> Self::Element {
        self
    }
}

impl Element for Inline {
    type RequestLayoutState = ();
    type PrepaintState = Hitbox;

    fn id(&self) -> Option<ElementId> {
        Some(self.id.clone())
    }

    fn source_location(&self) -> Option<&'static std::panic::Location<'static>> {
        None
    }

    fn request_layout(
        &mut self,
        global_element_id: Option<&GlobalElementId>,
        inspector_id: Option<&InspectorElementId>,
        window: &mut Window,
        cx: &mut App,
    ) -> (LayoutId, Self::RequestLayoutState) {
        let text_style = window.text_style();
        self.text_align = text_style.text_align;

        let mut runs = Vec::new();
        let mut ix = 0;
        for (range, highlight) in self.highlights.iter() {
            if ix < range.start {
                runs.push(text_style.clone().to_run(range.start - ix));
            }
            runs.push(text_style.clone().highlight(*highlight).to_run(range.len()));
            ix = range.end;
        }
        if ix < self.text.len() {
            runs.push(text_style.to_run(self.text.len() - ix));
        }

        self.styled_text = StyledText::new(self.text.clone()).with_runs(runs);
        let (layout_id, _) =
            self.styled_text
                .request_layout(global_element_id, inspector_id, window, cx);

        (layout_id, ())
    }

    fn prepaint(
        &mut self,
        id: Option<&GlobalElementId>,
        inspector_id: Option<&InspectorElementId>,
        bounds: Bounds<Pixels>,
        _: &mut Self::RequestLayoutState,
        window: &mut Window,
        cx: &mut App,
    ) -> Self::PrepaintState {
        self.styled_text
            .prepaint(id, inspector_id, bounds, &mut (), window, cx);

        let hitbox = window.insert_hitbox(bounds, HitboxBehavior::Normal);
        hitbox
    }

    fn paint(
        &mut self,
        global_id: Option<&GlobalElementId>,
        _: Option<&InspectorElementId>,
        bounds: Bounds<Pixels>,
        _: &mut Self::RequestLayoutState,
        prepaint: &mut Self::PrepaintState,
        window: &mut Window,
        cx: &mut App,
    ) {
        let current_view = window.current_view();
        let hitbox = prepaint;
        let mut state = self.state.lock().unwrap();

        // Viewport culling: skip GPU glyph/sprite/icon emission for paragraphs completely scrolled
        // outside the visible clip mask. Prevents GPUI's D3D11 dynamic sprite buffer from ballooning
        // to multi-MB write-combine rings on long 10k-char messages while preserving off-screen selection!
        if !bounds.intersects(&window.content_mask().bounds) {
            let has_sel = GlobalState::global(cx)
                .text_view_state()
                .is_some_and(|s| s.read(cx).has_selection());
            if has_sel {
                let text_layout = self.styled_text.layout().clone();
                let (_, _, selection) = self.layout_selections(&text_layout, &bounds, window, cx);
                state.selection = selection;
            } else {
                state.selection = None;
            }
            return;
        }

        let text_layout = self.styled_text.layout().clone();
        self.styled_text
            .paint(global_id, None, bounds, &mut (), &mut (), window, cx);

        // Paint inline native OS file-type icons at the exact wrapped glyph position of each file link!
        if !self.inline_icons.is_empty() {
            let lh = text_layout.line_height();
            let sz = px(14.);
            let dy = ((lh - sz) * 0.5).max(px(0.));
            for (byte_ix, img_data) in &self.inline_icons {
                if let Some(mut pos) = text_layout.position_for_index(*byte_ix) {
                    if let Some(ch) = self.text.get(*byte_ix..).and_then(|s| s.chars().next())
                        && let Some(np) = text_layout.position_for_index(*byte_ix + ch.len_utf8())
                        && np.y > pos.y
                        && np.x > bounds.left() + px(0.5)
                    {
                        pos = point(bounds.left(), np.y);
                    }
                    let dx = Self::row_align_dx(&self.text, &text_layout, &bounds, self.text_align, pos.y);
                    let ib = Bounds::new(point(pos.x + dx + px(1.), pos.y + dy), gpui::size(sz, sz));
                    let _ = window.paint_image(
                        ib,
                        gpui::Corners::all(px(2.)),
                        img_data.clone(),
                        0,
                        false,
                    );
                }
            }
        }

        // layout selections
        let (is_selectable, is_selection, selection) =
            self.layout_selections(&text_layout, &bounds, window, cx);

        state.selection = selection;

        if is_selection || is_selectable {
            window.set_cursor_style(CursorStyle::IBeam, &hitbox);
        }

        // link cursor pointer
        let mouse_position = window.mouse_position();
        if let Some(_) = Self::link_for_position(
            &self.text,
            &text_layout,
            &bounds,
            self.text_align,
            &self.links,
            mouse_position,
        ) {
            window.set_cursor_style(CursorStyle::PointingHand, &hitbox);
        }

        if let Some(selection) = &state.selection {
            Self::paint_selection(
                &self.text,
                selection,
                &text_layout,
                &bounds,
                self.text_align,
                window,
                cx,
            );
        }

        // mouse move, update hovered link
        window.on_mouse_event({
            let hitbox = hitbox.clone();
            let text_layout = text_layout.clone();
            let mut hovered_index = state.hovered_index;
            move |event: &MouseMoveEvent, phase, window, cx| {
                if !phase.bubble() || !hitbox.is_hovered(window) {
                    return;
                }

                let current = hovered_index;
                let updated = text_layout.index_for_position(event.position).ok();
                //  notify update when hovering over different links
                if current != updated {
                    hovered_index = updated;
                    cx.notify(current_view);
                }
            }
        });

        {
            // Project patch: handle Right-click on links in Capture phase on MouseDown (while still
            // requiring `hitbox.is_hovered(window)` so occluded links behind composer/popovers NEVER
            // bleed through). Stopping propagation here prevents TextView's MouseDown(Right) menu
            // ("复制思考与消息 / 复制整条消息") from flashing before the file link menu!
            window.on_mouse_event({
                let links = self.links.clone();
                let text = self.text.clone();
                let text_layout = text_layout.clone();
                let hitbox = hitbox.clone();
                let align = self.text_align;

                move |event: &gpui::MouseDownEvent, phase, window, cx| {
                    if event.button != gpui::MouseButton::Right
                        || !phase.capture()
                        || !hitbox.is_hovered(window)
                        || !bounds.contains(&event.position)
                    {
                        return;
                    }

                    if let Some(link) = Self::link_for_position(
                        &text,
                        &text_layout,
                        &bounds,
                        align,
                        &links,
                        event.position,
                    ) {
                        if let Some(handler) = cx.try_global::<super::LocalLinkHandler>().cloned()
                            && (handler.0)(&link.url, event.button, event.position, window, cx)
                        {
                            cx.stop_propagation();
                        }
                    }
                }
            });

            // Handle Left-click on links on MouseUp (so drag-selecting across links doesn't open them).
            window.on_mouse_event({
                let links = self.links.clone();
                let text = self.text.clone();
                let text_layout = text_layout.clone();
                let hitbox = hitbox.clone();
                let align = self.text_align;

                move |event: &MouseUpEvent, phase, window, cx| {
                    if event.button != gpui::MouseButton::Left
                        || !hitbox.is_hovered(window)
                        || !bounds.contains(&event.position)
                        || !phase.bubble()
                    {
                        return;
                    }

                    if let Some(link) = Self::link_for_position(
                        &text,
                        &text_layout,
                        &bounds,
                        align,
                        &links,
                        event.position,
                    ) {
                        if is_selection {
                            return;
                        }
                        if let Some(handler) = cx.try_global::<super::LocalLinkHandler>().cloned()
                            && (handler.0)(&link.url, event.button, event.position, window, cx)
                        {
                            cx.stop_propagation();
                            return;
                        }
                        cx.stop_propagation();
                        cx.open_url(&link.url);
                    }
                }
            });
        }
    }
}

/// Check if a `pos` is within a `bounds`, considering multi-line selections.
#[cfg(test)]
fn point_in_text_selection(
    pos: Point<Pixels>,
    char_width: Pixels,
    bounds: &Bounds<Pixels>,
    line_height: Pixels,
) -> bool {
    let top = bounds.top();
    let bottom = bounds.bottom();
    let left = bounds.left();
    let right = bounds.right();

    // Out of the vertical bounds
    if pos.y + line_height < top || pos.y >= bottom {
        return false;
    }

    let single_line = (bottom - top) <= line_height;
    if single_line {
        // If it's a single line selection, just check horizontal bounds
        return pos.x + char_width.half() >= left && pos.x + char_width.half() <= right;
    }

    let is_above = pos.y <= top;
    let is_below = pos.y + line_height >= bottom;

    if is_above {
        return pos.x + char_width.half() >= left;
    } else if is_below {
        return pos.x + char_width.half() <= right;
    } else {
        return true;
    }
}

#[cfg(test)]
mod tests {
    use super::point_in_text_selection;
    use gpui::{point, px, size, Bounds};

    #[test]
    fn test_point_in_text_selection() {
        let line_height = px(20.);
        let char_width = px(10.);
        let bounds = Bounds {
            origin: point(px(50.), px(50.)),
            size: size(px(100.), px(100.)),
        };

        // First line but haft line height, true
        // | p --------|
        // | selection |
        // |-----------|
        assert!(point_in_text_selection(
            point(px(50.), px(40.)),
            char_width,
            &bounds,
            line_height
        ));

        // First line in selection, true
        // | p --------|
        // | selection |
        // |-----------|
        assert!(point_in_text_selection(
            point(px(50.), px(50.)),
            char_width,
            &bounds,
            line_height
        ));
        // First line, but left out of selection, false
        // p |-----------|
        //   | selection |
        //   |-----------|
        assert!(!point_in_text_selection(
            point(px(40.), px(50.)),
            char_width,
            &bounds,
            line_height
        ));
        // First line but right out of selection, true
        // |-----------| p
        // | selection |
        // |-----------|
        assert!(point_in_text_selection(
            point(px(160.), px(50.)),
            char_width,
            &bounds,
            line_height
        ));

        // Middle line in selection, true
        // |-----------|
        // |     p     |
        // |-----------|
        assert!(point_in_text_selection(
            point(px(100.), px(70.)),
            char_width,
            &bounds,
            line_height
        ));
        // Middle line, but left out of selection, true
        //   |-----------|
        // p | selection |
        //   |-----------|
        assert!(point_in_text_selection(
            point(px(40.), px(70.)),
            char_width,
            &bounds,
            line_height
        ));
        // Middle line, but right out of selection, true
        // |-----------|
        // | selection | p
        // |-----------|
        assert!(point_in_text_selection(
            point(px(160.), px(70.)),
            char_width,
            &bounds,
            line_height
        ));

        // Last line in selection, true
        // |-----------|
        // | selection |
        // |------- p -|
        assert!(point_in_text_selection(
            point(px(100.), px(140.)),
            char_width,
            &bounds,
            line_height
        ));
        // Last line, but left out of selection, true
        //
        //   |-----------|
        //   | selection |
        // p |-----------|
        assert!(point_in_text_selection(
            point(px(40.), px(140.)),
            char_width,
            &bounds,
            line_height
        ));
        // Last line, but right out of selection, false
        // |-----------|
        // | selection |
        // |-----------| p
        assert!(!point_in_text_selection(
            point(px(160.), px(140.)),
            char_width,
            &bounds,
            line_height
        ));

        // Out of vertical bounds (top), false
        //       p
        // |-----------|
        // | selection |
        // |-----------|
        assert!(!point_in_text_selection(
            point(px(100.), px(20.)),
            char_width,
            &bounds,
            line_height
        ));
        // Out of vertical bounds (bottom), false
        // |-----------|
        // | selection |
        // |-----------|
        //       p
        assert!(!point_in_text_selection(
            point(px(100.), px(160.)),
            char_width,
            &bounds,
            line_height
        ));
    }
}

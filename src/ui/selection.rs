use super::{Painter, View, clip_rect, color, contains, rc, row_translation};
use std::ops::Range;
use windows_sys::Win32::Foundation::{POINT, RECT};

pub(super) struct TextLine {
    pub bounds: RECT,
    pub stops: Vec<(i32, usize)>,
}

#[derive(Clone, Copy, Eq, Ord, PartialEq, PartialOrd)]
pub(super) struct TextPart {
    pub row: usize,
    pub translated: bool,
}

#[derive(Clone, Copy, Eq, Ord, PartialEq, PartialOrd)]
struct TextPosition {
    part: TextPart,
    byte: usize,
}

struct VisibleLine {
    part: TextPart,
    line: TextLine,
    hit: RECT,
}

#[derive(Default)]
pub(super) struct Selection {
    origin: Option<TextPosition>,
    extent: Option<TextPosition>,
    drag: Option<POINT>,
    viewport: Option<RECT>,
    lines: Vec<VisibleLine>,
}

impl Selection {
    pub(super) fn begin_frame(&mut self, body: RECT) {
        self.viewport = Some(body);
        self.lines.clear();
    }

    pub(super) fn draw_lines(&mut self, p: &Painter, part: TextPart, lines: Vec<TextLine>, clip: RECT) {
        let range = self.byte_range(part);
        for line in lines {
            let hit = clip_rect(line.bounds, clip);
            if hit.left >= hit.right || hit.top >= hit.bottom || line.stops.is_empty() {
                continue;
            }
            if let Some(range) = &range
                && let Some((left, right)) = selected_extent(&line.stops, range.clone())
            {
                let fill = clip_rect(rc(left, hit.top, right, hit.bottom), hit);
                if fill.left < fill.right {
                    p.fill(fill, color(184, 217, 246));
                }
            }
            self.lines.push(VisibleLine { part, line, hit });
        }
    }

    fn range(&self) -> Option<(TextPosition, TextPosition)> {
        let (origin, extent) = self.origin.zip(self.extent)?;
        (origin != extent).then(|| (origin.min(extent), origin.max(extent)))
    }

    fn byte_range(&self, part: TextPart) -> Option<Range<usize>> {
        let (first, last) = self.range()?;
        if part < first.part || part > last.part {
            return None;
        }
        let start = if part == first.part { first.byte } else { 0 };
        let end = if part == last.part { last.byte } else { usize::MAX };
        Some(start..end)
    }

    pub(super) fn source_anchor(&self) -> Option<RECT> {
        self.lines.iter().rev().filter(|line| !line.part.translated).find_map(|line| {
            let range = self.byte_range(line.part)?;
            let (left, right) = selected_extent(&line.line.stops, range)?;
            let visible = clip_rect(rc(left, line.hit.top, right, line.hit.bottom), line.hit);
            (visible.left < visible.right).then_some(visible)
        })
    }

    fn hit(&self, point: POINT) -> Option<&VisibleLine> {
        self.lines.iter().find(|entry| contains(entry.hit, point))
    }

    fn nearest(&self, point: POINT) -> Option<&VisibleLine> {
        let distance = |entry: &VisibleLine| {
            (entry.hit.top - point.y).max(point.y - entry.hit.bottom.saturating_sub(1)).max(0)
        };
        self.lines.iter().min_by_key(|entry| distance(entry))
    }
}

impl VisibleLine {
    fn at(&self, x: i32) -> TextPosition {
        TextPosition { part: self.part, byte: nearest_byte(&self.line.stops, x) }
    }
}

impl View {
    pub(super) fn text_at(&self, point: POINT) -> bool {
        !self.pdf_view && self.selection.hit(point).is_some()
    }

    pub(super) fn begin_text_selection(&mut self, point: POINT) -> bool {
        if self.pdf_view || self.hit(point).is_some() {
            return false;
        }
        let Some(entry) = self.selection.hit(point) else { return false };
        let caret = entry.at(point.x);
        self.selection.origin = Some(caret);
        self.selection.extent = Some(caret);
        self.selection.drag = Some(point);
        true
    }

    pub(super) fn text_dragging(&self) -> bool {
        self.selection.drag.is_some()
    }

    pub(super) fn drag_text_selection(&mut self, point: POINT) -> bool {
        if !self.text_dragging() {
            return false;
        }
        self.selection.drag = Some(point);
        let Some(entry) = self.selection.nearest(point) else { return false };
        let target = Some(entry.at(point.x));
        let changed = target != self.selection.extent;
        self.selection.extent = target;
        changed
    }

    pub(super) fn finish_text_selection(&mut self, point: POINT) -> bool {
        if !self.text_dragging() {
            return false;
        }
        self.drag_text_selection(point);
        self.cancel_text_drag();
        true
    }

    pub(super) fn cancel_text_drag(&mut self) -> bool {
        self.selection.drag.take().is_some()
    }

    pub(super) fn clear_text_selection(&mut self) -> bool {
        let changed = self.selection.origin.take().is_some();
        self.selection.extent = None;
        self.selection.drag = None;
        changed
    }

    pub(super) fn scroll_text_selection(&mut self) -> bool {
        let Some((point, viewport)) = self.selection.drag.zip(self.selection.viewport) else { return false };
        let outside = if point.y < viewport.top {
            point.y - viewport.top
        } else if point.y >= viewport.bottom {
            point.y - viewport.bottom + 1
        } else {
            return false;
        };
        let step = outside.signum() * (outside.abs() / 3).clamp(self.s(8), self.s(64));
        let before = self.scroll;
        let changed = self.drag_text_selection(point);
        self.scroll(self.scroll.saturating_add(step));
        changed || self.scroll != before
    }

    pub(super) fn select_all_text(&mut self) -> bool {
        if self.pdf_view {
            return false;
        }
        let mut text = (0..self.rows.len()).flat_map(text_parts)
            .filter_map(|part| self.text_for_part(part).filter(|text| !text.is_empty()).map(|text| (part, text.len())));
        let Some((first, first_len)) = text.next() else { return false };
        let (last, last_len) = text.next_back().unwrap_or((first, first_len));
        self.selection.origin = Some(TextPosition { part: first, byte: 0 });
        self.selection.extent = Some(TextPosition { part: last, byte: last_len });
        self.selection.drag = None;
        true
    }

    pub(super) fn selected_text(&self) -> Option<String> {
        let (first, last) = self.selection.range()?;
        let pieces: Vec<_> = (first.part.row..=last.part.row).flat_map(text_parts).filter_map(|part| {
            let text = self.text_for_part(part)?;
            let range = self.selection.byte_range(part)?;
            let selected = text.get(range.start..range.end.min(text.len()))?;
            (!selected.is_empty()).then_some(selected)
        }).collect();
        (!pieces.is_empty()).then(|| pieces.join("\r\n\r\n"))
    }

    pub(super) fn selected_text_at(&self, point: POINT) -> Option<String> {
        let entry = self.selection.hit(point)?;
        let range = self.selection.byte_range(entry.part)?;
        let (left, right) = selected_extent(&entry.line.stops, range)?;
        (left..right).contains(&point.x).then(|| self.selected_text()).flatten()
    }

    pub(super) fn selected_source(&self) -> Option<(usize, String)> {
        let (first, last) = self.selection.range()?;
        if first.part.translated || last.part.translated {
            return None;
        }
        let document = self.reader.document.as_ref()?;
        collect_source_selection(first.part.row..=last.part.row, |row| {
            let part = TextPart { row, translated: false };
            let block = self.rows.get(row)?.content.original_block(document)?;
            let text = self.text_for_part(part)?;
            let range = self.selection.byte_range(part)?;
            Some((block, text.get(range.start..range.end.min(text.len()))?))
        })
    }

    fn text_for_part(&self, part: TextPart) -> Option<&str> {
        let document = self.reader.document.as_ref()?;
        let row = self.rows.get(part.row)?;
        if part.translated {
            let (index, selected, text, _) =
                row_translation(&self.reader, document, row.content, self.reading_mode)?;
            (selected || self.reader.translations[index].is_some()).then_some(text)
        } else {
            row.original_layout.as_ref()?;
            row.content.original_text(document)
        }
    }
}

fn collect_source_selection<'a>(
    rows: impl IntoIterator<Item = usize>, mut source: impl FnMut(usize) -> Option<(usize, &'a str)>,
) -> Option<(usize, String)> {
    let mut anchor = None;
    let mut pieces = Vec::new();
    for (index, text) in rows.into_iter().filter_map(&mut source) {
        let text = text.trim();
        if !text.is_empty() {
            anchor = Some(index);
            pieces.push(text);
        }
    }
    Some((anchor?, pieces.join("\n\n")))
}

fn text_parts(row: usize) -> [TextPart; 2] {
    [TextPart { row, translated: false }, TextPart { row, translated: true }]
}

fn nearest_byte(stops: &[(i32, usize)], x: i32) -> usize {
    let i = stops.partition_point(|&(stop, _)| stop < x);
    match (i.checked_sub(1).and_then(|left| stops.get(left)), stops.get(i)) {
        (Some(&(left_x, left)), Some(&(right_x, right))) => {
            if x - left_x < right_x - x { left } else { right }
        }
        (Some(&(_, byte)), None) | (None, Some(&(_, byte))) => byte,
        (None, None) => 0,
    }
}

fn selected_extent(stops: &[(i32, usize)], range: Range<usize>) -> Option<(i32, i32)> {
    let start = range.start.max(stops.first()?.1);
    let end = range.end.min(stops.last()?.1);
    if start >= end {
        return None;
    }
    let first = stops.partition_point(|&(_, byte)| byte <= start).saturating_sub(1);
    let last = stops.partition_point(|&(_, byte)| byte < end);
    Some((stops[first].0, stops.get(last)?.0))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn translation_uses_only_nonempty_selected_source_spans_and_anchors_at_last_block() {
        let spans = [Some((4, "  first 页尾")), None, Some((6, " ")), Some((7, "页首 end   "))];
        assert_eq!(collect_source_selection(0..spans.len(), |row| spans[row]),
            Some((7, "first 页尾\n\n页首 end".into())));
        assert_eq!(collect_source_selection(0..1, |_| Some((3, "\t "))), None);
    }

    #[test]
    fn maps_multibyte_selection_and_whole_formula_hits() {
        let stops = [(10, 0), (20, 3), (48, 11), (62, 14)];
        assert_eq!(nearest_byte(&stops, 14), 0);
        assert_eq!(nearest_byte(&stops, 25), 3);
        assert_eq!(nearest_byte(&stops, 45), 11);
        assert_eq!(selected_extent(&stops, 3..11), Some((20, 48)));
        assert_eq!(selected_extent(&stops, 11..usize::MAX), Some((48, 62)));
        assert_eq!(selected_extent(&stops, 14..17), None);
    }
}

"""Lightweight GitHub-Flavored Markdown block parser for rich Tkinter chat bubbles."""
from __future__ import annotations

from dataclasses import dataclass, field
import re


@dataclass
class MdBlock:
    kind: str  # heading | hr | code | math | table | quote | list_item | paragraph
    text: str = ""
    level: int = 0  # heading 1..6, or list nesting depth 0..3
    lang: str = ""  # fenced code language
    ordered: bool = False  # list_item ordered vs unordered
    marker: str = ""  # bullet/number marker or task checkbox
    checked: bool | None = None  # task list checkbox state
    headers: list[str] = field(default_factory=list)
    alignments: list[str] = field(default_factory=list)  # left | center | right
    rows: list[list[str]] = field(default_factory=list)


_FENCE_OPEN_RE = re.compile(r"^([ \t]*)(`{3,}|~{3,})(.*)$")
_MATH_DOLLAR_OPEN_RE = re.compile(r"^[ \t]*\$\$(.*)$")
_MATH_BRACKET_OPEN_RE = re.compile(r"^[ \t]*\\\[(.*)$")
_HEADING_RE = re.compile(r"^[ \t]{0,3}(#{1,6})[ \t]+(.+?)(?:[ \t]+#+[ \t]*)?$")
_HR_RE = re.compile(r"^[ \t]{0,3}(?:(?:\*[ \t]*){3,}|(?:-[ \t]*){3,}|(?:_[ \t]*){3,})$")
_QUOTE_RE = re.compile(r"^[ \t]{0,3}>[ \t]?(.*)$")
_UL_RE = re.compile(r"^([ \t]*)[-*+][ \t]+(.*)$")
_OL_RE = re.compile(r"^([ \t]*)(\d{1,3})[.)][ \t]+(.*)$")
_TASK_RE = re.compile(r"^\[([ xX])\][ \t]+(.*)$")
_TABLE_SEP_CELL_RE = re.compile(r"^:?-{2,}:?$")


def _split_table_row(line: str) -> list[str]:
    """Split a Markdown pipe-table row into cell strings while respecting escaped pipes."""
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|") and not s.endswith(r"\|"):
        s = s[:-1]
    cells: list[str] = []
    buf: list[str] = []
    in_code = False
    i = 0
    while i < len(s):
        ch = s[i]
        if ch == "\\" and i + 1 < len(s) and s[i + 1] == "|":
            buf.append("|")
            i += 2
            continue
        if ch == "`":
            in_code = not in_code
            buf.append(ch)
            i += 1
            continue
        if ch == "|" and not in_code:
            cells.append("".join(buf).strip())
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    cells.append("".join(buf).strip())
    return cells


def _parse_table_separator(line: str) -> list[str] | None:
    """Return column alignments if `line` is a valid GFM table delimiter row, else None."""
    if "|" not in line or "-" not in line:
        return None
    cells = _split_table_row(line)
    if not cells or all(not c for c in cells):
        return None
    aligns: list[str] = []
    for c in cells:
        tok = c.strip()
        if not _TABLE_SEP_CELL_RE.match(tok):
            return None
        left_c = tok.startswith(":")
        right_c = tok.endswith(":")
        if left_c and right_c:
            aligns.append("center")
        elif right_c:
            aligns.append("right")
        else:
            aligns.append("left")
    return aligns


def _is_table_start(lines: list[str], idx: int) -> list[str] | None:
    if idx + 1 >= len(lines):
        return None
    hdr = lines[idx]
    if "|" not in hdr:
        return None
    aligns = _parse_table_separator(lines[idx + 1])
    if not aligns:
        return None
    hdr_cells = _split_table_row(hdr)
    if len(hdr_cells) < 2 and len(aligns) < 2:
        return None
    return aligns


def _is_block_boundary(lines: list[str], idx: int) -> bool:
    line = lines[idx]
    if not line.strip():
        return True
    if _FENCE_OPEN_RE.match(line):
        return True
    if _MATH_DOLLAR_OPEN_RE.match(line) or _MATH_BRACKET_OPEN_RE.match(line):
        return True
    if _HEADING_RE.match(line):
        return True
    if _HR_RE.match(line):
        return True
    if _QUOTE_RE.match(line):
        return True
    if _UL_RE.match(line) or _OL_RE.match(line):
        return True
    if _is_table_start(lines, idx) is not None:
        return True
    return False


def _dedent_lines(code_lines: list[str], hint_indent: int = 0) -> str:
    non_empty = [ln for ln in code_lines if ln.strip()]
    if not non_empty:
        return ""
    min_ind = min(len(ln) - len(ln.lstrip(" ")) for ln in non_empty)
    cut = min_ind if min_ind > 0 else hint_indent
    if cut <= 0:
        return "\n".join(code_lines)
    out = []
    for ln in code_lines:
        if len(ln) >= cut and ln[:cut].isspace():
            out.append(ln[cut:])
        else:
            out.append(ln.lstrip(" ") if not ln.strip() else ln)
    return "\n".join(out)


def parse_markdown_blocks(raw: str) -> list[MdBlock]:
    """Parse raw Markdown string into structured blocks (headings, tables, code, lists, quotes, hrs, paragraphs)."""
    text = (raw or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    n = len(lines)
    blocks: list[MdBlock] = []
    i = 0

    while i < n:
        line = lines[i]
        if not line.strip():
            i += 1
            continue

        # 1. Fenced code block (including indented code blocks inside lists)
        fm = _FENCE_OPEN_RE.match(line)
        if fm:
            indent_str, fence, rest = fm.group(1), fm.group(2), fm.group(3).strip()
            fence_char = fence[0]
            fence_len = len(fence)
            lang = rest.split()[0] if rest else ""
            code_lines: list[str] = []
            i += 1
            close_re = re.compile(rf"^[ \t]*{re.escape(fence_char)}{{{fence_len},}}[ \t]*$")
            while i < n and not close_re.match(lines[i]):
                code_lines.append(lines[i])
                i += 1
            if i < n:
                i += 1  # consume closing fence
            body = _dedent_lines(code_lines, len(indent_str.expandtabs(4)))
            blocks.append(MdBlock(kind="code", text=body, lang=lang))
            continue

        # 1b. Display LaTeX math block: $$...$$ or \[...\]
        mdm = _MATH_DOLLAR_OPEN_RE.match(line)
        if mdm:
            rest = mdm.group(1).strip()
            if rest.endswith("$$") and len(rest) >= 2:
                expr = rest[:-2].strip()
                if expr:
                    blocks.append(MdBlock(kind="math", text=expr))
                    i += 1
                    continue
            else:
                math_lines: list[str] = [rest] if rest else []
                j = i + 1
                closed = False
                while j < n:
                    s_ln = lines[j].strip()
                    if s_ln == "$$":
                        closed = True
                        j += 1
                        break
                    if s_ln.endswith("$$"):
                        prefix = s_ln[:-2].strip()
                        if prefix:
                            math_lines.append(prefix)
                        closed = True
                        j += 1
                        break
                    math_lines.append(lines[j])
                    j += 1
                if closed and any(ln.strip() for ln in math_lines):
                    blocks.append(MdBlock(kind="math", text="\n".join(math_lines).strip()))
                    i = j
                    continue

        mbm = _MATH_BRACKET_OPEN_RE.match(line)
        if mbm:
            rest = mbm.group(1).strip()
            if rest.endswith(r"\]") and len(rest) >= 2:
                expr = rest[:-2].strip()
                if expr:
                    blocks.append(MdBlock(kind="math", text=expr))
                    i += 1
                    continue
            else:
                math_lines = [rest] if rest else []
                j = i + 1
                closed = False
                while j < n:
                    s_ln = lines[j].strip()
                    if s_ln == r"\]":
                        closed = True
                        j += 1
                        break
                    if s_ln.endswith(r"\]"):
                        prefix = s_ln[:-2].strip()
                        if prefix:
                            math_lines.append(prefix)
                        closed = True
                        j += 1
                        break
                    math_lines.append(lines[j])
                    j += 1
                if closed and any(ln.strip() for ln in math_lines):
                    blocks.append(MdBlock(kind="math", text="\n".join(math_lines).strip()))
                    i = j
                    continue

        # 2. Horizontal rule (check before list item so `---` isn't misparsed)
        if _HR_RE.match(line):
            blocks.append(MdBlock(kind="hr"))
            i += 1
            continue

        # 3. ATX Heading
        hm = _HEADING_RE.match(line)
        if hm:
            level = len(hm.group(1))
            blocks.append(MdBlock(kind="heading", level=level, text=hm.group(2).strip()))
            i += 1
            continue

        # 4. GFM Pipe Table
        aligns = _is_table_start(lines, i)
        if aligns is not None:
            headers = _split_table_row(lines[i])
            col_count = max(len(headers), len(aligns))
            headers = headers + [""] * (col_count - len(headers))
            aligns = aligns + ["left"] * (col_count - len(aligns))
            rows: list[list[str]] = []
            i += 2
            while i < n:
                rline = lines[i]
                if not rline.strip() or "|" not in rline:
                    break
                if _FENCE_OPEN_RE.match(rline) or _HEADING_RE.match(rline):
                    break
                cells = _split_table_row(rline)
                if len(cells) < col_count:
                    cells.extend([""] * (col_count - len(cells)))
                elif len(cells) > col_count:
                    cells = cells[:col_count]
                rows.append(cells)
                i += 1
            blocks.append(MdBlock(kind="table", headers=headers, alignments=aligns, rows=rows))
            continue

        # 5. Blockquote (merge contiguous `>` lines)
        qm = _QUOTE_RE.match(line)
        if qm:
            q_lines = [qm.group(1)]
            i += 1
            while i < n:
                qm2 = _QUOTE_RE.match(lines[i])
                if not qm2:
                    break
                q_lines.append(qm2.group(1))
                i += 1
            blocks.append(MdBlock(kind="quote", text="\n".join(q_lines).strip()))
            continue

        # 6. Unordered list item (with optional task checkbox)
        um = _UL_RE.match(line)
        if um:
            indent_n = len(um.group(1).expandtabs(2))
            level = min(3, indent_n // 2)
            body = um.group(2).strip()
            checked: bool | None = None
            tm = _TASK_RE.match(body)
            if tm:
                checked = tm.group(1).lower() == "x"
                body = tm.group(2).strip()
            # Join indented soft-continuation lines that are not new blocks
            i += 1
            while i < n and lines[i].strip() and lines[i].startswith((" ", "\t")) and not _is_block_boundary(lines, i):
                body += "\n" + lines[i].strip()
                i += 1
            blocks.append(MdBlock(kind="list_item", level=level, ordered=False, text=body, checked=checked))
            continue

        # 7. Ordered list item
        om = _OL_RE.match(line)
        if om:
            indent_n = len(om.group(1).expandtabs(2))
            level = min(3, indent_n // 2)
            num_marker = f"{om.group(2)}."
            body = om.group(3).strip()
            i += 1
            while i < n and lines[i].strip() and lines[i].startswith((" ", "\t")) and not _is_block_boundary(lines, i):
                body += "\n" + lines[i].strip()
                i += 1
            blocks.append(MdBlock(kind="list_item", level=level, ordered=True, marker=num_marker, text=body))
            continue

        # 8. Regular paragraph (merge consecutive non-boundary lines)
        para_lines = [line]
        i += 1
        while i < n and not _is_block_boundary(lines, i):
            para_lines.append(lines[i])
            i += 1
        blocks.append(MdBlock(kind="paragraph", text="\n".join(para_lines)))

    return blocks

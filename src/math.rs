//! Pure-Rust 2D TeX math layout & HiDPI renderer using system fonts + tiny-skia.
//! Supports display ($$...$$, \[...\]) and inline ($...$, \(...\)) math, stacked fractions,
//! square roots with overbars, simultaneous sub/superscripts, accents, 120+ symbols, CJK text,
//! and multi-line/matrix/cases environments.
use anyhow::{Result, ensure};
use regex::Regex;
use serde_json::{Value as V, json};
use sha2::{Digest, Sha256};
use std::{fs, path::Path, sync::OnceLock};
use tiny_skia::*;
use ttf_parser::{Face, OutlineBuilder};

static MATH_FONT: OnceLock<Option<Vec<u8>>> = OnceLock::new();

fn load_math_font() -> Option<&'static [u8]> {
    MATH_FONT
        .get_or_init(|| {
            [
                "C:/Windows/Fonts/cambria.ttc",
                "C:/Windows/Fonts/times.ttf",
                "/System/Library/Fonts/Supplemental/Times New Roman.ttf",
                "/usr/share/fonts/truetype/dejavu/DejaVuSerif.ttf",
            ]
            .iter()
            .find_map(|f| fs::read(f).ok())
        })
        .as_deref()
}

/// Load CJK fallback font strictly on demand (never retained in static RAM so tray memory stays ~16 MiB).
fn load_cjk_font_temp(expr: &str) -> Option<Vec<u8>> {
    if !expr.chars().any(|c| c as u32 >= 0x2E80) {
        return None;
    }
    [
        "C:/Windows/Fonts/msyh.ttc",
        "C:/Windows/Fonts/simsun.ttc",
        "C:/Windows/Fonts/msyh.ttf",
        "/System/Library/Fonts/PingFang.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    ]
    .iter()
    .find_map(|f| fs::read(f).ok())
}

fn read_png_logical_size(path: &Path, ss: f32) -> Option<(f32, f32)> {
    let mut head = [0u8; 24];
    let mut f = fs::File::open(path).ok()?;
    std::io::Read::read_exact(&mut f, &mut head).ok()?;
    if &head[0..8] != b"\x89PNG\r\n\x1a\n" {
        return None;
    }
    let w = u32::from_be_bytes([head[16], head[17], head[18], head[19]]) as f32;
    let h = u32::from_be_bytes([head[20], head[21], head[22], head[23]]) as f32;
    if w > 0. && h > 0. {
        Some((w / ss, h / ss))
    } else {
        None
    }
}

fn to_sup_char(c: char) -> Option<char> {
    Some(match c {
        '0' => '⁰', '1' => '¹', '2' => '²', '3' => '³', '4' => '⁴',
        '5' => '⁵', '6' => '⁶', '7' => '⁷', '8' => '⁸', '9' => '⁹',
        '+' => '⁺', '-' => '⁻', '=' => '⁼', '(' => '⁽', ')' => '⁾',
        'n' => 'ⁿ', 'i' => 'ⁱ',
        _ => return None,
    })
}

fn to_sub_char(c: char) -> Option<char> {
    Some(match c {
        '0' => '₀', '1' => '₁', '2' => '₂', '3' => '₃', '4' => '₄',
        '5' => '₅', '6' => '₆', '7' => '₇', '8' => '₈', '9' => '₉',
        '+' => '₊', '-' => '₋', '=' => '₌', '(' => '₍', ')' => '₎',
        'a' => 'ₐ', 'e' => 'ₑ', 'h' => 'ₕ', 'i' => 'ᵢ', 'j' => 'ⱼ',
        'k' => 'ₖ', 'l' => 'ₗ', 'm' => 'ₘ', 'n' => 'ₙ', 'o' => 'ₒ',
        'p' => 'ₚ', 'r' => 'ᵣ', 's' => 'ₛ', 't' => 'ₜ', 'u' => 'ᵤ',
        'v' => 'ᵥ', 'x' => 'ₓ',
        _ => return None,
    })
}

/// Convert simple 1D inline math (e.g. `D = 1.2\,\text{m}`, `g = 9.81\,\text{m/s}^2`, `\Delta H`)
/// into crisp Unicode inline text so it flows naturally inside paragraphs without line breaks.
/// Returns `None` for genuine 2D expressions (`\frac`, `\sqrt`, `\sum`, `\begin`, complex scripts).
fn simple_inline_to_unicode(expr: &str) -> Option<String> {
    for kw in [
        "\\frac", "\\dfrac", "\\tfrac", "\\cfrac", "\\binom", "\\sqrt", "\\begin", "\\sum",
        "\\prod", "\\int", "\\oint", "\\lim", "\\hat", "\\bar", "\\overline", "\\underline",
        "\\vec", "\\tilde", "\\dot", "\\ddot", "\\left", "\\right", "\\over", "\\choose",
    ] {
        if expr.contains(kw) {
            return None;
        }
    }
    let mut p = Parser::new(expr.trim());
    let mut out = String::new();
    while p.pos < p.src.len() {
        let ch = p.peek()?;
        if ch.is_whitespace() {
            p.pos += ch.len_utf8();
            if !out.ends_with(' ') && !out.is_empty() {
                out.push(' ');
            }
            continue;
        }
        if ch == '\\' {
            p.pos += 1;
            let cmd = p.read_command();
            match cmd.as_str() {
                "," | ":" | ";" | " " => {
                    if !out.ends_with(' ') {
                        out.push(' ');
                    }
                }
                "!" => {}
                "quad" | "qquad" => out.push_str("  "),
                "text" | "textrm" | "mbox" | "mathrm" | "operatorname" => {
                    out.push_str(&p.read_raw_group());
                }
                _ if is_named_func(&cmd) => out.push_str(&cmd),
                _ => {
                    let (sym, lim) = symbol_map(&cmd)?;
                    if lim {
                        return None;
                    }
                    out.push_str(sym);
                }
            }
            continue;
        }
        if ch == '^' || ch == '_' {
            p.pos += 1;
            let is_sup = ch == '^';
            let raw = p.read_raw_group();
            if raw.is_empty() || raw.contains('\\') || raw.contains('^') || raw.contains('_') {
                return None;
            }
            for sc in raw.chars() {
                let mapped = if is_sup { to_sup_char(sc) } else { to_sub_char(sc) }?;
                out.push(mapped);
            }
            continue;
        }
        if ch == '{' || ch == '}' {
            p.pos += 1;
            continue;
        }
        p.pos += ch.len_utf8();
        out.push(if ch == '-' { '−' } else { ch });
    }
    let clean = out.trim().to_owned();
    if clean.is_empty() { None } else { Some(clean) }
}

/// Currency guard matching legacy `looks_like_inline_math`.
pub fn looks_like_inline_math(expr: &str) -> bool {
    let s = expr.trim();
    if s.is_empty() || s.len() > 260 || s.contains('\n') {
        return false;
    }
    if s.chars().all(|c| c.is_ascii_digit() || ".,%+- ".contains(c)) {
        return false;
    }
    if s.starts_with(char::is_numeric)
        && s.ends_with(|c: char| c.is_ascii_alphabetic())
        && !s.contains('\\')
        && !s.contains('^')
        && !s.contains('_')
        && !s.contains('=')
    {
        return false;
    }
    s.contains('\\')
        || s.contains('^')
        || s.contains('_')
        || s.contains('=')
        || s.contains('+')
        || s.contains('-')
        || s.contains('*')
        || s.contains('/')
        || s.contains('<')
        || s.contains('>')
        || s.chars().count() <= 3 && s.chars().all(|c| c.is_ascii_alphabetic())
}

/// Split markdown text into alternating text/math segments (display & inline),
/// safely skipping fenced code blocks and inline code spans.
pub fn parts(text: &str) -> Vec<V> {
    if !text.contains('$') && !text.contains("\\[") && !text.contains("\\(") {
        return vec![];
    }
    static CODE_OR_MATH: OnceLock<Regex> = OnceLock::new();
    let re = CODE_OR_MATH.get_or_init(|| {
        Regex::new(concat!(
            r"(?ms)(^ *```.*?^ *```|^ *~~~.*?^ *~~~|`[^`\n]+`)",
            r"|(\$\$(.+?)\$\$)",
            r"|(\\\[(.+?)\\\])",
            r"|(\\\((.+?)\\\))",
            r"|((?:^|[^\\$])\$([^\s$\n](?:[^$\n]*?[^\s$\n])?)\$(?:[^$]|$))"
        ))
        .unwrap()
    });
    // Better byte-level scanner so inline `$...$` boundaries are exact without consuming adjacent chars.
    let bytes = text.as_bytes();
    let n = bytes.len();
    let mut i = 0;
    let mut last_emit = 0;
    let mut out: Vec<V> = Vec::new();
    let mut has_math = false;

    while i < n {
        // 1. Fenced code block at start of line
        let at_line_start = i == 0 || bytes[i - 1] == b'\n';
        if at_line_start {
            let mut j = i;
            while j < n && bytes[j] == b' ' {
                j += 1;
            }
            if j + 3 <= n && (&bytes[j..j + 3] == b"```" || &bytes[j..j + 3] == b"~~~") {
                let fence = &bytes[j..j + 3];
                if let Some(nl) = text[j + 3..].find('\n') {
                    let mut k = j + 3 + nl + 1;
                    while k < n {
                        let line_end = text[k..].find('\n').map(|p| k + p).unwrap_or(n);
                        let trimmed = text[k..line_end].trim_start();
                        if trimmed.as_bytes().starts_with(fence) {
                            k = (line_end + 1).min(n);
                            break;
                        }
                        k = (line_end + 1).min(n);
                    }
                    i = k;
                    continue;
                }
            }
        }
        // 2. Inline code span
        if bytes[i] == b'`' {
            let mut ticks = 0;
            while i + ticks < n && bytes[i + ticks] == b'`' {
                ticks += 1;
            }
            let needle = "`".repeat(ticks);
            if let Some(end) = text[i + ticks..].find(&needle) {
                i = i + ticks + end + ticks;
                continue;
            }
            i += ticks;
            continue;
        }
        // 3. Escaped character
        if bytes[i] == b'\\' && i + 1 < n {
            if bytes[i + 1] == b'[' {
                if let Some(end) = text[i + 2..].find("\\]") {
                    let expr = text[i + 2..i + 2 + end].trim();
                    if !expr.is_empty() {
                        if last_emit < i {
                            let seg = text[last_emit..i].trim_end_matches('\r');
                            if !seg.trim().is_empty() {
                                out.push(json!({"text": seg}));
                            }
                        }
                        out.push(json!({"text": &text[i..i + 2 + end + 2], "math": expr, "display": true}));
                        has_math = true;
                        i = i + 2 + end + 2;
                        last_emit = i;
                        continue;
                    }
                }
            } else if bytes[i + 1] == b'(' {
                if let Some(end) = text[i + 2..].find("\\)") {
                    let expr = text[i + 2..i + 2 + end].trim();
                    if looks_like_inline_math(expr) {
                        if last_emit < i {
                            let seg = &text[last_emit..i];
                            if !seg.is_empty() {
                                out.push(json!({"text": seg}));
                            }
                        }
                        out.push(json!({"text": &text[i..i + 2 + end + 2], "math": expr, "display": false}));
                        has_math = true;
                        i = i + 2 + end + 2;
                        last_emit = i;
                        continue;
                    }
                }
            }
            i += 2;
            continue;
        }
        // 4. Display $$...$$
        if bytes[i] == b'$' && i + 1 < n && bytes[i + 1] == b'$' {
            if let Some(end) = text[i + 2..].find("$$") {
                let expr = text[i + 2..i + 2 + end].trim();
                if !expr.is_empty() {
                    if last_emit < i {
                        let seg = text[last_emit..i].trim_end_matches('\r');
                        if !seg.trim().is_empty() {
                            out.push(json!({"text": seg}));
                        }
                    }
                    out.push(json!({"text": &text[i..i + 2 + end + 2], "math": expr, "display": true}));
                    has_math = true;
                    i = i + 2 + end + 2;
                    last_emit = i;
                    continue;
                }
            }
            i += 2;
            continue;
        }
        // 5. Inline $...$
        if bytes[i] == b'$' && (i == 0 || bytes[i - 1] != b'\\') {
            let mut j = i + 1;
            let mut found = None;
            while j < n {
                if bytes[j] == b'\n' {
                    break;
                }
                if bytes[j] == b'\\' {
                    j += 2;
                    continue;
                }
                if bytes[j] == b'$' {
                    if j + 1 < n && bytes[j + 1] == b'$' {
                        break;
                    }
                    found = Some(j);
                    break;
                }
                j += 1;
            }
            if let Some(end_idx) = found {
                let raw_inner = &text[i + 1..end_idx];
                if !raw_inner.is_empty()
                    && !raw_inner.starts_with(' ')
                    && !raw_inner.ends_with(' ')
                    && looks_like_inline_math(raw_inner)
                {
                    if last_emit < i {
                        let seg = &text[last_emit..i];
                        if !seg.is_empty() {
                            out.push(json!({"text": seg}));
                        }
                    }
                    out.push(json!({"text": &text[i..=end_idx], "math": raw_inner.trim(), "display": false}));
                    has_math = true;
                    i = end_idx + 1;
                    last_emit = i;
                    continue;
                }
            }
        }
        // Advance one UTF-8 char
        let ch_len = text[i..].chars().next().map(|c| c.len_utf8()).unwrap_or(1);
        i += ch_len;
    }
    let _ = re;
    if !has_math {
        return vec![];
    }
    if last_emit < n {
        let seg = &text[last_emit..];
        if !seg.trim().is_empty() {
            out.push(json!({"text": seg}));
        }
    }
    // Convert simple 1D inline math to inline Unicode & preserve its raw LaTeX (`inline_unicode`)
    // so simple variables/units flow cleanly inline AND still copy as native Word MathML equations!
    let mut coalesced: Vec<V> = Vec::with_capacity(out.len());
    for item in out {
        let is_simple_inline = item["display"] == false
            && item["math"]
                .as_str()
                .and_then(simple_inline_to_unicode)
                .is_some();
        if is_simple_inline {
            let expr = item["math"].as_str().unwrap();
            let uni = simple_inline_to_unicode(expr).unwrap();
            coalesced.push(json!({
                "text": uni,
                "math": expr,
                "display": false,
                "inline_unicode": true,
            }));
        } else if item["math"].is_null() {
            if let Some(prev) = coalesced.last_mut()
                && prev["math"].is_null()
                && let Some(prev_s) = prev["text"].as_str()
                && let Some(cur_s) = item["text"].as_str()
            {
                prev["text"] = json!(format!("{prev_s}{cur_s}"));
                continue;
            }
            coalesced.push(item);
        } else {
            coalesced.push(item);
        }
    }
    coalesced
}

// =========================================================================
// Recursive TeX AST & 2D Box Layout Engine
// =========================================================================

#[derive(Debug, Clone)]
enum Node {
    Row(Vec<Node>),
    Sym(String, StyleKind),
    Space(f32),
    Frac {
        num: Box<Node>,
        den: Box<Node>,
        bar: bool,
    },
    Sqrt {
        index: Option<Box<Node>>,
        body: Box<Node>,
    },
    Script {
        base: Box<Node>,
        sub: Option<Box<Node>>,
        sup: Option<Box<Node>>,
        limits: bool,
    },
    Accent {
        kind: String,
        body: Box<Node>,
    },
    Delim {
        left: String,
        right: String,
        body: Box<Node>,
    },
    Grid {
        rows: Vec<Vec<Node>>,
        left: String,
        right: String,
        align_left: bool,
    },
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum StyleKind {
    Math,
    Roman,
    Bold,
}

fn symbol_map(cmd: &str) -> Option<(&'static str, bool)> {
    // Returns (unicode_str, is_big_operator_with_limits)
    let r = match cmd {
        // Lowercase Greek
        "alpha" => ("α", false),
        "beta" => ("β", false),
        "gamma" => ("γ", false),
        "delta" => ("δ", false),
        "epsilon" | "varepsilon" => ("ε", false),
        "zeta" => ("ζ", false),
        "eta" => ("η", false),
        "theta" | "vartheta" => ("θ", false),
        "iota" => ("ι", false),
        "kappa" => ("κ", false),
        "lambda" => ("λ", false),
        "mu" => ("μ", false),
        "nu" => ("ν", false),
        "xi" => ("ξ", false),
        "pi" | "varpi" => ("π", false),
        "rho" | "varrho" => ("ρ", false),
        "sigma" | "varsigma" => ("σ", false),
        "tau" => ("τ", false),
        "upsilon" => ("υ", false),
        "phi" | "varphi" => ("φ", false),
        "chi" => ("χ", false),
        "psi" => ("ψ", false),
        "omega" => ("ω", false),
        // Uppercase Greek
        "Gamma" => ("Γ", false),
        "Delta" => ("Δ", false),
        "Theta" => ("Θ", false),
        "Lambda" => ("Λ", false),
        "Xi" => ("Ξ", false),
        "Pi" => ("Π", false),
        "Sigma" => ("Σ", false),
        "Upsilon" => ("Υ", false),
        "Phi" => ("Φ", false),
        "Psi" => ("Ψ", false),
        "Omega" => ("Ω", false),
        // Big operators
        "sum" => ("∑", true),
        "prod" => ("∏", true),
        "coprod" => ("∐", true),
        "int" => ("∫", false),
        "iint" => ("∬", false),
        "iiint" => ("∭", false),
        "oint" => ("∮", false),
        "bigcup" => ("⋃", true),
        "bigcap" => ("⋂", true),
        "bigoplus" => ("⨁", true),
        "bigotimes" => ("⨂", true),
        // Binary & relation operators
        "pm" => ("±", false),
        "mp" => ("∓", false),
        "times" => ("×", false),
        "div" => ("÷", false),
        "cdot" | "cdotp" | "centerdot" => ("·", false),
        "circ" => ("∘", false),
        "bullet" => ("•", false),
        "star" | "ast" => ("∗", false),
        "oplus" => ("⊕", false),
        "otimes" => ("⊗", false),
        "odot" => ("⊙", false),
        "leq" | "le" | "leqslant" => ("≤", false),
        "geq" | "ge" | "geqslant" => ("≥", false),
        "neq" | "ne" => ("≠", false),
        "ll" => ("≪", false),
        "gg" => ("≫", false),
        "approx" => ("≈", false),
        "equiv" => ("≡", false),
        "sim" => ("∼", false),
        "simeq" => ("≃", false),
        "cong" => ("≅", false),
        "propto" => ("∝", false),
        "perp" => ("⊥", false),
        "parallel" => ("∥", false),
        "mid" => ("∣", false),
        // Sets & logic
        "in" => ("∈", false),
        "notin" => ("∉", false),
        "ni" => ("∋", false),
        "subset" => ("⊂", false),
        "supset" => ("⊃", false),
        "subseteq" => ("⊆", false),
        "supseteq" => ("⊇", false),
        "cup" => ("∪", false),
        "cap" => ("∩", false),
        "setminus" => ("∖", false),
        "emptyset" | "varnothing" => ("∅", false),
        "forall" => ("∀", false),
        "exists" => ("∃", false),
        "neg" | "lnot" => ("¬", false),
        "wedge" | "land" => ("∧", false),
        "vee" | "lor" => ("∨", false),
        "top" => ("⊤", false),
        "bot" => ("⊥", false),
        "vdash" => ("⊢", false),
        "models" => ("⊨", false),
        // Arrows
        "to" | "rightarrow" => ("→", false),
        "leftarrow" | "gets" => ("←", false),
        "leftrightarrow" => ("↔", false),
        "Rightarrow" | "implies" => ("⇒", false),
        "Leftarrow" | "impliedby" => ("⇐", false),
        "Leftrightarrow" | "iff" => ("⇔", false),
        "mapsto" => ("↦", false),
        "uparrow" => ("↑", false),
        "downarrow" => ("↓", false),
        "longrightarrow" => ("⟶", false),
        "Longrightarrow" => ("⟹", false),
        // Calculus, geometry & misc
        "partial" => ("∂", false),
        "nabla" => ("∇", false),
        "infty" => ("∞", false),
        "hbar" => ("ℏ", false),
        "ell" => ("ℓ", false),
        "Re" => ("ℜ", false),
        "Im" => ("ℑ", false),
        "aleph" => ("ℵ", false),
        "prime" => ("′", false),
        "degree" => ("°", false),
        "angle" => ("∠", false),
        "triangle" => ("△", false),
        "square" => ("□", false),
        "cdots" | "dots" => ("⋯", false),
        "ldots" => ("…", false),
        "vdots" => ("⋮", false),
        "ddots" => ("⋱", false),
        "therefore" => ("∴", false),
        "because" => ("∵", false),
        "langle" => ("⟨", false),
        "rangle" => ("⟩", false),
        "lfloor" => ("⌊", false),
        "rfloor" => ("⌋", false),
        "lceil" => ("⌈", false),
        "rceil" => ("⌉", false),
        "{" => ("{", false),
        "}" => ("}", false),
        "|" | "Vert" => ("‖", false),
        "%" => ("%", false),
        "_" => ("_", false),
        "&" => ("&", false),
        "#" => ("#", false),
        "$" => ("$", false),
        _ => return None,
    };
    Some(r)
}

fn is_named_func(cmd: &str) -> bool {
    matches!(
        cmd,
        "sin"
            | "cos"
            | "tan"
            | "cot"
            | "sec"
            | "csc"
            | "arcsin"
            | "arccos"
            | "arctan"
            | "sinh"
            | "cosh"
            | "tanh"
            | "log"
            | "ln"
            | "lg"
            | "exp"
            | "lim"
            | "limsup"
            | "liminf"
            | "max"
            | "min"
            | "sup"
            | "inf"
            | "arg"
            | "det"
            | "dim"
            | "gcd"
            | "hom"
            | "ker"
            | "deg"
            | "Pr"
            | "mod"
            | "sgn"
            | "rank"
            | "tr"
            | "diag"
            | "Var"
            | "Cov"
    )
}

struct Parser<'a> {
    src: &'a str,
    pos: usize,
    style: StyleKind,
}

impl<'a> Parser<'a> {
    fn new(src: &'a str) -> Self {
        Self {
            src,
            pos: 0,
            style: StyleKind::Math,
        }
    }
    fn rest(&self) -> &'a str {
        &self.src[self.pos..]
    }
    fn peek(&self) -> Option<char> {
        self.rest().chars().next()
    }
    fn next_char(&mut self) -> Option<char> {
        let c = self.peek()?;
        self.pos += c.len_utf8();
        Some(c)
    }
    fn skip_ws(&mut self) {
        while let Some(c) = self.peek() {
            if c.is_whitespace() {
                self.pos += c.len_utf8();
            } else {
                break;
            }
        }
    }
    fn parse_top(&mut self) -> Node {
        // Check for top-level \\ line breaks outside environments
        let items = self.parse_seq(&[]);
        items
    }
    fn parse_seq(&mut self, stops: &[&str]) -> Node {
        let mut lines: Vec<Vec<Node>> = vec![vec![]];
        let mut cur_row: Vec<Node> = Vec::new();
        while self.pos < self.src.len() {
            self.skip_ws();
            if self.pos >= self.src.len() {
                break;
            }
            if stops.iter().any(|st| *st != "&row" && self.rest().starts_with(st)) {
                break;
            }
            if self.peek() == Some('}') && stops.contains(&"}") {
                break;
            }
            if self.rest().starts_with("\\\\") {
                self.pos += 2;
                // Optional spacing like \\[4pt]
                self.skip_ws();
                if self.peek() == Some('[')
                    && let Some(end) = self.rest().find(']')
                {
                    self.pos += end + 1;
                }
                lines.last_mut().unwrap().push(Node::Row(std::mem::take(&mut cur_row)));
                lines.push(vec![]);
                continue;
            }
            if self.peek() == Some('&') {
                self.pos += 1;
                if stops.contains(&"&row") {
                    lines.last_mut().unwrap().push(Node::Row(std::mem::take(&mut cur_row)));
                    continue;
                } else {
                    cur_row.push(Node::Space(0.35));
                    continue;
                }
            }
            if let Some(node) = self.parse_atom_with_scripts() {
                cur_row.push(node);
            }
        }
        if lines.len() > 1 || (stops.contains(&"&row") && !lines[0].is_empty()) {
            lines.last_mut().unwrap().push(Node::Row(cur_row));
            // Drop trailing completely empty line
            if lines.len() > 1
                && lines
                    .last()
                    .is_some_and(|r| r.iter().all(|n| matches!(n, Node::Row(v) if v.is_empty())))
            {
                lines.pop();
            }
            return Node::Grid {
                rows: lines,
                left: String::new(),
                right: String::new(),
                align_left: true,
            };
        }
        Node::Row(cur_row)
    }

    fn parse_atom_with_scripts(&mut self) -> Option<Node> {
        self.skip_ws();
        if self.pos >= self.src.len() {
            return None;
        }
        let (base, is_limit_op) = self.parse_atom()?;
        let mut sub: Option<Node> = None;
        let mut sup: Option<Node> = None;
        let mut force_limits = is_limit_op;
        loop {
            let save = self.pos;
            self.skip_ws();
            if self.rest().starts_with("\\limits") {
                self.pos += 7;
                force_limits = true;
                continue;
            }
            if self.rest().starts_with("\\nolimits") {
                self.pos += 9;
                force_limits = false;
                continue;
            }
            match self.peek() {
                Some('_') => {
                    self.pos += 1;
                    if let Some(arg) = self.parse_group_or_atom() {
                        sub = Some(arg);
                    }
                }
                Some('^') => {
                    self.pos += 1;
                    if let Some(arg) = self.parse_group_or_atom() {
                        sup = Some(arg);
                    }
                }
                Some('\'') => {
                    let mut primes = String::new();
                    while self.peek() == Some('\'') {
                        self.pos += 1;
                        primes.push('′');
                    }
                    sup = Some(Node::Sym(primes, StyleKind::Roman));
                }
                _ => {
                    self.pos = save;
                    break;
                }
            }
        }
        if sub.is_some() || sup.is_some() {
            Some(Node::Script {
                base: Box::new(base),
                sub: sub.map(Box::new),
                sup: sup.map(Box::new),
                limits: force_limits,
            })
        } else {
            Some(base)
        }
    }

    fn parse_group_or_atom(&mut self) -> Option<Node> {
        self.skip_ws();
        if self.peek() == Some('{') {
            self.pos += 1;
            let inner = self.parse_seq(&["}"]);
            if self.peek() == Some('}') {
                self.pos += 1;
            }
            Some(inner)
        } else {
            self.parse_atom().map(|(n, _)| n)
        }
    }

    fn parse_bracket_opt(&mut self) -> Option<Node> {
        self.skip_ws();
        if self.peek() == Some('[') {
            self.pos += 1;
            let inner = self.parse_seq(&["]"]);
            if self.peek() == Some(']') {
                self.pos += 1;
            }
            Some(inner)
        } else {
            None
        }
    }

    fn parse_delim_token(&mut self) -> String {
        self.skip_ws();
        if self.peek() == Some('\\') {
            self.pos += 1;
            let cmd = self.read_command();
            match cmd.as_str() {
                "{" => "{".into(),
                "}" => "}".into(),
                "|" | "Vert" => "‖".into(),
                "langle" => "⟨".into(),
                "rangle" => "⟩".into(),
                "lfloor" => "⌊".into(),
                "rfloor" => "⌋".into(),
                "lceil" => "⌈".into(),
                "rceil" => "⌉".into(),
                _ => String::new(),
            }
        } else if let Some(ch) = self.next_char() {
            if ch == '.' {
                String::new()
            } else {
                ch.to_string()
            }
        } else {
            String::new()
        }
    }

    fn read_command(&mut self) -> String {
        let mut cmd = String::new();
        if let Some(first) = self.peek() {
            if first.is_ascii_alphabetic() {
                while let Some(c) = self.peek() {
                    if c.is_ascii_alphabetic() {
                        cmd.push(c);
                        self.pos += c.len_utf8();
                    } else {
                        break;
                    }
                }
                if self.peek() == Some('*') {
                    cmd.push('*');
                    self.pos += 1;
                }
            } else {
                cmd.push(first);
                self.pos += first.len_utf8();
            }
        }
        cmd
    }

    fn read_raw_group(&mut self) -> String {
        self.skip_ws();
        if self.peek() != Some('{') {
            return self.next_char().map(|c| c.to_string()).unwrap_or_default();
        }
        self.pos += 1;
        let mut depth = 1;
        let mut out = String::new();
        while let Some(c) = self.next_char() {
            if c == '{' {
                depth += 1;
            } else if c == '}' {
                depth -= 1;
                if depth == 0 {
                    break;
                }
            }
            out.push(c);
        }
        out
    }

    fn parse_atom(&mut self) -> Option<(Node, bool)> {
        self.skip_ws();
        let ch = self.peek()?;
        if ch == '}' {
            self.pos += 1;
            return None;
        }
        if ch == '{' {
            self.pos += 1;
            let inner = self.parse_seq(&["}"]);
            if self.peek() == Some('}') {
                self.pos += 1;
            }
            return Some((inner, false));
        }
        if ch == '\\' {
            self.pos += 1;
            let cmd = self.read_command();
            return self.parse_command(&cmd);
        }
        self.pos += ch.len_utf8();
        let s = match ch {
            '-' => "−".to_string(),
            _ => ch.to_string(),
        };
        Some((Node::Sym(s, self.style), false))
    }

    fn parse_command(&mut self, cmd: &str) -> Option<(Node, bool)> {
        match cmd {
            "displaystyle" | "textstyle" | "scriptstyle" | "scriptscriptstyle" | "nonumber"
            | "notag" | "limits" | "nolimits" | "big" | "Big" | "bigg" | "Bigg" | "bigl"
            | "bigr" | "Bigl" | "Bigr" | "biggl" | "biggr" | "Biggl" | "Biggr" => {
                Some((Node::Space(0.), false))
            }
            "tag" | "label" => {
                let _ = self.read_raw_group();
                Some((Node::Space(0.), false))
            }
            "," | ":" | ";" => Some((Node::Space(0.22), false)),
            "!" => Some((Node::Space(-0.08), false)),
            " " => Some((Node::Space(0.32), false)),
            "quad" => Some((Node::Space(0.9), false)),
            "qquad" => Some((Node::Space(1.6), false)),
            "frac" | "dfrac" | "tfrac" | "cfrac" => {
                let num = self.parse_group_or_atom().unwrap_or(Node::Row(vec![]));
                let den = self.parse_group_or_atom().unwrap_or(Node::Row(vec![]));
                Some((
                    Node::Frac {
                        num: Box::new(num),
                        den: Box::new(den),
                        bar: true,
                    },
                    false,
                ))
            }
            "binom" | "dbinom" | "tbinom" => {
                let num = self.parse_group_or_atom().unwrap_or(Node::Row(vec![]));
                let den = self.parse_group_or_atom().unwrap_or(Node::Row(vec![]));
                Some((
                    Node::Delim {
                        left: "(".into(),
                        right: ")".into(),
                        body: Box::new(Node::Frac {
                            num: Box::new(num),
                            den: Box::new(den),
                            bar: false,
                        }),
                    },
                    false,
                ))
            }
            "sqrt" => {
                let index = self.parse_bracket_opt().map(Box::new);
                let body = self.parse_group_or_atom().unwrap_or(Node::Row(vec![]));
                Some((
                    Node::Sqrt {
                        index,
                        body: Box::new(body),
                    },
                    false,
                ))
            }
            "text" | "textrm" | "mbox" | "mathrm" | "operatorname" | "operatorname*" => {
                let raw = self.read_raw_group();
                Some((Node::Sym(raw, StyleKind::Roman), false))
            }
            "mathbf" | "textbf" | "bm" | "boldsymbol" | "mathbb" => {
                let prev = self.style;
                self.style = StyleKind::Bold;
                let inner = self.parse_group_or_atom().unwrap_or(Node::Row(vec![]));
                self.style = prev;
                Some((inner, false))
            }
            "mathit" | "textit" => {
                let prev = self.style;
                self.style = StyleKind::Math;
                let inner = self.parse_group_or_atom().unwrap_or(Node::Row(vec![]));
                self.style = prev;
                Some((inner, false))
            }
            "hat" | "widehat" | "bar" | "overline" | "underline" | "vec" | "tilde" | "widetilde"
            | "dot" | "ddot" => {
                let body = self.parse_group_or_atom().unwrap_or(Node::Row(vec![]));
                Some((
                    Node::Accent {
                        kind: cmd.into(),
                        body: Box::new(body),
                    },
                    false,
                ))
            }
            "left" => {
                let left = self.parse_delim_token();
                let body = self.parse_seq(&["\\right"]);
                let right = if self.rest().starts_with("\\right") {
                    self.pos += 6;
                    self.parse_delim_token()
                } else {
                    String::new()
                };
                Some((
                    Node::Delim {
                        left,
                        right,
                        body: Box::new(body),
                    },
                    false,
                ))
            }
            "right" => {
                let d = self.parse_delim_token();
                Some((Node::Sym(d, StyleKind::Roman), false))
            }
            "begin" => {
                let env = self.read_raw_group();
                let end_tag = format!("\\end{{{env}}}");
                let body = self.parse_seq(&[&end_tag, "&row"]);
                if self.rest().starts_with(&end_tag) {
                    self.pos += end_tag.len();
                }
                let rows = match body {
                    Node::Grid { rows, .. } => rows,
                    other => vec![vec![other]],
                };
                let (left, right, align_left) = match env.as_str() {
                    "cases" | "dcases" => ("{".into(), String::new(), true),
                    "pmatrix" => ("(".into(), ")".into(), false),
                    "bmatrix" => ("[".into(), "]".into(), false),
                    "Bmatrix" => ("{".into(), "}".into(), false),
                    "vmatrix" => ("|".into(), "|".into(), false),
                    "Vmatrix" => ("‖".into(), "‖".into(), false),
                    "matrix" => (String::new(), String::new(), false),
                    _ => (String::new(), String::new(), true),
                };
                Some((
                    Node::Grid {
                        rows,
                        left,
                        right,
                        align_left,
                    },
                    false,
                ))
            }
            _ if is_named_func(cmd) => {
                let lim = matches!(cmd, "lim" | "limsup" | "liminf" | "max" | "min" | "sup" | "inf");
                Some((Node::Sym(cmd.into(), StyleKind::Roman), lim))
            }
            _ => {
                if let Some((sym, lim)) = symbol_map(cmd) {
                    Some((Node::Sym(sym.into(), StyleKind::Roman), lim))
                } else {
                    // Graceful fallback: render command name in roman rather than aborting!
                    Some((Node::Sym(format!("\\{cmd}"), StyleKind::Roman), false))
                }
            }
        }
    }
}

#[derive(Clone)]
enum DrawOp {
    Glyph {
        ch: char,
        x: f32,
        y: f32,
        size: f32,
        bold: bool,
    },
    Rect {
        x: f32,
        y: f32,
        w: f32,
        h: f32,
    },
    Line {
        x1: f32,
        y1: f32,
        x2: f32,
        y2: f32,
        w: f32,
    },
}

struct LayoutBox {
    w: f32,
    asc: f32,
    desc: f32,
    ops: Vec<DrawOp>,
}

impl LayoutBox {
    fn empty() -> Self {
        Self {
            w: 0.,
            asc: 0.,
            desc: 0.,
            ops: vec![],
        }
    }
    fn height(&self) -> f32 {
        self.asc + self.desc
    }
    fn shift(&mut self, dx: f32, dy: f32) {
        for op in &mut self.ops {
            match op {
                DrawOp::Glyph { x, y, .. } | DrawOp::Rect { x, y, .. } => {
                    *x += dx;
                    *y += dy;
                }
                DrawOp::Line { x1, y1, x2, y2, .. } => {
                    *x1 += dx;
                    *y1 += dy;
                    *x2 += dx;
                    *y2 += dy;
                }
            }
        }
    }
}

fn glyph_advance(face: &Face<'_>, cjk: Option<&Face<'_>>, ch: char, size: f32) -> f32 {
    if ch == ' ' {
        return size * 0.28;
    }
    if let Some(g) = face.glyph_index(ch)
        && let Some(adv) = face.glyph_hor_advance(g)
    {
        return adv as f32 * size / face.units_per_em() as f32;
    }
    if let Some(cf) = cjk
        && let Some(g) = cf.glyph_index(ch)
        && let Some(adv) = cf.glyph_hor_advance(g)
    {
        return adv as f32 * size / cf.units_per_em() as f32;
    }
    size * 0.55
}

fn is_spaced_op(s: &str) -> bool {
    matches!(
        s,
        "=" | "+" | "−" | "×" | "÷" | "±" | "∓" | "<" | ">" | "≤" | "≥" | "≠" | "≈" | "≡"
            | "∼" | "∝" | "∈" | "∉" | "⊂" | "⊆" | "∪" | "∩" | "→" | "←" | "↔" | "⇒" | "⇐"
            | "⇔" | "↦"
    )
}

fn layout(node: &Node, size: f32, display: bool, face: &Face<'_>, cjk: Option<&Face<'_>>) -> LayoutBox {
    match node {
        Node::Space(em) => LayoutBox {
            w: (size * *em).max(0.),
            asc: 0.,
            desc: 0.,
            ops: vec![],
        },
        Node::Sym(text, style) => {
            let bold = *style == StyleKind::Bold;
            let extra_pad = if is_spaced_op(text) { size * 0.16 } else { 0. };
            let is_big = matches!(text.as_str(), "∑" | "∏" | "∫" | "∬" | "∮" | "⋃" | "⋂");
            let eff_size = if is_big && display { size * 1.42 } else { size };
            let mut x = extra_pad;
            let mut ops = Vec::new();
            for ch in text.chars() {
                if ch != ' ' {
                    ops.push(DrawOp::Glyph {
                        ch,
                        x,
                        y: if is_big && display { size * 0.14 } else { 0. },
                        size: eff_size,
                        bold,
                    });
                }
                x += glyph_advance(face, cjk, ch, eff_size);
            }
            LayoutBox {
                w: x + extra_pad,
                asc: eff_size * 0.78,
                desc: eff_size * 0.24,
                ops,
            }
        }
        Node::Row(items) => {
            let mut x = 0.;
            let mut asc: f32 = size * 0.68;
            let mut desc: f32 = size * 0.20;
            let mut ops = Vec::new();
            for it in items {
                let mut b = layout(it, size, display, face, cjk);
                b.shift(x, 0.);
                x += b.w;
                asc = asc.max(b.asc);
                desc = desc.max(b.desc);
                ops.extend(b.ops);
            }
            LayoutBox {
                w: x,
                asc,
                desc,
                ops,
            }
        }
        Node::Frac { num, den, bar } => {
            let child_size = (size * if display { 0.84 } else { 0.72 }).max(11.);
            let mut nb = layout(num, child_size, false, face, cjk);
            let mut db = layout(den, child_size, false, face, cjk);
            let pad = size * 0.14;
            let w = nb.w.max(db.w) + pad * 2.;
            let axis = -size * 0.28; // baseline-relative math axis (negative = up)
            let gap = size * 0.12;
            let thick = (size * 0.055).max(1.2);
            nb.shift((w - nb.w) * 0.5, axis - gap - nb.desc);
            db.shift((w - db.w) * 0.5, axis + gap + db.asc);
            let asc = (-(axis - gap - nb.desc) + nb.asc).max(size * 0.8);
            let desc = (axis + gap + db.asc + db.desc).max(size * 0.45);
            let mut ops = nb.ops;
            if *bar {
                ops.push(DrawOp::Rect {
                    x: pad * 0.4,
                    y: axis - thick * 0.5,
                    w: w - pad * 0.8,
                    h: thick,
                });
            }
            ops.extend(db.ops);
            LayoutBox { w, asc, desc, ops }
        }
        Node::Sqrt { index, body } => {
            let mut bb = layout(body, size, display, face, cjk);
            let stroke = (size * 0.055).max(1.3);
            let top_pad = size * 0.16;
            let top_y = -(bb.asc + top_pad);
            let bot_y = bb.desc + size * 0.05;
            let rad_w = size * 0.52;
            let mut idx_w = 0.;
            let mut ops = Vec::new();
            if let Some(ix) = index {
                let mut ib = layout(ix, (size * 0.56).max(10.), false, face, cjk);
                idx_w = (ib.w - rad_w * 0.35).max(0.);
                ib.shift(0., top_y + (bot_y - top_y) * 0.45 - ib.desc);
                ops.extend(ib.ops);
            }
            let x0 = idx_w;
            let mid_y = (top_y + bot_y) * 0.52;
            ops.push(DrawOp::Line {
                x1: x0 + rad_w * 0.06,
                y1: mid_y,
                x2: x0 + rad_w * 0.24,
                y2: mid_y - size * 0.06,
                w: stroke,
            });
            ops.push(DrawOp::Line {
                x1: x0 + rad_w * 0.22,
                y1: mid_y - size * 0.06,
                x2: x0 + rad_w * 0.50,
                y2: bot_y,
                w: stroke * 1.25,
            });
            ops.push(DrawOp::Line {
                x1: x0 + rad_w * 0.50,
                y1: bot_y,
                x2: x0 + rad_w,
                y2: top_y,
                w: stroke,
            });
            let right_x = x0 + rad_w + bb.w + size * 0.14;
            ops.push(DrawOp::Rect {
                x: x0 + rad_w - stroke * 0.3,
                y: top_y - stroke * 0.5,
                w: right_x - (x0 + rad_w) + stroke * 0.3,
                h: stroke,
            });
            bb.shift(x0 + rad_w + size * 0.06, 0.);
            ops.extend(bb.ops);
            LayoutBox {
                w: right_x + size * 0.06,
                asc: bb.asc + top_pad + stroke,
                desc: bot_y,
                ops,
            }
        }
        Node::Script {
            base,
            sub,
            sup,
            limits,
        } => {
            let mut bb = layout(base, size, display, face, cjk);
            let sc_size = (size * 0.68).max(10.5);
            if *limits && display {
                let mut sb = sub.as_ref().map(|n| layout(n, sc_size, false, face, cjk));
                let mut pb = sup.as_ref().map(|n| layout(n, sc_size, false, face, cjk));
                let w = bb
                    .w
                    .max(sb.as_ref().map_or(0., |b| b.w))
                    .max(pb.as_ref().map_or(0., |b| b.w));
                let mut asc = bb.asc;
                let mut desc = bb.desc;
                bb.shift((w - bb.w) * 0.5, 0.);
                let mut ops = bb.ops;
                if let Some(mut p) = pb.take() {
                    let dy = -(bb.asc + size * 0.1 + p.desc);
                    p.shift((w - p.w) * 0.5, dy);
                    asc = asc.max(-dy + p.asc);
                    ops.extend(p.ops);
                }
                if let Some(mut s) = sb.take() {
                    let dy = bb.desc + size * 0.1 + s.asc;
                    s.shift((w - s.w) * 0.5, dy);
                    desc = desc.max(dy + s.desc);
                    ops.extend(s.ops);
                }
                return LayoutBox { w, asc, desc, ops };
            }
            let x = bb.w + size * 0.03;
            let mut extra_w: f32 = 0.;
            let mut asc = bb.asc;
            let mut desc = bb.desc;
            let mut ops = bb.ops;
            if let Some(p) = sup {
                let mut pb = layout(p, sc_size, false, face, cjk);
                let dy = -(bb.asc * 0.55).max(size * 0.36);
                pb.shift(x, dy);
                extra_w = extra_w.max(pb.w);
                asc = asc.max(-dy + pb.asc);
                ops.extend(pb.ops);
            }
            if let Some(s) = sub {
                let mut sb = layout(s, sc_size, false, face, cjk);
                let dy = (bb.desc * 0.65).max(size * 0.26);
                sb.shift(x, dy);
                extra_w = extra_w.max(sb.w);
                desc = desc.max(dy + sb.desc);
                ops.extend(sb.ops);
            }
            LayoutBox {
                w: x + extra_w + size * 0.04,
                asc,
                desc,
                ops,
            }
        }
        Node::Accent { kind, body } => {
            let bb = layout(body, size, display, face, cjk);
            let mut ops = bb.ops;
            let top = -(bb.asc + size * 0.08);
            let stroke = (size * 0.055).max(1.2);
            let mut asc = bb.asc + size * 0.24;
            let mut desc = bb.desc;
            match kind.as_str() {
                "bar" | "overline" => {
                    ops.push(DrawOp::Rect {
                        x: 0.,
                        y: top,
                        w: bb.w.max(size * 0.3),
                        h: stroke,
                    });
                }
                "underline" => {
                    let bot = bb.desc + size * 0.06;
                    ops.push(DrawOp::Rect {
                        x: 0.,
                        y: bot,
                        w: bb.w.max(size * 0.3),
                        h: stroke,
                    });
                    asc = bb.asc;
                    desc = bot + stroke + size * 0.06;
                }
                "hat" | "widehat" => {
                    let cx = bb.w * 0.5;
                    let hw = (bb.w * 0.42).max(size * 0.22);
                    ops.push(DrawOp::Line {
                        x1: cx - hw,
                        y1: top + size * 0.06,
                        x2: cx,
                        y2: top - size * 0.10,
                        w: stroke,
                    });
                    ops.push(DrawOp::Line {
                        x1: cx,
                        y1: top - size * 0.10,
                        x2: cx + hw,
                        y2: top + size * 0.06,
                        w: stroke,
                    });
                }
                "vec" => {
                    let w = bb.w.max(size * 0.4);
                    ops.push(DrawOp::Line {
                        x1: 0.,
                        y1: top,
                        x2: w,
                        y2: top,
                        w: stroke,
                    });
                    ops.push(DrawOp::Line {
                        x1: w - size * 0.14,
                        y1: top - size * 0.09,
                        x2: w,
                        y2: top,
                        w: stroke,
                    });
                    ops.push(DrawOp::Line {
                        x1: w - size * 0.14,
                        y1: top + size * 0.09,
                        x2: w,
                        y2: top,
                        w: stroke,
                    });
                }
                "dot" | "ddot" => {
                    let cx = bb.w * 0.5;
                    let r = (size * 0.08).max(1.8);
                    if kind == "dot" {
                        ops.push(DrawOp::Rect {
                            x: cx - r * 0.5,
                            y: top - r * 0.5,
                            w: r,
                            h: r,
                        });
                    } else {
                        ops.push(DrawOp::Rect {
                            x: cx - r * 1.3,
                            y: top - r * 0.5,
                            w: r,
                            h: r,
                        });
                        ops.push(DrawOp::Rect {
                            x: cx + r * 0.3,
                            y: top - r * 0.5,
                            w: r,
                            h: r,
                        });
                    }
                }
                _ => {
                    // tilde
                    ops.push(DrawOp::Glyph {
                        ch: '~',
                        x: (bb.w - size * 0.45).max(0.) * 0.5,
                        y: top + size * 0.32,
                        size: size * 0.85,
                        bold: false,
                    });
                }
            }
            LayoutBox {
                w: bb.w,
                asc,
                desc,
                ops,
            }
        }
        Node::Delim { left, right, body } => {
            let inner = layout(body, size, display, face, cjk);
            wrap_delimiters(inner, left, right, size, face, cjk)
        }
        Node::Grid {
            rows,
            left,
            right,
            align_left,
        } => {
            let mut grid: Vec<Vec<LayoutBox>> = Vec::new();
            let mut max_cols = 0;
            for r in rows {
                let mut row_boxes = Vec::new();
                for cell in r {
                    row_boxes.push(layout(cell, size * 0.94, false, face, cjk));
                }
                max_cols = max_cols.max(row_boxes.len());
                grid.push(row_boxes);
            }
            if grid.is_empty() || max_cols == 0 {
                return LayoutBox::empty();
            }
            let mut col_w = vec![0f32; max_cols];
            let mut row_asc = vec![size * 0.65; grid.len()];
            let mut row_desc = vec![size * 0.22; grid.len()];
            for (ri, r) in grid.iter().enumerate() {
                for (ci, b) in r.iter().enumerate() {
                    col_w[ci] = col_w[ci].max(b.w);
                    row_asc[ri] = row_asc[ri].max(b.asc);
                    row_desc[ri] = row_desc[ri].max(b.desc);
                }
            }
            let col_gap = size * 0.72;
            let row_gap = size * 0.38;
            let total_w: f32 =
                col_w.iter().sum::<f32>() + col_gap * max_cols.saturating_sub(1) as f32;
            let total_h: f32 = (0..grid.len())
                .map(|ri| row_asc[ri] + row_desc[ri])
                .sum::<f32>()
                + row_gap * grid.len().saturating_sub(1) as f32;
            let axis = -size * 0.28;
            let mut y = axis - total_h * 0.5;
            let mut ops = Vec::new();
            for (ri, r) in grid.into_iter().enumerate() {
                let baseline = y + row_asc[ri];
                let mut x = 0.;
                for (ci, mut b) in r.into_iter().enumerate() {
                    let dx = if *align_left {
                        x
                    } else {
                        x + (col_w[ci] - b.w) * 0.5
                    };
                    b.shift(dx, baseline);
                    ops.extend(b.ops);
                    x += col_w[ci] + col_gap;
                }
                y += row_asc[ri] + row_desc[ri] + row_gap;
            }
            let inner = LayoutBox {
                w: total_w,
                asc: total_h * 0.5 - axis,
                desc: total_h * 0.5 + axis,
                ops,
            };
            if left.is_empty() && right.is_empty() {
                inner
            } else {
                wrap_delimiters(inner, left, right, size, face, cjk)
            }
        }
    }
}

fn draw_scaled_delim(delim: &str, x: f32, top: f32, bot: f32, size: f32, ops: &mut Vec<DrawOp>) -> f32 {
    if delim.is_empty() {
        return 0.;
    }
    let h = (bot - top).max(size);
    let w = (size * 0.34).min(h * 0.22).max(size * 0.24);
    let stroke = (size * 0.058).max(1.4);
    match delim {
        "[" => {
            ops.push(DrawOp::Rect { x: x + stroke, y: top, w: stroke, h });
            ops.push(DrawOp::Rect { x: x + stroke, y: top, w: w * 0.72, h: stroke });
            ops.push(DrawOp::Rect { x: x + stroke, y: bot - stroke, w: w * 0.72, h: stroke });
            w
        }
        "]" => {
            let rx = x + w - stroke * 2.;
            ops.push(DrawOp::Rect { x: rx, y: top, w: stroke, h });
            ops.push(DrawOp::Rect { x: rx - w * 0.55, y: top, w: w * 0.55 + stroke, h: stroke });
            ops.push(DrawOp::Rect { x: rx - w * 0.55, y: bot - stroke, w: w * 0.55 + stroke, h: stroke });
            w
        }
        "|" => {
            ops.push(DrawOp::Rect { x: x + w * 0.4, y: top, w: stroke, h });
            w * 0.9
        }
        "‖" => {
            ops.push(DrawOp::Rect { x: x + w * 0.25, y: top, w: stroke, h });
            ops.push(DrawOp::Rect { x: x + w * 0.65, y: top, w: stroke, h });
            w * 1.1
        }
        "(" | ")" => {
            let left_side = delim == "(";
            let segs = 12;
            let mut px0 = if left_side { x + w * 0.85 } else { x + w * 0.15 };
            let mut py0 = top;
            for k in 1..=segs {
                let t = k as f32 / segs as f32;
                let curve = (t * std::f32::consts::PI).sin();
                let px1 = if left_side {
                    x + w * 0.85 - curve * w * 0.62
                } else {
                    x + w * 0.15 + curve * w * 0.62
                };
                let py1 = top + h * t;
                ops.push(DrawOp::Line { x1: px0, y1: py0, x2: px1, y2: py1, w: stroke });
                px0 = px1;
                py0 = py1;
            }
            w
        }
        "{" | "}" => {
            let left_side = delim == "{";
            let mid = (top + bot) * 0.5;
            let x_out = if left_side { x + w * 0.15 } else { x + w * 0.85 };
            let x_mid = x + w * 0.52;
            let x_in = if left_side { x + w * 0.88 } else { x + w * 0.12 };
            let ear = (size * 0.22).min(h * 0.16);
            ops.push(DrawOp::Line { x1: x_in, y1: top, x2: x_mid, y2: top + ear, w: stroke });
            ops.push(DrawOp::Line { x1: x_mid, y1: top + ear, x2: x_mid, y2: mid - ear, w: stroke });
            ops.push(DrawOp::Line { x1: x_mid, y1: mid - ear, x2: x_out, y2: mid, w: stroke });
            ops.push(DrawOp::Line { x1: x_out, y1: mid, x2: x_mid, y2: mid + ear, w: stroke });
            ops.push(DrawOp::Line { x1: x_mid, y1: mid + ear, x2: x_mid, y2: bot - ear, w: stroke });
            ops.push(DrawOp::Line { x1: x_mid, y1: bot - ear, x2: x_in, y2: bot, w: stroke });
            w * 1.05
        }
        _ => {
            let ch = delim.chars().next().unwrap_or('|');
            ops.push(DrawOp::Glyph { ch, x, y: (top + bot) * 0.5 + size * 0.3, size, bold: false });
            w
        }
    }
}

fn wrap_delimiters(
    mut inner: LayoutBox,
    left: &str,
    right: &str,
    size: f32,
    face: &Face<'_>,
    cjk: Option<&Face<'_>>,
) -> LayoutBox {
    let tall = inner.height() > size * 1.35;
    if !tall {
        let mut ops = Vec::new();
        let mut x = 0.;
        let mut asc = inner.asc;
        let mut desc = inner.desc;
        if !left.is_empty() {
            let lb = layout(&Node::Sym(left.into(), StyleKind::Roman), size, false, face, cjk);
            x += lb.w;
            asc = asc.max(lb.asc);
            desc = desc.max(lb.desc);
            ops.extend(lb.ops);
        }
        inner.shift(x, 0.);
        x += inner.w;
        ops.extend(inner.ops);
        if !right.is_empty() {
            let mut rb = layout(&Node::Sym(right.into(), StyleKind::Roman), size, false, face, cjk);
            rb.shift(x, 0.);
            x += rb.w;
            asc = asc.max(rb.asc);
            desc = desc.max(rb.desc);
            ops.extend(rb.ops);
        }
        return LayoutBox { w: x, asc, desc, ops };
    }
    let top = -(inner.asc + size * 0.08);
    let bot = inner.desc + size * 0.08;
    let mut ops = Vec::new();
    let lw = draw_scaled_delim(left, 0., top, bot, size, &mut ops);
    let gap = if lw > 0. { size * 0.1 } else { 0. };
    inner.shift(lw + gap, 0.);
    let rx = lw + gap + inner.w + if !right.is_empty() { size * 0.1 } else { 0. };
    ops.extend(inner.ops);
    let rw = draw_scaled_delim(right, rx, top, bot, size, &mut ops);
    LayoutBox {
        w: rx + rw,
        asc: inner.asc + size * 0.1,
        desc: inner.desc + size * 0.1,
        ops,
    }
}

struct Outline(PathBuilder);
impl OutlineBuilder for Outline {
    fn move_to(&mut self, x: f32, y: f32) {
        self.0.move_to(x, y)
    }
    fn line_to(&mut self, x: f32, y: f32) {
        self.0.line_to(x, y)
    }
    fn quad_to(&mut self, x: f32, y: f32, a: f32, b: f32) {
        self.0.quad_to(x, y, a, b)
    }
    fn curve_to(&mut self, x: f32, y: f32, a: f32, b: f32, c: f32, d: f32) {
        self.0.cubic_to(x, y, a, b, c, d)
    }
    fn close(&mut self) {
        self.0.close()
    }
}

fn draw(expr: &str, display: bool, dest: &Path) -> Option<(f32, f32)> {
    if expr.trim().is_empty() || expr.chars().count() > 1400 {
        return None;
    }
    let ss = 2.0f32;
    if let Some(sz) = read_png_logical_size(dest, ss) {
        return Some(sz);
    }
    let math_data = load_math_font()?;
    let face = Face::parse(math_data, 0).ok()?;
    let cjk_data = load_cjk_font_temp(expr);
    let cjk = cjk_data.as_deref().and_then(|d| Face::parse(d, 0).ok());

    let mut parser = Parser::new(expr.trim());
    let ast = parser.parse_top();
    let base_pt = if display { 18.5 } else { 15.0 };
    let px_size = base_pt * ss;
    let boxed = layout(&ast, px_size, display, &face, cjk.as_ref());
    if boxed.w <= 0.5 || boxed.height() <= 0.5 {
        return None;
    }
    let pad = if display { 6.0 } else { 3.5 } * ss;
    let cw = ((boxed.w + pad * 2.).ceil() as u32).clamp(16, 2600);
    let ch = ((boxed.height() + pad * 2.).ceil() as u32).clamp(16, 1800);
    let mut canvas = Pixmap::new(cw, ch)?;
    let mut paint = Paint::default();
    paint.set_color_rgba8(24, 38, 48, 255);
    paint.anti_alias = true;

    let ox = pad;
    let oy = pad + boxed.asc;

    for op in boxed.ops {
        match op {
            DrawOp::Glyph {
                ch,
                x,
                y,
                size,
                bold,
            } => {
                let (use_face, gid) = if let Some(g) = face.glyph_index(ch) {
                    (&face, g)
                } else if let Some(cf) = cjk.as_ref()
                    && let Some(g) = cf.glyph_index(ch)
                {
                    (cf, g)
                } else {
                    continue;
                };
                let scale = size / use_face.units_per_em() as f32;
                let mut path = Outline(PathBuilder::new());
                if use_face.outline_glyph(gid, &mut path).is_none() {
                    continue;
                }
                let Some(built) = path.0.finish() else {
                    continue;
                };
                canvas.fill_path(
                    &built,
                    &paint,
                    FillRule::Winding,
                    Transform::from_row(scale, 0., 0., -scale, ox + x, oy + y),
                    None,
                );
                if bold {
                    canvas.fill_path(
                        &built,
                        &paint,
                        FillRule::Winding,
                        Transform::from_row(scale, 0., 0., -scale, ox + x + 0.9, oy + y),
                        None,
                    );
                }
            }
            DrawOp::Rect { x, y, w, h } => {
                if let Some(rect) = Rect::from_xywh(ox + x, oy + y, w.max(0.5), h.max(0.5)) {
                    canvas.fill_rect(rect, &paint, Transform::identity(), None);
                }
            }
            DrawOp::Line { x1, y1, x2, y2, w } => {
                let mut pb = PathBuilder::new();
                pb.move_to(ox + x1, oy + y1);
                pb.line_to(ox + x2, oy + y2);
                if let Some(p) = pb.finish() {
                    let mut stroke = Stroke::default();
                    stroke.width = w.max(1.0);
                    stroke.line_cap = LineCap::Round;
                    canvas.stroke_path(&p, &paint, &stroke, Transform::identity(), None);
                }
            }
        }
    }

    canvas.save_png(dest).ok()?;
    Some((cw as f32 / ss, ch as f32 / ss))
}

pub fn render(text: &str, dir: &Path) -> Result<V> {
    let mut chunks = parts(text);
    ensure!(chunks.len() < 160, "公式过多");
    let folder = dir.join("formula");
    fs::create_dir_all(&folder)?;
    for c in &mut chunks {
        if c["inline_unicode"] == true {
            continue;
        }
        if let Some(expr) = c["math"].as_str() {
            let display = c["display"].as_bool().unwrap_or(true);
            let key = format!("v3:{display}:{expr}");
            let f = folder.join(format!("{:x}.png", Sha256::digest(key.as_bytes())));
            if let Some((w, h)) = draw(expr, display, &f) {
                c["image"] = json!(f);
                c["width"] = json!(w);
                c["height"] = json!(h);
            }
        }
    }
    Ok(json!(chunks))
}

fn hex_encode(s: &str) -> String {
    let mut out = String::with_capacity(s.len() * 2);
    for b in s.as_bytes() {
        use std::fmt::Write;
        let _ = write!(&mut out, "{b:02x}");
    }
    out
}

fn esc_md_brackets(s: &str) -> String {
    s.replace('\\', "\\\\").replace('[', "\\[").replace(']', "\\]")
}

/// Assemble a unified Markdown document containing prose, seamless inline math spans
/// (`[text](ai-math-inline:<hex>)`), and selectable rendered 2D/display formula images
/// (`![ai-math-display:<hex>](file:///.../f.png "w=...,h=...")`), so normal drag-select + Ctrl+C
/// spans prose and formulas seamlessly and exports Word-native MathML!
pub fn build_unified_markdown(chunks: &[V]) -> String {
    let mut out = String::new();
    for part in chunks {
        if part["inline_unicode"] == true {
            let uni = part["text"].as_str().unwrap_or("");
            let latex = part["math"].as_str().unwrap_or("");
            if !uni.is_empty() && !latex.is_empty() {
                out.push('[');
                out.push_str(&esc_md_brackets(uni));
                out.push_str("](ai-math-inline:");
                out.push_str(&hex_encode(latex));
                out.push(')');
            } else {
                out.push_str(uni);
            }
        } else if let Some(img_path) = part["image"].as_str() {
            let latex = part["math"].as_str().unwrap_or("");
            let is_disp = part["display"].as_bool().unwrap_or(true);
            let w = part["width"].as_f64().unwrap_or(80.);
            let h = part["height"].as_f64().unwrap_or(24.);
            let fwd = img_path.replace('\\', "/").replace(' ', "%20");
            let tag = if is_disp { "ai-math-display" } else { "ai-math-inline-img" };
            if is_disp {
                if !out.is_empty() && !out.ends_with("\n\n") {
                    if out.ends_with('\n') {
                        out.push('\n');
                    } else {
                        out.push_str("\n\n");
                    }
                }
                out.push_str(&format!(
                    "![{tag}:{}](file:///{fwd} \"w={w:.1},h={h:.1}\")\n\n",
                    hex_encode(latex)
                ));
            } else {
                out.push_str(&format!(
                    "![{tag}:{}](file:///{fwd} \"w={w:.1},h={h:.1}\")",
                    hex_encode(latex)
                ));
            }
        } else if let Some(seg) = part["text"].as_str() {
            out.push_str(seg);
        }
    }
    crate::tools::normalize_md_links(out.trim())
}

// =========================================================================
// Pure-Rust LaTeX -> Presentation MathML (Word native OMML paste via CF_HTML)
// =========================================================================

fn xml_escape(s: &str) -> String {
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

fn is_mathml_operator(s: &str) -> bool {
    let mut chars = s.chars();
    let Some(c) = chars.next() else { return false };
    if chars.next().is_some() {
        return false;
    }
    matches!(
        c,
        '+' | '-' | '−' | '=' | '<' | '>' | ',' | ';' | ':' | '!' | '/' | '|' | '(' | ')' | '[' | ']' | '{' | '}'
            | '±' | '∓' | '×' | '÷' | '·' | '∘' | '•' | '∗' | '⊕' | '⊗' | '⊙' | '≤' | '≥' | '≠' | '≪' | '≫'
            | '≈' | '≡' | '∼' | '≃' | '≅' | '∝' | '⊥' | '∥' | '∣' | '∈' | '∉' | '∋' | '⊂' | '⊃' | '⊆' | '⊇'
            | '∪' | '∩' | '∖' | '∀' | '∃' | '¬' | '∧' | '∨' | '⊢' | '⊨' | '→' | '←' | '↔' | '⇒' | '⇐' | '⇔'
            | '↦' | '↑' | '↓' | '⟶' | '⟹' | '∑' | '∏' | '∐' | '∫' | '∬' | '∭' | '∮' | '⋃' | '⋂' | '⨁' | '⨂'
            | '∂' | '∇' | '⟨' | '⟩' | '⌊' | '⌋' | '⌈' | '⌉' | '‖' | '′' | '°'
    )
}

fn node_to_mathml(node: &Node, display: bool, out: &mut String) {
    match node {
        Node::Row(items) => {
            if items.is_empty() {
                out.push_str("<mrow/>");
                return;
            }
            if items.len() == 1 {
                node_to_mathml(&items[0], display, out);
                return;
            }
            out.push_str("<mrow>");
            // Group adjacent ASCII digits & decimal points into clean `<mn>` runs
            let mut i = 0;
            while i < items.len() {
                if let Node::Sym(ref s, StyleKind::Math) = items[i]
                    && s.len() == 1
                    && s.as_bytes()[0].is_ascii_digit()
                {
                    let mut num = s.clone();
                    let mut j = i + 1;
                    while j < items.len() {
                        if let Node::Sym(ref ns, StyleKind::Math) = items[j]
                            && ns.len() == 1
                            && (ns.as_bytes()[0].is_ascii_digit() || ns == ".")
                        {
                            num.push_str(ns);
                            j += 1;
                        } else {
                            break;
                        }
                    }
                    out.push_str("<mn>");
                    out.push_str(&num);
                    out.push_str("</mn>");
                    i = j;
                    continue;
                }
                node_to_mathml(&items[i], display, out);
                i += 1;
            }
            out.push_str("</mrow>");
        }
        Node::Sym(s, style) => {
            let esc = xml_escape(s);
            match style {
                StyleKind::Roman => {
                    if is_named_func(s) {
                        out.push_str("<mi mathvariant=\"normal\">");
                        out.push_str(&esc);
                        out.push_str("</mi>");
                    } else {
                        out.push_str("<mtext>");
                        out.push_str(&esc);
                        out.push_str("</mtext>");
                    }
                }
                StyleKind::Bold => {
                    out.push_str("<mi mathvariant=\"bold\">");
                    out.push_str(&esc);
                    out.push_str("</mi>");
                }
                StyleKind::Math => {
                    if s.chars().all(|c| c.is_ascii_digit() || c == '.') && s.chars().any(|c| c.is_ascii_digit()) {
                        out.push_str("<mn>");
                        out.push_str(&esc);
                        out.push_str("</mn>");
                    } else if is_mathml_operator(s) {
                        out.push_str("<mo>");
                        out.push_str(&esc);
                        out.push_str("</mo>");
                    } else if s.chars().any(|c| c as u32 >= 0x2E80) {
                        out.push_str("<mtext>");
                        out.push_str(&esc);
                        out.push_str("</mtext>");
                    } else {
                        out.push_str("<mi>");
                        out.push_str(&esc);
                        out.push_str("</mi>");
                    }
                }
            }
        }
        Node::Space(em) => {
            out.push_str(&format!("<mspace width=\"{:.2}em\"/>", em.clamp(0.15, 2.0)));
        }
        Node::Frac { num, den, bar } => {
            if *bar {
                out.push_str("<mfrac><mrow>");
            } else {
                out.push_str("<mfrac linethickness=\"0\"><mrow>");
            }
            node_to_mathml(num, false, out);
            out.push_str("</mrow><mrow>");
            node_to_mathml(den, false, out);
            out.push_str("</mrow></mfrac>");
        }
        Node::Sqrt { index, body } => {
            if let Some(idx) = index {
                out.push_str("<mroot><mrow>");
                node_to_mathml(body, false, out);
                out.push_str("</mrow><mrow>");
                node_to_mathml(idx, false, out);
                out.push_str("</mrow></mroot>");
            } else {
                out.push_str("<msqrt><mrow>");
                node_to_mathml(body, false, out);
                out.push_str("</mrow></msqrt>");
            }
        }
        Node::Script { base, sub, sup, limits } => {
            let under_over = *limits && display;
            match (sub, sup) {
                (Some(sb), Some(sp)) => {
                    let tag = if under_over { "munderover" } else { "msubsup" };
                    out.push_str(&format!("<{tag}>"));
                    node_to_mathml(base, display, out);
                    out.push_str("<mrow>");
                    node_to_mathml(sb, false, out);
                    out.push_str("</mrow><mrow>");
                    node_to_mathml(sp, false, out);
                    out.push_str(&format!("</mrow></{tag}>"));
                }
                (Some(sb), None) => {
                    let tag = if under_over { "munder" } else { "msub" };
                    out.push_str(&format!("<{tag}>"));
                    node_to_mathml(base, display, out);
                    out.push_str("<mrow>");
                    node_to_mathml(sb, false, out);
                    out.push_str(&format!("</mrow></{tag}>"));
                }
                (None, Some(sp)) => {
                    let tag = if under_over { "mover" } else { "msup" };
                    out.push_str(&format!("<{tag}>"));
                    node_to_mathml(base, display, out);
                    out.push_str("<mrow>");
                    node_to_mathml(sp, false, out);
                    out.push_str(&format!("</mrow></{tag}>"));
                }
                (None, None) => node_to_mathml(base, display, out),
            }
        }
        Node::Accent { kind, body } => {
            let (tag, sym) = match kind.as_str() {
                "hat" | "widehat" => ("mover", "̂"),
                "bar" | "overline" => ("mover", "¯"),
                "vec" => ("mover", "→"),
                "tilde" | "widetilde" => ("mover", "̃"),
                "dot" => ("mover", "˙"),
                "ddot" => ("mover", "¨"),
                "underline" => ("munder", "_"),
                _ => ("mover", "¯"),
            };
            out.push_str(&format!("<{tag} accent=\"true\"><mrow>"));
            node_to_mathml(body, false, out);
            out.push_str(&format!("</mrow><mo>{sym}</mo></{tag}>"));
        }
        Node::Delim { left, right, body } => {
            out.push_str("<mrow>");
            if !left.is_empty() && left != "." {
                out.push_str("<mo stretchy=\"true\">");
                out.push_str(&xml_escape(left));
                out.push_str("</mo>");
            }
            out.push_str("<mrow>");
            node_to_mathml(body, display, out);
            out.push_str("</mrow>");
            if !right.is_empty() && right != "." {
                out.push_str("<mo stretchy=\"true\">");
                out.push_str(&xml_escape(right));
                out.push_str("</mo>");
            }
            out.push_str("</mrow>");
        }
        Node::Grid { rows, left, right, .. } => {
            out.push_str("<mrow>");
            if !left.is_empty() && left != "." {
                out.push_str("<mo stretchy=\"true\">");
                out.push_str(&xml_escape(left));
                out.push_str("</mo>");
            }
            out.push_str("<mtable>");
            for row in rows {
                out.push_str("<mtr>");
                for cell in row {
                    out.push_str("<mtd>");
                    node_to_mathml(cell, false, out);
                    out.push_str("</mtd>");
                }
                out.push_str("</mtr>");
            }
            out.push_str("</mtable>");
            if !right.is_empty() && right != "." {
                out.push_str("<mo stretchy=\"true\">");
                out.push_str(&xml_escape(right));
                out.push_str("</mo>");
            }
            out.push_str("</mrow>");
        }
    }
}

/// Convert a LaTeX math expression into standard Presentation MathML that Microsoft Word
/// natively imports as an editable OMML equation when pasted via `CF_HTML`.
pub fn latex_to_mathml(expr: &str, display: bool) -> String {
    let mut parser = Parser::new(expr.trim());
    let ast = parser.parse_top();
    let mode = if display { "block" } else { "inline" };
    let mut out = format!(
        "<math xmlns=\"http://www.w3.org/1998/Math/MathML\" display=\"{mode}\">"
    );
    node_to_mathml(&ast, display, &mut out);
    out.push_str("</math>");
    out
}

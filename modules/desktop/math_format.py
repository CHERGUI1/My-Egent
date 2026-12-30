"""Shared zero-dependency LaTeX-to-Unicode and Markdown-to-HTML math formatter.

Used by:
- `modules/desktop/hud_cards.py` (clean Unicode math inside Tkinter Desktop HUD cards)
- `modules/desktop/local_ocr.py` (`create_pdf_from_content` -> crisp A4 PDF via headless browser)

Designed to NEVER corrupt currency (`$50 ... $100`), identifiers (`snake_case`),
or file paths/URLs.
"""

from __future__ import annotations

import html
import re

_LATEX_SYMBOLS: dict[str, str] = {
    r"\partial": "∂",
    r"\times": "×",
    r"\cdot": "·",
    r"\div": "÷",
    r"\pm": "±",
    r"\mp": "∓",
    r"\leq": "≤",
    r"\le": "≤",
    r"\geq": "≥",
    r"\ge": "≥",
    r"\neq": "≠",
    r"\ne": "≠",
    r"\approx": "≈",
    r"\equiv": "≡",
    r"\sim": "∼",
    r"\propto": "∝",
    r"\infty": "∞",
    r"\sum": "∑",
    r"\prod": "∏",
    r"\int": "∫",
    r"\iint": "∬",
    r"\oint": "∮",
    r"\nabla": "∇",
    r"\circ": "∘",
    r"\bullet": "•",
    r"\rightarrow": "→",
    r"\to": "→",
    r"\leftarrow": "←",
    r"\leftrightarrow": "↔",
    r"\Rightarrow": "⇒",
    r"\Leftarrow": "⇐",
    r"\Leftrightarrow": "⇔",
    r"\iff": "⇔",
    r"\implies": "⇒",
    r"\forall": "∀",
    r"\exists": "∃",
    r"\in": "∈",
    r"\notin": "∉",
    r"\subset": "⊂",
    r"\subseteq": "⊆",
    r"\cup": "∪",
    r"\cap": "∩",
    r"\emptyset": "∅",
    r"\therefore": "∴",
    r"\because": "∵",
    r"\angle": "∠",
    r"\perp": "⊥",
    r"\parallel": "∥",
    r"\degree": "°",
    r"\alpha": "α",
    r"\beta": "β",
    r"\gamma": "γ",
    r"\delta": "δ",
    r"\epsilon": "ε",
    r"\varepsilon": "ε",
    r"\zeta": "ζ",
    r"\eta": "η",
    r"\theta": "θ",
    r"\lambda": "λ",
    r"\mu": "μ",
    r"\nu": "ν",
    r"\xi": "ξ",
    r"\pi": "π",
    r"\rho": "ρ",
    r"\sigma": "σ",
    r"\tau": "τ",
    r"\phi": "φ",
    r"\varphi": "φ",
    r"\chi": "χ",
    r"\psi": "ψ",
    r"\omega": "ω",
    r"\Gamma": "Γ",
    r"\Delta": "Δ",
    r"\Theta": "Θ",
    r"\Lambda": "Λ",
    r"\Pi": "Π",
    r"\Sigma": "Σ",
    r"\Phi": "Φ",
    r"\Psi": "Ψ",
    r"\Omega": "Ω",
    r"\quad": "  ",
    r"\qquad": "   ",
    r"\,": " ",
    r"\;": " ",
    r"\:": " ",
    r"\!": "",
}

# Sort longest keys first so \rightarrow matches before \right, \leq before \le, etc.
_SYMBOL_KEYS = sorted(_LATEX_SYMBOLS.keys(), key=len, reverse=True)
_SYMBOL_RE = re.compile("|".join(re.escape(k) + (r"(?![a-zA-Z])" if k[1:].isalpha() else "") for k in _SYMBOL_KEYS))

_SUP_MAP = str.maketrans("0123456789+-=()nijkxyz", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾ⁿⁱʲᵏˣʸᶻ")
_SUB_MAP = str.maketrans("0123456789+-=()aeoxhklmnpstij", "₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎ₐₑₒₓₕₖₗₘₙₚₛₜᵢⱼ")
_SUP_OK = set("0123456789+-=()nijkxyz")
_SUB_OK = set("0123456789+-=()aeoxhklmnpstij")

# Validated math spans: $$...$$, \[...\], \(...\), or $...$ (excluding currency like $50 or $100.50)
_MATH_SPAN_RE = re.compile(
    r"(\$\$[\s\S]+?\$\$|\\\[[\s\S]+?\\\]|\\\([\s\S]+?\\\)|\$(?!\s)(?!\d+(?:[.,]\d+)?(?:\s|$|[,.;:!?)])).*?(?<!\s)\$)"
)

_FRAC_RE = re.compile(r"\\d?frac\s*\{([^{}]*)\}\s*\{([^{}]*)\}")
_SQRT_RE = re.compile(r"\\sqrt\s*\{([^{}]*)\}")
_TEXT_WRAP_RE = re.compile(r"\\(?:text|mathrm|mathbf|mathit|operatorname|mathbb|mathcal|bf|rm)\s*\{([^{}]*)\}")
_LEFT_RIGHT_RE = re.compile(r"\\(?:left|right|big|Big|bigg|Bigg)\b\s*")
_FUNC_CMD_RE = re.compile(r"\\(sin|cos|tan|cot|sec|csc|ln|log|exp|lim|max|min|det|arg|deg)\b")


def _replace_symbols(expr: str) -> str:
    expr = _LEFT_RIGHT_RE.sub("", expr)
    expr = _FUNC_CMD_RE.sub(r"\1", expr)
    for _ in range(2):
        expr = _TEXT_WRAP_RE.sub(r"\1", expr)
    expr = _SYMBOL_RE.sub(lambda m: _LATEX_SYMBOLS[m.group(0)], expr)
    expr = re.sub(r"([∂∇])\s+([A-Za-z])", r"\1\2", expr)
    return expr


def _needs_parens(part: str) -> bool:
    s = part.strip()
    if len(s) <= 2:
        return False
    if (s.startswith("(") and s.endswith(")")) or (s.startswith("[") and s.endswith("]")):
        return False
    return any(ch in s for ch in (" ", "+", "-", "×", "·", "/"))


def _format_math_unicode(expr: str) -> str:
    s = _replace_symbols(expr.strip())
    # Up to 3 passes handle nested fractions like \frac{\partial}{\partial y}(\frac{1}{u})
    for _ in range(3):
        prev = s
        s = _SQRT_RE.sub(lambda m: f"√({m.group(1).strip()})" if len(m.group(1).strip()) > 1 else f"√{m.group(1).strip()}", s)

        def _frac_sub(m: re.Match[str]) -> str:
            num = m.group(1).strip()
            den = m.group(2).strip()
            n_s = f"({num})" if _needs_parens(num) else num
            d_s = f"({den})" if _needs_parens(den) else den
            return f"{n_s}/{d_s}"

        s = _FRAC_RE.sub(_frac_sub, s)
        if s == prev:
            break

    def _sup(m: re.Match[str]) -> str:
        val = (m.group(1) if m.group(1) is not None else m.group(2)).strip()
        if val and all(c in _SUP_OK for c in val):
            return val.translate(_SUP_MAP)
        return f"^({val})" if len(val) > 1 else f"^{val}"

    def _sub(m: re.Match[str]) -> str:
        val = (m.group(1) if m.group(1) is not None else m.group(2)).strip()
        if val and all(c in _SUB_OK for c in val):
            return val.translate(_SUB_MAP)
        return f"_{val}"

    s = re.sub(r"\^\{([^{}]+)\}|\^([A-Za-z0-9])", _sup, s)
    s = re.sub(r"_\{([^{}]+)\}|_([A-Za-z0-9])", _sub, s)
    s = s.replace("{", "").replace("}", "")
    s = re.sub(r"[ \t]{2,}", " ", s)
    return s.strip()


def latex_to_unicode(text: str) -> str:
    """Convert LaTeX math spans and stray LaTeX commands into clean readable Unicode."""
    raw = str(text or "")
    if not raw or ("$" not in raw and "\\" not in raw):
        return raw

    def _span_repl(m: re.Match[str]) -> str:
        token = m.group(1)
        if token.startswith("$$") and token.endswith("$$"):
            inner = token[2:-2]
        elif (token.startswith(r"\[") and token.endswith(r"\]")) or (token.startswith(r"\(") and token.endswith(r"\)")):
            inner = token[2:-2]
        elif token.startswith("$") and token.endswith("$"):
            inner = token[1:-1]
        else:
            inner = token
        return _format_math_unicode(inner)

    out = _MATH_SPAN_RE.sub(_span_repl, raw)
    # Also clean stray LaTeX commands outside $...$ (without touching snake_case or plain ^)
    if "\\" in out:
        for _ in range(2):
            out = _FRAC_RE.sub(lambda m: f"{m.group(1).strip()}/{m.group(2).strip()}", out)
            out = _SQRT_RE.sub(lambda m: f"√({m.group(1).strip()})", out)
        out = _replace_symbols(out)
    return out


def _format_math_html(expr: str) -> str:
    """Render a LaTeX math expression as crisp offline HTML with stacked fractions."""
    # Escape HTML first so user/model angle brackets never break markup
    s = html.escape(expr.strip(), quote=False)
    s = _replace_symbols(s)

    for _ in range(3):
        prev = s
        s = _SQRT_RE.sub(lambda m: f"√({m.group(1).strip()})", s)
        s = _FRAC_RE.sub(
            lambda m: f'<span class="frac"><span class="num">{m.group(1).strip()}</span><span class="den">{m.group(2).strip()}</span></span>',
            s,
        )
        if s == prev:
            break

    s = re.sub(r"\^\{([^{}]+)\}|\^([A-Za-z0-9])", lambda m: f"<sup>{(m.group(1) or m.group(2)).strip()}</sup>", s)
    s = re.sub(r"_\{([^{}]+)\}|_([A-Za-z0-9])", lambda m: f"<sub>{(m.group(1) or m.group(2)).strip()}</sub>", s)
    s = s.replace("{", "").replace("}", "")
    return s.strip()


def _inline_md_to_html(line: str) -> str:
    """Convert inline Markdown + math spans to safe HTML."""
    placeholders: list[str] = []

    def _stash(fragment: str) -> str:
        idx = len(placeholders)
        placeholders.append(fragment)
        return f"\x00PH{idx}\x00"

    # 1. Stash inline code first so math/markdown inside backticks stays untouched
    def _code_repl(m: re.Match[str]) -> str:
        return _stash(f"<code>{html.escape(m.group(1))}</code>")

    s = re.sub(r"`([^`]+)`", _code_repl, line)

    # 2. Stash math spans
    def _math_repl(m: re.Match[str]) -> str:
        tok = m.group(1)
        is_display = tok.startswith("$$") or tok.startswith(r"\[")
        inner = tok[2:-2] if (is_display or tok.startswith(r"\(")) else tok[1:-1]
        rendered = _format_math_html(inner)
        if is_display:
            return _stash(f'<div class="math-block" dir="ltr">{rendered}</div>')
        return _stash(f'<span class="math-inline" dir="ltr">{rendered}</span>')

    s = _MATH_SPAN_RE.sub(_math_repl, s)

    # 3. Escape remaining plain text and apply bold/italic
    s = html.escape(s, quote=False)
    s = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", s)
    s = re.sub(r"(?<!\*)\*([^*]+)\*(?!\*)", r"<em>\1</em>", s)

    # 4. Also convert stray LaTeX symbols if written outside $...$
    if "\\" in s:
        s = _replace_symbols(s)

    for idx, frag in enumerate(placeholders):
        s = s.replace(f"\x00PH{idx}\x00", frag)
    return s


def markdown_to_html(title: str, content: str) -> str:
    """Convert Markdown + LaTeX math into clean semantic HTML body tags for A4 PDF printing."""
    blocks: list[str] = []
    clean_title = str(title or "").strip()
    raw_lines = str(content or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")

    # Add top H1 from title unless content already begins with an H1 heading
    first_nonempty = next((ln.strip() for ln in raw_lines if ln.strip()), "")
    if clean_title and not first_nonempty.startswith("# "):
        blocks.append(f'<h1 dir="auto">{_inline_md_to_html(clean_title)}</h1>')

    i = 0
    n = len(raw_lines)
    while i < n:
        line = raw_lines[i]
        stripped = line.strip()
        if not stripped:
            i += 1
            continue

        # Multi-line display math block $$ ... $$ or \[ ... \]
        if stripped in {"$$", r"\["} or (stripped.startswith("$$") and not stripped.endswith("$$")):
            end_tok = "$$" if stripped.startswith("$$") else r"\]"
            math_lines = [stripped[2:]] if len(stripped) > 2 else []
            i += 1
            while i < n:
                cur = raw_lines[i].strip()
                if cur.endswith(end_tok):
                    if len(cur) > len(end_tok):
                        math_lines.append(cur[: -len(end_tok)])
                    i += 1
                    break
                math_lines.append(cur)
                i += 1
            blocks.append(f'<div class="math-block" dir="ltr">{_format_math_html(" ".join(math_lines))}</div>')
            continue

        # Fenced code block ```...```
        if stripped.startswith("```"):
            code_lines: list[str] = []
            i += 1
            while i < n and not raw_lines[i].strip().startswith("```"):
                code_lines.append(raw_lines[i])
                i += 1
            if i < n:
                i += 1
            blocks.append(f'<pre dir="ltr"><code>{html.escape(chr(10).join(code_lines))}</code></pre>')
            continue

        # Horizontal rule
        if re.match(r"^(?:-{3,}|\*{3,}|_{3,})$", stripped):
            blocks.append("<hr>")
            i += 1
            continue

        # Headings
        hm = re.match(r"^(#{1,3})\s+(.+)$", stripped)
        if hm:
            lvl = len(hm.group(1))
            blocks.append(f'<h{lvl} dir="auto">{_inline_md_to_html(hm.group(2).strip())}</h{lvl}>')
            i += 1
            continue

        # Markdown table
        if stripped.startswith("|") and stripped.endswith("|") and i + 1 < n and re.match(r"^\|[\s:\-|]+\|$", raw_lines[i + 1].strip()):
            hdr_cells = [c.strip() for c in stripped.strip("|").split("|")]
            i += 2
            rows_html = ["<tr>" + "".join(f"<th>{_inline_md_to_html(c)}</th>" for c in hdr_cells) + "</tr>"]
            while i < n and raw_lines[i].strip().startswith("|") and raw_lines[i].strip().endswith("|"):
                cells = [c.strip() for c in raw_lines[i].strip().strip("|").split("|")]
                rows_html.append("<tr>" + "".join(f"<td>{_inline_md_to_html(c)}</td>" for c in cells) + "</tr>")
                i += 1
            blocks.append(f'<table dir="auto">{"".join(rows_html)}</table>')
            continue

        # Unordered list
        if re.match(r"^[-*•]\s+", stripped):
            items_html: list[str] = []
            while i < n and re.match(r"^\s*[-*•]\s+", raw_lines[i]):
                item_txt = re.sub(r"^\s*[-*•]\s+", "", raw_lines[i]).strip()
                items_html.append(f'<li dir="auto">{_inline_md_to_html(item_txt)}</li>')
                i += 1
            blocks.append(f'<ul>{"".join(items_html)}</ul>')
            continue

        # Ordered list
        if re.match(r"^\d+[.)]\s+", stripped):
            items_html = []
            while i < n and re.match(r"^\s*\d+[.)]\s+", raw_lines[i]):
                item_txt = re.sub(r"^\s*\d+[.)]\s+", "", raw_lines[i]).strip()
                items_html.append(f'<li dir="auto">{_inline_md_to_html(item_txt)}</li>')
                i += 1
            blocks.append(f'<ol>{"".join(items_html)}</ol>')
            continue

        # Normal paragraph (collect consecutive plain lines)
        para_lines = [stripped]
        i += 1
        while i < n:
            nxt = raw_lines[i].strip()
            if (
                not nxt
                or nxt.startswith("#")
                or nxt.startswith("```")
                or nxt.startswith("|")
                or nxt in {"$$", r"\["}
                or re.match(r"^(?:[-*•]\s+|\d+[.)]\s+|-{3,}$)", nxt)
            ):
                break
            para_lines.append(nxt)
            i += 1
        blocks.append(f'<p dir="auto">{"<br>".join(_inline_md_to_html(pl) for pl in para_lines)}</p>')

    return "\n".join(blocks)

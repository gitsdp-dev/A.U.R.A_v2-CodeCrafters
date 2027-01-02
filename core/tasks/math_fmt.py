"""core/tasks/math_fmt.py — LaTeX math parser & renderer for DOCX, ODT, and plain text.

Zero external dependencies. Converts LaTeX expressions such as:
    \\hat{H} = 4E_C(\\hat{n} - n_g)^2 - E_J \\cos\\hat{\\phi}
    x = \\frac{-b \\pm \\sqrt{b^2 - 4ac}}{2a}
    \\sum_{i=1}^{n} x_i^2

into:
    1. Native Microsoft Word OMML XML (<m:oMath> / <m:oMathPara>) so Word and
       LibreOffice render genuine textbook equations with hats, fractions,
       radicals, subscripts, superscripts, Greek symbols, and upright operators.
    2. Styled span lists (text, italic, bold, script="normal"|"sub"|"sup") for
       ODT/LibreOffice rich text and styled fallback runs.
    3. Clean Unicode math strings for plain-text Notepad and read-back checks.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any
from xml.etree import ElementTree as ET

# OpenXML namespaces
OMML_NS = "http://schemas.openxmlformats.org/officeDocument/2006/math"
WML_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"

# ── Symbol & operator tables ─────────────────────────────────────────────────

GREEK_AND_SYMBOLS: dict[str, str] = {
    # Lowercase Greek
    "alpha": "α", "beta": "β", "gamma": "γ", "delta": "δ",
    "epsilon": "ϵ", "varepsilon": "ε", "zeta": "ζ", "eta": "η",
    "theta": "θ", "vartheta": "ϑ", "iota": "ι", "kappa": "κ",
    "lambda": "λ", "mu": "μ", "nu": "ν", "xi": "ξ",
    "omicron": "ο", "pi": "π", "varpi": "ϖ", "rho": "ρ",
    "varrho": "ϱ", "sigma": "σ", "varsigma": "ς", "tau": "τ",
    "upsilon": "υ", "phi": "φ", "varphi": "ϕ", "chi": "χ",
    "psi": "ψ", "omega": "ω",
    # Uppercase Greek
    "Gamma": "Γ", "Delta": "Δ", "Theta": "Θ", "Lambda": "Λ",
    "Xi": "Ξ", "Pi": "Π", "Sigma": "Σ", "Upsilon": "Υ",
    "Phi": "Φ", "Psi": "Ψ", "Omega": "Ω",
    # Physics / calculus / special letters
    "hbar": "ℏ", "ell": "ℓ", "Re": "ℜ", "Im": "ℑ",
    "wp": "℘", "aleph": "ℵ", "nabla": "∇", "partial": "∂",
    "infty": "∞", "emptyset": "∅", "varnothing": "∅",
    # Operators & relations
    "pm": "±", "mp": "∓", "times": "×", "cdot": "·", "div": "÷",
    "ast": "∗", "star": "⋆", "circ": "∘", "bullet": "•",
    "oplus": "⊕", "ominus": "⊖", "otimes": "⊗", "odot": "⊙",
    "le": "≤", "leq": "≤", "ge": "≥", "geq": "≥",
    "ne": "≠", "neq": "≠", "approx": "≈", "equiv": "≡",
    "sim": "∼", "simeq": "≃", "cong": "≅", "propto": "∝",
    "ll": "≪", "gg": "≫", "doteq": "≐", "asymp": "≍",
    "parallel": "∥", "perp": "⊥", "mid": "∣",
    # Arrows
    "to": "→", "rightarrow": "→", "leftarrow": "←", "leftrightarrow": "↔",
    "Rightarrow": "⇒", "Leftarrow": "⇐", "Leftrightarrow": "⇔",
    "implies": "⟹", "iff": "⟺", "mapsto": "↦", "uparrow": "↑", "downarrow": "↓",
    # Set & logic
    "in": "∈", "notin": "∉", "ni": "∋", "subset": "⊂", "subseteq": "⊆",
    "supset": "⊃", "supseteq": "⊇", "cup": "∪", "cap": "∩",
    "setminus": "∖", "forall": "∀", "exists": "∃", "nexists": "∄",
    "neg": "¬", "land": "∧", "lor": "∨", "therefore": "∴", "because": "∵",
    # Big operators (also handled as n-ary / upright)
    "sum": "∑", "prod": "∏", "coprod": "∐",
    "int": "∫", "iint": "∬", "iiint": "∭", "oint": "∮",
    # Quantum / brackets / punctuation
    "langle": "⟨", "rangle": "⟩", "lceil": "⌈", "rceil": "⌉",
    "lfloor": "⌊", "rfloor": "⌋", "lbrace": "{", "rbrace": "}",
    "Vert": "‖", "vert": "|",
    "dagger": "†", "ddagger": "‡", "prime": "′",
    "dots": "…", "ldots": "…", "cdots": "⋯", "vdots": "⋮", "ddots": "⋱",
    "degree": "°", "angle": "∠", "triangle": "△", "square": "□",
    "quad": "  ", "qquad": "    ", ",": " ", ";": " ", ":": " ", "!": "",
}

UPRIGHT_OPERATORS = frozenset({
    "sin", "cos", "tan", "cot", "sec", "csc",
    "arcsin", "arccos", "arctan", "sinh", "cosh", "tanh",
    "log", "ln", "lg", "exp", "lim", "limsup", "liminf",
    "max", "min", "sup", "inf", "arg", "det", "dim", "ker",
    "deg", "gcd", "lcm", "hom", "mod", "Pr", "Tr", "tr", "diag",
    "erf", "erfc", "sgn", "rank",
})

# Combining marks for Unicode/ODT rendering and OMML m:accPr m:chr
ACCENT_COMBINING: dict[str, str] = {
    "hat": "\u0302",
    "widehat": "\u0302",
    "bar": "\u0304",
    "overline": "\u0304",
    "vec": "\u20d7",
    "tilde": "\u0303",
    "widetilde": "\u0303",
    "dot": "\u0307",
    "ddot": "\u0308",
    "check": "\u030c",
    "breve": "\u0306",
    "acute": "\u0301",
    "grave": "\u0300",
}

NARY_COMMANDS = frozenset({"sum", "prod", "coprod", "int", "iint", "iiint", "oint"})

_BIG_DELIM_COMMANDS = frozenset({"left", "right", "big", "Big", "bigg", "Bigg", "bigl", "bigr", "Bigl", "Bigr"})

_FONT_COMMANDS = {
    "mathbf": "bold",
    "boldsymbol": "bold",
    "bm": "bold",
    "mathrm": "upright",
    "text": "upright",
    "textrm": "upright",
    "operatorname": "upright",
    "mathit": "italic",
    "textit": "italic",
    "mathcal": "italic",
    "mathbb": "bold",
    "mathsf": "upright",
    "mathtt": "upright",
}

# Unicode super/sub maps for clean plain-text Notepad rendering
_UNICODE_SUP = str.maketrans(
    "0123456789+-=()niabcdefghjklmopqrstuvwxyz",
    "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾ⁿⁱᵃᵇᶜᵈᵉᶠᵍʰʲᵏˡᵐᵒᵖqʳˢᵗᵘᵛʷˣʸᶻ",
)
_UNICODE_SUB = str.maketrans(
    "0123456789+-=()aehijklmnoprstuvx",
    "₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎ₐₑₕᵢⱼₖₗₘₙₒₚᵣₛₜᵤᵥₓ",
)


def extract_equation_tag(latex: str) -> tuple[str, str]:
    """Strip \\tag{...} if present and return (cleaned_latex, tag_text)."""
    tag = ""

    def _repl(m):
        nonlocal tag
        tag = m.group(1).strip()
        return ""

    cleaned = re.sub(r"\\tag\*?\s*\{([^}]*)\}", _repl, str(latex or ""))
    # Also strip \label{...} which shouldn't print visibly
    cleaned = re.sub(r"\\label\s*\{[^}]*\}", "", cleaned)
    return cleaned.strip(), tag


def strip_math_delimiters(raw: str) -> str:
    """Remove surrounding $$, $, \\[, \\], \\(, \\), or equation environments."""
    s = str(raw or "").strip()
    env_m = re.match(r"^\\begin\{(?:equation|align|gather|displaymath)\*?\}([\s\S]*?)\\end\{(?:equation|align|gather|displaymath)\*?\}$", s)
    if env_m:
        return env_m.group(1).strip()
    if s.startswith("$$") and s.endswith("$$") and len(s) >= 4:
        return s[2:-2].strip()
    if s.startswith(r"\[") and s.endswith(r"\]") and len(s) >= 4:
        return s[2:-2].strip()
    if s.startswith(r"\(") and s.endswith(r"\)") and len(s) >= 4:
        return s[2:-2].strip()
    if s.startswith("$") and s.endswith("$") and len(s) >= 2:
        return s[1:-1].strip()
    return s


# ── Lightweight recursive LaTeX AST ──────────────────────────────────────────

@dataclass
class Node:
    kind: str  # seq|text|op|sym|accent|frac|sqrt|subsup|font|delim|raw
    value: str = ""
    children: list[Node] = field(default_factory=list)
    sub: Node | None = None
    sup: Node | None = None
    deg: Node | None = None
    left_d: str = ""
    right_d: str = ""
    style: str = ""  # normal | bold | upright | italic


class _Parser:
    def __init__(self, src: str) -> None:
        self.s = src
        self.i = 0
        self.n = len(src)

    def _skip_ws(self) -> None:
        while self.i < self.n and self.s[self.i] in " \t\r\n":
            self.i += 1

    def _read_cmd(self) -> str:
        # Assumes self.s[self.i] == '\\'
        self.i += 1
        if self.i >= self.n:
            return ""
        ch = self.s[self.i]
        if not ch.isalpha():
            self.i += 1
            return ch
        start = self.i
        while self.i < self.n and self.s[self.i].isalpha():
            self.i += 1
        return self.s[start:self.i]

    def _read_delim_char(self) -> str:
        self._skip_ws()
        if self.i >= self.n:
            return ""
        ch = self.s[self.i]
        if ch == "\\":
            cmd = self._read_cmd()
            if cmd == ".":
                return ""
            return GREEK_AND_SYMBOLS.get(cmd, cmd)
        self.i += 1
        return "" if ch == "." else ch

    def _read_text_arg(self) -> str:
        self._skip_ws()
        if self.i >= self.n:
            return ""
        if self.s[self.i] == "{":
            self.i += 1
            depth = 1
            start = self.i
            while self.i < self.n and depth > 0:
                if self.s[self.i] == "{":
                    depth += 1
                elif self.s[self.i] == "}":
                    depth -= 1
                    if depth == 0:
                        val = self.s[start:self.i]
                        self.i += 1
                        return val
                self.i += 1
            return self.s[start:]
        ch = self.s[self.i]
        self.i += 1
        return ch

    def _read_arg(self) -> Node:
        self._skip_ws()
        if self.i >= self.n:
            return Node("text", "")
        if self.s[self.i] == "{":
            self.i += 1
            node = self.parse(stop_at="}")
            if self.i < self.n and self.s[self.i] == "}":
                self.i += 1
            return node
        if self.s[self.i] == "\\":
            return self._parse_atom()
        ch = self.s[self.i]
        self.i += 1
        return Node("text", ch)

    def _parse_atom(self) -> Node:
        ch = self.s[self.i]
        if ch == "{":
            self.i += 1
            inner = self.parse(stop_at="}")
            if self.i < self.n and self.s[self.i] == "}":
                self.i += 1
            return inner

        if ch == "\\":
            cmd = self._read_cmd()
            if not cmd:
                return Node("text", "")
            if cmd in ("frac", "dfrac", "tfrac"):
                num = self._read_arg()
                den = self._read_arg()
                return Node("frac", children=[num, den])
            if cmd == "sqrt":
                self._skip_ws()
                deg = None
                if self.i < self.n and self.s[self.i] == "[":
                    self.i += 1
                    deg = self.parse(stop_at="]")
                    if self.i < self.n and self.s[self.i] == "]":
                        self.i += 1
                rad = self._read_arg()
                return Node("sqrt", children=[rad], deg=deg)
            if cmd in ACCENT_COMBINING:
                inner = self._read_arg()
                return Node("accent", value=cmd, children=[inner])
            if cmd in _FONT_COMMANDS:
                style = _FONT_COMMANDS[cmd]
                if cmd in ("text", "textrm", "operatorname"):
                    txt = self._read_text_arg()
                    return Node("font", value=txt, style=style)
                inner = self._read_arg()
                return Node("font", children=[inner], style=style)
            if cmd == "left":
                ld = self._read_delim_char()
                inner = self.parse(stop_at_right=True)
                rd = ""
                if self.i < self.n and self.s.startswith(r"\right", self.i):
                    self.i += len(r"\right")
                    rd = self._read_delim_char()
                return Node("delim", children=[inner], left_d=ld, right_d=rd)
            if cmd == "right":
                # Handled by caller
                return Node("text", "")
            if cmd in _BIG_DELIM_COMMANDS:
                return Node("text", "")
            if cmd in UPRIGHT_OPERATORS:
                return Node("op", value=cmd)
            if cmd in NARY_COMMANDS:
                return Node("sym", value=GREEK_AND_SYMBOLS[cmd])
            if cmd in ("\\", "newline"):
                return Node("text", "\n")
            if cmd in ("{", "}", "%", "$", "_", "#", "&"):
                return Node("text", cmd)
            if cmd in GREEK_AND_SYMBOLS:
                return Node("sym", value=GREEK_AND_SYMBOLS[cmd])
            # Unknown command: strip backslash gracefully rather than printing raw \cmd
            return Node("op" if len(cmd) > 1 else "text", value=cmd)

        if ch == "-":
            self.i += 1
            return Node("sym", value="−")  # proper mathematical minus U+2212
        self.i += 1
        return Node("text", ch)

    def parse(self, *, stop_at: str = "", stop_at_right: bool = False) -> Node:
        items: list[Node] = []
        while self.i < self.n:
            ch = self.s[self.i]
            if stop_at and ch == stop_at:
                break
            if stop_at_right and self.s.startswith(r"\right", self.i):
                break
            if ch in " \t\r\n":
                self._skip_ws()
                if items and items[-1].kind != "text" or (items and not items[-1].value.endswith(" ")):
                    items.append(Node("text", " "))
                continue
            if ch == "}":
                self.i += 1
                continue
            if ch in ("_", "^"):
                # Attach to previous node if present, else empty base
                base = items.pop() if items else Node("text", "")
                if base.kind == "text" and base.value == " " and items:
                    base = items.pop()
                sub = base.sub if base.kind == "subsup" else None
                sup = base.sup if base.kind == "subsup" else None
                target_base = base.children[0] if base.kind == "subsup" else base
                while self.i < self.n:
                    saved = self.i
                    self._skip_ws()
                    if self.i < self.n and self.s[self.i] in ("_", "^"):
                        op = self.s[self.i]
                        self.i += 1
                        arg = self._read_arg()
                        if op == "_":
                            sub = arg
                        else:
                            sup = arg
                    else:
                        # Restore pointer so trailing whitespace stays as a space token
                        self.i = saved
                        break
                items.append(Node("subsup", children=[target_base], sub=sub, sup=sup))
                continue

            atom = self._parse_atom()
            items.append(atom)

        # Collapse trailing/leading spaces inside sequences
        while items and items[0].kind == "text" and items[0].value == " ":
            items.pop(0)
        while items and items[-1].kind == "text" and items[-1].value == " ":
            items.pop()
        # Drop stray space directly before punctuation or after opening delimiters,
        # and ensure a clean space between upright operators (cos, sin) and their argument.
        cleaned: list[Node] = []
        for idx, node in enumerate(items):
            if node.kind == "text" and node.value == " ":
                prev_k = cleaned[-1].kind if cleaned else ""
                nxt_v = items[idx + 1].value if idx + 1 < len(items) else ""
                if nxt_v in (",", ".", ";", ":", ")", "]", "}"):
                    continue
                if prev_k in ("text",) and cleaned[-1].value in ("(", "[", "{"):
                    continue
            if (cleaned and cleaned[-1].kind == "op"
                    and node.kind not in ("text", "subsup")
                    or (cleaned and cleaned[-1].kind == "op" and node.kind == "text"
                        and node.value not in (" ", "(", "[", "{", "_", "^", ",", "."))):
                cleaned.append(Node("text", " "))
            cleaned.append(node)
        if len(cleaned) == 1:
            return cleaned[0]
        return Node("seq", children=cleaned)


def parse_latex(latex: str) -> Node:
    cleaned = strip_math_delimiters(latex)
    cleaned, _tag = extract_equation_tag(cleaned)
    # Normalize common spacing / aligned symbols
    cleaned = cleaned.replace("&=", " = ").replace("&", " ")
    return _Parser(cleaned).parse()


# ── 1. Styled spans (for ODT & fallback DOCX runs) ───────────────────────────

@dataclass
class MathSpan:
    text: str
    italic: bool = False
    bold: bool = False
    script: str = "normal"  # normal | sub | sup


def _combine_accent(base_text: str, combining: str) -> str:
    if not base_text:
        return combining
    if len(base_text) == 1:
        return base_text + combining
    # Put combining mark on the first letter/symbol (e.g. φ̂, Ĥ)
    return base_text[0] + combining + base_text[1:]


def _node_to_spans(node: Node, *, bold: bool = False, script: str = "normal",
                   force_upright: bool = False) -> list[MathSpan]:
    k = node.kind
    if k == "seq":
        out: list[MathSpan] = []
        for c in node.children:
            out.extend(_node_to_spans(c, bold=bold, script=script, force_upright=force_upright))
        return out
    if k == "text":
        t = node.value
        if not t:
            return []
        # Letters in math mode are conventionally italic unless inside \text / \mathrm / op
        is_it = (not force_upright) and any(ch.isalpha() for ch in t) and not t.isspace()
        if any(ch.isalpha() for ch in t) and not force_upright and not t.isspace():
            # Split digits/punctuation from letters cleanly so only letters are italicized
            spans: list[MathSpan] = []
            buf = ""
            buf_it: bool | None = None
            for ch in t:
                ch_it = ch.isalpha()
                if buf_it is None:
                    buf, buf_it = ch, ch_it
                elif ch_it == buf_it:
                    buf += ch
                else:
                    spans.append(MathSpan(buf, italic=buf_it, bold=bold, script=script))
                    buf, buf_it = ch, ch_it
            if buf:
                spans.append(MathSpan(buf, italic=bool(buf_it), bold=bold, script=script))
            return spans
        return [MathSpan(t, italic=is_it, bold=bold, script=script)]
    if k == "op":
        return [MathSpan(node.value, italic=False, bold=bold, script=script)]
    if k == "sym":
        is_greek = bool(node.value) and (
            "\u03b1" <= node.value <= "\u03f5" or node.value in ("ℏ", "ℓ")
        )
        return [MathSpan(node.value, italic=is_greek and not force_upright, bold=bold, script=script)]
    if k == "accent":
        comb = ACCENT_COMBINING.get(node.value, "\u0302")
        inner = _node_to_spans(node.children[0], bold=bold, script=script, force_upright=force_upright)
        if inner:
            inner[0] = MathSpan(
                _combine_accent(inner[0].text, comb),
                italic=inner[0].italic,
                bold=inner[0].bold,
                script=inner[0].script,
            )
            return inner
        return [MathSpan(comb, italic=False, bold=bold, script=script)]
    if k == "font":
        new_bold = bold or (node.style == "bold")
        new_up = force_upright or (node.style in ("upright", "bold"))
        if node.value:
            return [MathSpan(node.value, italic=(node.style == "italic"), bold=new_bold, script=script)]
        if node.children:
            return _node_to_spans(node.children[0], bold=new_bold, script=script, force_upright=new_up)
        return []
    if k == "frac":
        num = _node_to_spans(node.children[0], bold=bold, script=script, force_upright=force_upright)
        den = _node_to_spans(node.children[1], bold=bold, script=script, force_upright=force_upright)
        num_s = "".join(s.text for s in num).strip()
        den_s = "".join(s.text for s in den).strip()
        wrap_n = len(num_s) > 1 and any(op in num_s for op in ("+", "−", " "))
        wrap_d = len(den_s) > 1 and any(op in den_s for op in ("+", "−", " "))
        out: list[MathSpan] = []
        if wrap_n:
            out.append(MathSpan("(", italic=False, bold=bold, script=script))
        out.extend(num)
        if wrap_n:
            out.append(MathSpan(")", italic=False, bold=bold, script=script))
        out.append(MathSpan(" / ", italic=False, bold=bold, script=script))
        if wrap_d:
            out.append(MathSpan("(", italic=False, bold=bold, script=script))
        out.extend(den)
        if wrap_d:
            out.append(MathSpan(")", italic=False, bold=bold, script=script))
        return out
    if k == "sqrt":
        out = []
        if node.deg is not None:
            out.extend(_node_to_spans(node.deg, bold=bold, script="sup", force_upright=force_upright))
        out.append(MathSpan("√(", italic=False, bold=bold, script=script))
        out.extend(_node_to_spans(node.children[0], bold=bold, script=script, force_upright=force_upright))
        out.append(MathSpan(")", italic=False, bold=bold, script=script))
        return out
    if k == "delim":
        out = []
        if node.left_d:
            out.append(MathSpan(node.left_d, italic=False, bold=bold, script=script))
        out.extend(_node_to_spans(node.children[0], bold=bold, script=script, force_upright=force_upright))
        if node.right_d:
            out.append(MathSpan(node.right_d, italic=False, bold=bold, script=script))
        return out
    if k == "subsup":
        out = _node_to_spans(node.children[0], bold=bold, script=script, force_upright=force_upright)
        if node.sub is not None:
            out.extend(_node_to_spans(node.sub, bold=bold, script="sub", force_upright=force_upright))
        if node.sup is not None:
            out.extend(_node_to_spans(node.sup, bold=bold, script="sup", force_upright=force_upright))
        return out
    return []


def _merge_spans(spans: list[MathSpan]) -> list[MathSpan]:
    merged: list[MathSpan] = []
    for sp in spans:
        if not sp.text:
            continue
        if (merged and merged[-1].italic == sp.italic
                and merged[-1].bold == sp.bold
                and merged[-1].script == sp.script):
            merged[-1] = MathSpan(merged[-1].text + sp.text, sp.italic, sp.bold, sp.script)
        else:
            merged.append(sp)
    return merged


def latex_to_spans(latex: str) -> list[MathSpan]:
    """Convert LaTeX math into styled spans with real sub/superscript & italic flags."""
    return _merge_spans(_node_to_spans(parse_latex(latex)))


# ── 2. Plain Unicode math (for Notepad / TXT / search read-back) ─────────────

def latex_to_unicode(latex: str) -> str:
    """Convert LaTeX math into clean, readable Unicode text (no raw backslashes)."""
    spans = latex_to_spans(latex)
    parts: list[str] = []
    for sp in spans:
        t = sp.text
        if sp.script == "sup":
            if all(ch in "0123456789+-=()niabcdefghjklmopqrstuvwxyz" for ch in t):
                parts.append(t.translate(_UNICODE_SUP))
            else:
                parts.append(f"^({t})" if len(t) > 1 else f"^{t}")
        elif sp.script == "sub":
            if all(ch in "0123456789+-=()aehijklmnoprstuvx" for ch in t):
                parts.append(t.translate(_UNICODE_SUB))
            else:
                parts.append(f"_({t})" if len(t) > 1 else f"_{t}")
        else:
            parts.append(t)
    out = "".join(parts)
    out = re.sub(r"[ \t]{2,}", " ", out)
    # Tighten operator-to-math spacing nicely: "cos φ̂" stays clean, "( n̂ )" -> "(n̂)"
    out = re.sub(r"\(\s+", "(", out)
    out = re.sub(r"\s+\)", ")", out)
    return out.strip()


# ── 3. Native Microsoft Word OMML (<m:oMath> / <m:oMathPara>) ────────────────

def _m(tag: str) -> str:
    return f"{{{OMML_NS}}}{tag}"


def _w(tag: str) -> str:
    return f"{{{WML_NS}}}{tag}"


def _make_m_run(text: str, *, upright: bool = False, bold: bool = False) -> ET.Element:
    r = ET.Element(_m("r"))
    if upright or bold:
        rpr = ET.SubElement(r, _m("rPr"))
        if upright:
            ET.SubElement(rpr, _m("nor"))
        if bold:
            sty = ET.SubElement(rpr, _m("sty"))
            sty.set(_m("val"), "b" if upright else "bi")
    # Explicit Cambria Math font for consistent rendering across Word/LibreOffice
    wrpr = ET.SubElement(r, _w("rPr"))
    rfonts = ET.SubElement(wrpr, _w("rFonts"))
    rfonts.set(_w("ascii"), "Cambria Math")
    rfonts.set(_w("hAnsi"), "Cambria Math")
    if bold:
        ET.SubElement(wrpr, _w("b"))
    t = ET.SubElement(r, _m("t"))
    if text and (text[0].isspace() or text[-1].isspace()):
        t.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
    t.text = text
    return r


def _wrap_e(node: Node, *, upright: bool = False, bold: bool = False) -> ET.Element:
    e = ET.Element(_m("e"))
    for child in _node_to_omml_list(node, upright=upright, bold=bold):
        e.append(child)
    if len(e) == 0:
        e.append(_make_m_run(""))
    return e


def _node_to_omml_list(node: Node, *, upright: bool = False, bold: bool = False) -> list[ET.Element]:
    k = node.kind
    if k == "seq":
        out: list[ET.Element] = []
        for c in node.children:
            out.extend(_node_to_omml_list(c, upright=upright, bold=bold))
        return out
    if k == "text":
        return [_make_m_run(node.value, upright=upright, bold=bold)] if node.value else []
    if k == "op":
        return [_make_m_run(node.value, upright=True, bold=bold)]
    if k == "sym":
        return [_make_m_run(node.value, upright=upright, bold=bold)]
    if k == "font":
        new_up = upright or (node.style in ("upright", "bold"))
        new_b = bold or (node.style == "bold")
        if node.value:
            return [_make_m_run(node.value, upright=new_up, bold=new_b)]
        if node.children:
            return _node_to_omml_list(node.children[0], upright=new_up, bold=new_b)
        return []
    if k == "accent":
        acc = ET.Element(_m("acc"))
        acc_pr = ET.SubElement(acc, _m("accPr"))
        chr_el = ET.SubElement(acc_pr, _m("chr"))
        chr_el.set(_m("val"), ACCENT_COMBINING.get(node.value, "\u0302"))
        acc.append(_wrap_e(node.children[0], upright=upright, bold=bold))
        return [acc]
    if k == "frac":
        f = ET.Element(_m("f"))
        num = ET.SubElement(f, _m("num"))
        for el in _node_to_omml_list(node.children[0], upright=upright, bold=bold):
            num.append(el)
        den = ET.SubElement(f, _m("den"))
        for el in _node_to_omml_list(node.children[1], upright=upright, bold=bold):
            den.append(el)
        return [f]
    if k == "sqrt":
        rad = ET.Element(_m("rad"))
        rad_pr = ET.SubElement(rad, _m("radPr"))
        if node.deg is None:
            deg_hide = ET.SubElement(rad_pr, _m("degHide"))
            deg_hide.set(_m("val"), "1")
            ET.SubElement(rad, _m("deg"))
        else:
            deg = ET.SubElement(rad, _m("deg"))
            for el in _node_to_omml_list(node.deg, upright=upright, bold=bold):
                deg.append(el)
        rad.append(_wrap_e(node.children[0], upright=upright, bold=bold))
        return [rad]
    if k == "delim":
        d = ET.Element(_m("d"))
        dpr = ET.SubElement(d, _m("dPr"))
        beg = ET.SubElement(dpr, _m("begChr"))
        beg.set(_m("val"), node.left_d)
        end = ET.SubElement(dpr, _m("endChr"))
        end.set(_m("val"), node.right_d)
        d.append(_wrap_e(node.children[0], upright=upright, bold=bold))
        return [d]
    if k == "subsup":
        base = node.children[0]
        if node.sub is not None and node.sup is not None:
            el = ET.Element(_m("sSubSup"))
            el.append(_wrap_e(base, upright=upright, bold=bold))
            sub = ET.SubElement(el, _m("sub"))
            for c in _node_to_omml_list(node.sub, upright=upright, bold=bold):
                sub.append(c)
            sup = ET.SubElement(el, _m("sup"))
            for c in _node_to_omml_list(node.sup, upright=upright, bold=bold):
                sup.append(c)
            return [el]
        if node.sub is not None:
            el = ET.Element(_m("sSub"))
            el.append(_wrap_e(base, upright=upright, bold=bold))
            sub = ET.SubElement(el, _m("sub"))
            for c in _node_to_omml_list(node.sub, upright=upright, bold=bold):
                sub.append(c)
            return [el]
        if node.sup is not None:
            el = ET.Element(_m("sSup"))
            el.append(_wrap_e(base, upright=upright, bold=bold))
            sup = ET.SubElement(el, _m("sup"))
            for c in _node_to_omml_list(node.sup, upright=upright, bold=bold):
                sup.append(c)
            return [el]
        return _node_to_omml_list(base, upright=upright, bold=bold)
    return []


def latex_to_omml_lxml(latex: str, *, display: bool = False) -> Any:
    """Build an lxml OMML element (<m:oMath> or <m:oMathPara>) ready for python-docx."""
    from lxml import etree

    node = parse_latex(latex)
    omath = ET.Element(_m("oMath"))
    for child in _node_to_omml_list(node):
        omath.append(child)
    if len(omath) == 0:
        omath.append(_make_m_run(latex_to_unicode(latex)))
    if display:
        para = ET.Element(_m("oMathPara"))
        para.append(omath)
        root = para
    else:
        root = omath
    ET.register_namespace("m", OMML_NS)
    ET.register_namespace("w", WML_NS)
    xml_bytes = ET.tostring(root, encoding="utf-8")
    return etree.fromstring(xml_bytes)


def looks_like_latex_equation(line: str) -> bool:
    """Detect a standalone equation line that has LaTeX commands even without $$."""
    s = str(line or "").strip()
    if not s or len(s) > 280:
        return False
    # Must contain a LaTeX math command and '=' or math structure, and not look like prose
    if not re.search(r"\\(?:hat|frac|dfrac|sqrt|sum|int|prod|partial|nabla|hbar|phi|psi|alpha|beta|gamma|delta|theta|lambda|omega|sigma|cos|sin|exp|log|ln|vec|bar|tilde|langle|rangle)\b", s):
        return False
    # Reject lines that read like ordinary English sentences (too many plain words)
    plain_words = re.findall(r"\b[a-zA-Z]{4,}\b", re.sub(r"\\[a-zA-Z]+", "", s))
    return len(plain_words) <= 3 and ("=" in s or r"\frac" in s or r"\sum" in s or r"\int" in s)

"""core/tasks/document.py — native multi-format research document writer & verifier.

Writes complete, professionally formatted research documents directly in native
formats (no fragile simulated typing):
    - DOCX  (Microsoft Word / compatible) via python-docx
    - ODT   (LibreOffice Writer / Apache OpenOffice Writer) via OpenDocument 1.2 ZIP/XML
    - TXT   (Notepad / plain-text editors) with clean readable text hierarchy
    - MD    (Markdown archival copy)

Every generated file is verified by reading it back from disk to confirm:
    - it exists and is non-empty
    - expected headings / sections are present
    - the References section is preserved when required
    - content was not truncated relative to the draft

When the user asks to open the document in a specific editor, this module
locates the installed executable safely and launches it — preserving the saved
document and reporting truthfully if the editor is unavailable or fails to open.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape

from core import path_guard
from core.tasks import math_fmt

# Map editor aliases to (normalized_editor, preferred_format)
EDITOR_MAP: dict[str, tuple[str, str]] = {
    "word": ("word", "docx"),
    "microsoft word": ("word", "docx"),
    "ms word": ("word", "docx"),
    "winword": ("word", "docx"),
    "docx": ("word", "docx"),
    "libreoffice": ("libreoffice", "odt"),
    "libreoffice writer": ("libreoffice", "odt"),
    "libre office": ("libreoffice", "odt"),
    "writer": ("libreoffice", "odt"),
    "openoffice": ("openoffice", "odt"),
    "apache openoffice": ("openoffice", "odt"),
    "openoffice writer": ("openoffice", "odt"),
    "odt": ("libreoffice", "odt"),
    "notepad": ("notepad", "txt"),
    "notepad++": ("notepad++", "txt"),
    "text editor": ("notepad", "txt"),
    "txt": ("notepad", "txt"),
    "plain text": ("notepad", "txt"),
    "markdown": ("default", "md"),
    "md": ("default", "md"),
}


def resolve_destination(editor: str = "", fmt: str = "") -> tuple[str, str]:
    """Return (editor_name, file_ext) from user-facing editor/format hints."""
    raw_e = str(editor or "").strip().lower()
    raw_f = str(fmt or "").strip().lower().lstrip(".")
    if raw_e in EDITOR_MAP:
        ed, default_fmt = EDITOR_MAP[raw_e]
        if raw_f in ("docx", "odt", "txt", "md"):
            return ed, raw_f
        return ed, default_fmt
    if raw_f in ("docx", "odt", "txt", "md"):
        return ("default", raw_f)
    for key, val in EDITOR_MAP.items():
        if key in raw_e and len(key) >= 4:
            return val
    return ("default", "docx")


def _slug(text: str) -> str:
    s = re.sub(r"[^\w\-]+", "-", str(text or "").lower(), flags=re.UNICODE).strip("-")
    return s[:48].strip("-") or "research-report"


def _unique_path(directory: Path, stem: str, ext: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    candidate = directory / f"{stem}.{ext}"
    if not candidate.exists():
        return candidate
    for idx in range(2, 200):
        alt = directory / f"{stem}-{idx}.{ext}"
        if not alt.exists():
            return alt
    return directory / f"{stem}-{int(time.time())}.{ext}"


def _safe_output_dir(requested_dir: str | Path | None, fallback_dir: Path) -> Path:
    if not requested_dir:
        fallback_dir.mkdir(parents=True, exist_ok=True)
        return fallback_dir
    try:
        resolved, _protected = path_guard.validate_operation_path(requested_dir, "create")
        resolved.mkdir(parents=True, exist_ok=True)
        return resolved
    except Exception:
        fallback_dir.mkdir(parents=True, exist_ok=True)
        return fallback_dir


# ── Markdown block parser ────────────────────────────────────────────────────

@dataclass
class Block:
    kind: str  # h1 | h2 | h3 | p | ul | ol | quote | callout | code | math | table | hr
    text: str = ""
    items: list[str] = field(default_factory=list)
    rows: list[list[str]] = field(default_factory=list)
    meta: str = ""  # equation tag, callout label, etc.


_CALLOUT_RE = re.compile(
    r"^\s*\*\*(Definition|Theorem|Lemma|Corollary|Proposition|Axiom|Law|Principle|Key Takeaway|Important|Note|Example|Worked Example|Solution|Summary|Warning)\s*:?\*\*\s*:?\s*(.+)$",
    re.IGNORECASE,
)


def _split_table_row(line: str) -> list[str]:
    stripped = line.strip().strip("|")
    return [cell.strip() for cell in stripped.split("|")]


def _is_table_sep(line: str) -> bool:
    stripped = line.strip()
    if "|" not in stripped:
        return False
    cells = _split_table_row(stripped)
    return bool(cells) and all(re.match(r"^:?-{2,}:?$", c.replace(" ", "")) for c in cells if c)

_DISPLAY_MATH_SPLIT_RE = re.compile(
    r"(\$\$[\s\S]+?\$\$|\\\[[\s\S]+?\\\]|\\begin\{(?:equation|align|gather|displaymath)\*?\}[\s\S]+?\\end\{(?:equation|align|gather|displaymath)\*?\})"
)


def _split_embedded_display_math(paragraph_text: str) -> list[Block]:
    """Split a paragraph containing $$...$$ or \\[...\\] into separate prose & math blocks."""
    parts = _DISPLAY_MATH_SPLIT_RE.split(paragraph_text)
    if len(parts) == 1:
        return [Block("p", paragraph_text)]
    out: list[Block] = []
    for part in parts:
        chunk = part.strip()
        if not chunk:
            continue
        if _DISPLAY_MATH_SPLIT_RE.fullmatch(chunk):
            cleaned, tag = math_fmt.extract_equation_tag(math_fmt.strip_math_delimiters(chunk))
            if cleaned:
                out.append(Block("math", cleaned, meta=tag))
        else:
            out.append(Block("p", chunk))
    return out


def parse_markdown(text: str) -> list[Block]:
    """Parse structured Markdown (including display math & callouts) into blocks."""
    lines = str(text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    blocks: list[Block] = []
    i = 0
    n = len(lines)

    while i < n:
        line = lines[i]
        stripped = line.strip()

        if not stripped:
            i += 1
            continue

        # Multi-line or single-line display math: $$, \[, \begin{equation|align|gather}
        if stripped.startswith("$$"):
            if stripped.endswith("$$") and len(stripped) > 4:
                cleaned, tag = math_fmt.extract_equation_tag(stripped[2:-2].strip())
                if cleaned:
                    blocks.append(Block("math", cleaned, meta=tag))
                i += 1
                continue
            buf: list[str] = []
            rest = stripped[2:].strip()
            if rest:
                buf.append(rest)
            i += 1
            while i < n:
                ln = lines[i].strip()
                if ln.endswith("$$"):
                    before = ln[:-2].strip()
                    if before:
                        buf.append(before)
                    i += 1
                    break
                buf.append(ln)
                i += 1
            cleaned, tag = math_fmt.extract_equation_tag("\n".join(buf).strip())
            if cleaned:
                blocks.append(Block("math", cleaned, meta=tag))
            continue

        if stripped.startswith(r"\["):
            if stripped.endswith(r"\]") and len(stripped) > 4:
                cleaned, tag = math_fmt.extract_equation_tag(stripped[2:-2].strip())
                if cleaned:
                    blocks.append(Block("math", cleaned, meta=tag))
                i += 1
                continue
            buf = []
            rest = stripped[2:].strip()
            if rest:
                buf.append(rest)
            i += 1
            while i < n:
                ln = lines[i].strip()
                if ln.endswith(r"\]"):
                    before = ln[:-2].strip()
                    if before:
                        buf.append(before)
                    i += 1
                    break
                buf.append(ln)
                i += 1
            cleaned, tag = math_fmt.extract_equation_tag("\n".join(buf).strip())
            if cleaned:
                blocks.append(Block("math", cleaned, meta=tag))
            continue

        env_open = re.match(r"^\\begin\{(equation|align|gather|displaymath)\*?\}", stripped)
        if env_open:
            env_name = env_open.group(1)
            buf = [stripped]
            if rf"\end{{{env_name}" in stripped:
                i += 1
            else:
                i += 1
                while i < n:
                    buf.append(lines[i].strip())
                    if rf"\end{{{env_name}" in lines[i]:
                        i += 1
                        break
                    i += 1
            raw_env = math_fmt.strip_math_delimiters("\n".join(buf))
            cleaned, tag = math_fmt.extract_equation_tag(raw_env)
            if cleaned:
                blocks.append(Block("math", cleaned, meta=tag))
            continue

        # Fenced code or equation block
        if stripped.startswith("```"):
            lang = stripped[3:].strip().lower()
            buf = []
            i += 1
            while i < n and not lines[i].strip().startswith("```"):
                buf.append(lines[i])
                i += 1
            i += 1  # skip closing fence
            content = "\n".join(buf).strip()
            if lang in ("latex", "math", "tex") and content:
                cleaned, tag = math_fmt.extract_equation_tag(math_fmt.strip_math_delimiters(content))
                blocks.append(Block("math", cleaned, meta=tag))
            elif not lang and content.startswith(("$$", r"\[")) and content.endswith(("$$", r"\]")):
                cleaned, tag = math_fmt.extract_equation_tag(math_fmt.strip_math_delimiters(content))
                blocks.append(Block("math", cleaned, meta=tag))
            else:
                blocks.append(Block("code", "\n".join(buf)))
            continue

        # Standalone equation line written with LaTeX commands (even without $$)
        if math_fmt.looks_like_latex_equation(stripped):
            cleaned, tag = math_fmt.extract_equation_tag(stripped)
            blocks.append(Block("math", cleaned, meta=tag))
            i += 1
            continue

        # Horizontal rule
        if re.match(r"^(?:---+|\*\*\*+|___+)$", stripped):
            blocks.append(Block("hr"))
            i += 1
            continue

        # Headings
        hm = re.match(r"^(#{1,4})\s+(.+?)\s*#*$", stripped)
        if hm:
            level = min(3, len(hm.group(1)))
            blocks.append(Block(f"h{level}", hm.group(2).strip()))
            i += 1
            continue

        # Callout / formal math-note box (**Definition:** ..., **Theorem:** ..., **Example:** ...)
        cm = _CALLOUT_RE.match(stripped)
        if cm:
            blocks.append(Block("callout", cm.group(2).strip(), meta=cm.group(1).strip()))
            i += 1
            continue

        # Table
        if "|" in stripped and i + 1 < n and _is_table_sep(lines[i + 1]):
            rows = [_split_table_row(stripped)]
            i += 2
            while i < n and lines[i].strip() and "|" in lines[i]:
                rows.append(_split_table_row(lines[i]))
                i += 1
            blocks.append(Block("table", rows=rows))
            continue

        # Blockquote
        if stripped.startswith(">"):
            qbuf: list[str] = []
            while i < n and lines[i].strip().startswith(">"):
                qbuf.append(re.sub(r"^>\s?", "", lines[i].strip()))
                i += 1
            qtext = " ".join(qbuf)
            qcm = _CALLOUT_RE.match(qtext)
            if qcm:
                blocks.append(Block("callout", qcm.group(2).strip(), meta=qcm.group(1).strip()))
            else:
                blocks.append(Block("quote", qtext))
            continue

        # Bullet list
        if re.match(r"^[-*+]\s+", stripped):
            items: list[str] = []
            while i < n and re.match(r"^\s*[-*+]\s+", lines[i]):
                items.append(re.sub(r"^\s*[-*+]\s+", "", lines[i]).strip())
                i += 1
            blocks.append(Block("ul", items=items))
            continue

        # Numbered list
        if re.match(r"^\d+[.)]\s+", stripped):
            items = []
            while i < n and re.match(r"^\s*\d+[.)]\s+", lines[i]):
                items.append(re.sub(r"^\s*\d+[.)]\s+", "", lines[i]).strip())
                i += 1
            blocks.append(Block("ol", items=items))
            continue

        # Paragraph (join contiguous non-structural lines, then split any embedded display math)
        pbuf = [stripped]
        i += 1
        while i < n:
            nxt = lines[i].strip()
            if (not nxt or nxt.startswith(("#", "```", ">", "---", "***", "$$", r"\[", r"\begin{"))
                    or re.match(r"^[-*+]\s+", nxt)
                    or re.match(r"^\d+[.)]\s+", nxt)
                    or _CALLOUT_RE.match(nxt)
                    or math_fmt.looks_like_latex_equation(nxt)
                    or ("|" in nxt and i + 1 < n and _is_table_sep(lines[i + 1]))):
                break
            pbuf.append(nxt)
            i += 1
        blocks.extend(_split_embedded_display_math(" ".join(pbuf)))

    return blocks


def _is_inline_math_content(expr: str) -> bool:
    """Guard against mistaking currency pairs like '$50 and $100' for inline math."""
    s = expr.strip()
    if not s:
        return False
    if "\\" in s or any(ch in s for ch in ("_", "^", "=", "+", "-", "×", "÷", "±", "·", "<", ">")):
        return True
    if re.search(r"[a-zA-Zα-ωΑ-Ω]", s) and len(s) <= 40:
        return True
    return False


def _strip_inline_md(text: str) -> str:
    """Convert inline Markdown & math to clean readable Unicode plain text."""
    t = str(text or "")
    t = re.sub(r"\\\((.+?)\\\)", lambda m: math_fmt.latex_to_unicode(m.group(1)), t)
    t = re.sub(
        r"\$\$([\s\S]+?)\$\$",
        lambda m: math_fmt.latex_to_unicode(m.group(1)),
        t,
    )
    t = re.sub(
        r"(?<!\$)\$(?!\s)([^$\n]+?)(?<!\s)\$(?!\$)",
        lambda m: math_fmt.latex_to_unicode(m.group(1)) if _is_inline_math_content(m.group(1)) else m.group(0),
        t,
    )
    t = re.sub(r"\[([^\]]+)\]\((https?://[^)]+)\)", r"\1 (\2)", t)
    t = re.sub(r"\*\*\*(.+?)\*\*\*", r"\1", t)
    t = re.sub(r"\*\*(.+?)\*\*", r"\1", t)
    t = re.sub(r"__(.+?)__", r"\1", t)
    t = re.sub(r"(?<!\*)\*(?!\s)(.+?)(?<!\s)\*(?!\*)", r"\1", t)
    t = re.sub(r"`([^`]+)`", lambda m: (
        math_fmt.latex_to_unicode(m.group(1))
        if math_fmt.looks_like_latex_equation(m.group(1)) or (m.group(1).strip().startswith("$$") and m.group(1).strip().endswith("$$"))
        else m.group(1)
    ), t)
    t = re.sub(r"</?(?:sup|sub)>", "", t, flags=re.IGNORECASE)
    return t


_INLINE_TOKEN_RE = re.compile(
    r"(\\\([\s\S]+?\\\)"                                 # \(...\) inline math
    r"|\$\$[\s\S]+?\$\$"                                 # $$...$$ stray inline math
    r"|(?<!\$)\$(?!\s)[^$\n]+?(?<!\s)\$(?!\$)"           # $...$ inline math
    r"|\*\*\*[^*]+\*\*\*"                                # ***bold italic***
    r"|\*\*[^*]+\*\*"                                    # **bold**
    r"|__[^_]+__"                                        # __bold__
    r"|`[^`]+`"                                          # `code`
    r"|<sup>[^<]+</sup>"                                 # <sup>...</sup>
    r"|<sub>[^<]+</sub>"                                 # <sub>...</sub>
    r"|\[[^\]]+\]\(https?://[^)]+\)"                     # [text](url)
    r"|\*(?!\s)[^*]+(?<!\s)\*)"                          # *italic*
    ,
    re.IGNORECASE,
)


def _tokenize_inline(text: str) -> list[tuple[str, str]]:
    """Return list of (kind, payload) tokens for DOCX/ODT rich rendering."""
    tokens: list[tuple[str, str]] = []
    pos = 0
    src = str(text or "")
    for m in _INLINE_TOKEN_RE.finditer(src):
        if m.start() > pos:
            tokens.append(("text", src[pos:m.start()]))
        tok = m.group(0)
        if tok.startswith(r"\(") and tok.endswith(r"\)"):
            tokens.append(("math", tok[2:-2].strip()))
        elif tok.startswith("$$") and tok.endswith("$$") and len(tok) >= 4:
            tokens.append(("math", tok[2:-2].strip()))
        elif tok.startswith("$") and tok.endswith("$") and len(tok) >= 2:
            expr = tok[1:-1].strip()
            if _is_inline_math_content(expr):
                tokens.append(("math", expr))
            else:
                tokens.append(("text", tok))
        elif tok.startswith("***") and tok.endswith("***"):
            tokens.append(("bi", tok[3:-3]))
        elif (tok.startswith("**") and tok.endswith("**")) or (tok.startswith("__") and tok.endswith("__")):
            tokens.append(("b", tok[2:-2]))
        elif tok.startswith("`") and tok.endswith("`"):
            inner = tok[1:-1]
            if (inner.strip().startswith("$$") and inner.strip().endswith("$$")) or math_fmt.looks_like_latex_equation(inner):
                tokens.append(("math", math_fmt.strip_math_delimiters(inner)))
            else:
                tokens.append(("code", inner))
        elif tok.lower().startswith("<sup>"):
            tokens.append(("sup", tok[5:-6]))
        elif tok.lower().startswith("<sub>"):
            tokens.append(("sub", tok[5:-6]))
        elif tok.startswith("[") and "](" in tok:
            lm = re.match(r"^\[([^\]]+)\]\((https?://[^)]+)\)$", tok)
            if lm:
                tokens.append(("link", f"{lm.group(1)}\t{lm.group(2)}"))
            else:
                tokens.append(("text", tok))
        elif tok.startswith("*") and tok.endswith("*"):
            tokens.append(("i", tok[1:-1]))
        else:
            tokens.append(("text", tok))
        pos = m.end()
    if pos < len(src):
        tokens.append(("text", src[pos:]))
    return tokens


def _add_docx_math_inline(paragraph, latex: str, *, base_size=10.5, base_color=None) -> None:
    """Append a native Word OMML <m:oMath> equation inline, with styled Unicode fallback."""
    from docx.shared import Pt
    try:
        omml_el = math_fmt.latex_to_omml_lxml(latex, display=False)
        paragraph._p.append(omml_el)
        return
    except Exception:
        pass
    for sp in math_fmt.latex_to_spans(latex):
        r = paragraph.add_run(sp.text)
        r.font.name = "Cambria Math"
        r.font.size = Pt(base_size)
        r.italic = sp.italic
        r.bold = sp.bold
        if sp.script == "sub":
            r.font.subscript = True
        elif sp.script == "sup":
            r.font.superscript = True
        if base_color is not None:
            r.font.color.rgb = base_color


def _add_docx_inline_runs(paragraph, text: str, *, base_size=10.5, base_color=None,
                          default_bold: bool = False) -> None:
    from docx.shared import Pt, RGBColor

    for kind, val in _tokenize_inline(text):
        if kind == "math":
            _add_docx_math_inline(paragraph, val, base_size=base_size, base_color=base_color)
            continue
        if kind == "link":
            label, url = val.split("\t", 1)
            r = paragraph.add_run(f"{label} ({url})")
            r.font.name = "Calibri"
            r.font.size = Pt(base_size)
            r.font.color.rgb = RGBColor(0x1D, 0x4E, 0x89)
            r.bold = default_bold
            continue
        r = paragraph.add_run(val)
        if kind == "code":
            r.font.name = "Consolas"
            r.font.size = Pt(max(9.0, base_size - 1.0))
        else:
            r.font.name = "Calibri"
            r.font.size = Pt(base_size)
        if kind == "b":
            r.bold = True
        elif kind == "i":
            r.italic = True
            r.bold = default_bold
        elif kind == "bi":
            r.bold = True
            r.italic = True
        elif kind == "sup":
            r.font.superscript = True
            r.bold = default_bold
        elif kind == "sub":
            r.font.subscript = True
            r.bold = default_bold
        else:
            r.bold = default_bold
        if base_color is not None:
            r.font.color.rgb = base_color


def _word_count(text: str) -> int:
    return len(re.findall(r"\b\w+\b", str(text or "")))


# ── DOCX generator ───────────────────────────────────────────────────────────

def _add_page_number_field(paragraph) -> None:
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    for field_name, prefix in (("PAGE", "Page "), ("NUMPAGES", " of ")):
        pre = paragraph.add_run(prefix)
        pre.font.name = "Calibri"
        pre.font.size = __import__("docx.shared", fromlist=["Pt"]).Pt(8.5)
        fld_begin = OxmlElement("w:fldChar")
        fld_begin.set(qn("w:fldCharType"), "begin")
        instr = OxmlElement("w:instrText")
        instr.set(qn("xml:space"), "preserve")
        instr.text = f" {field_name} "
        fld_end = OxmlElement("w:fldChar")
        fld_end.set(qn("w:fldCharType"), "end")
        run = paragraph.add_run()
        run.font.name = "Calibri"
        run.font.size = __import__("docx.shared", fromlist=["Pt"]).Pt(8.5)
        run._r.append(fld_begin)
        run._r.append(instr)
        run._r.append(fld_end)


def _set_cell_shading(cell, hex_color: str) -> None:
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    tcPr = cell._tc.get_or_add_tcPr()
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"), hex_color.lstrip("#"))
    tcPr.append(shd)


def _set_cell_margins(cell, *, top=80, bottom=80, left=130, right=130) -> None:
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    tcPr = cell._tc.get_or_add_tcPr()
    tcMar = OxmlElement("w:tcMar")
    for side, val in (("top", top), ("bottom", bottom), ("left", left), ("right", right)):
        node = OxmlElement(f"w:{side}")
        node.set(qn("w:w"), str(val))
        node.set(qn("w:type"), "dxa")
        tcMar.append(node)
    tcPr.append(tcMar)


def _set_cell_borders(cell, *, top=None, bottom=None, left=None, right=None) -> None:
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    tcPr = cell._tc.get_or_add_tcPr()
    tcBorders = OxmlElement("w:tcBorders")
    for side, spec in (("top", top), ("bottom", bottom), ("left", left), ("right", right)):
        b = OxmlElement(f"w:{side}")
        if spec is None:
            b.set(qn("w:val"), "none")
        else:
            val, sz, color = spec
            b.set(qn("w:val"), val)
            b.set(qn("w:sz"), str(sz))
            b.set(qn("w:space"), "0")
            b.set(qn("w:color"), color.lstrip("#"))
        tcBorders.append(b)
    tcPr.append(tcBorders)


def _set_paragraph_bottom_border(paragraph, color: str = "CBD5E1", sz: int = 6, space: int = 3) -> None:
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    pPr = paragraph._p.get_or_add_pPr()
    pBdr = OxmlElement("w:pBdr")
    bottom = OxmlElement("w:bottom")
    bottom.set(qn("w:val"), "single")
    bottom.set(qn("w:sz"), str(sz))
    bottom.set(qn("w:space"), str(space))
    bottom.set(qn("w:color"), color.lstrip("#"))
    pBdr.append(bottom)
    pPr.append(pBdr)


def _set_row_cant_split(row) -> None:
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    trPr = row._tr.get_or_add_trPr()
    trPr.append(OxmlElement("w:cantSplit"))


def _set_row_header(row) -> None:
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    trPr = row._tr.get_or_add_trPr()
    trPr.append(OxmlElement("w:tblHeader"))


def _clear_table_borders(table) -> None:
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    tblPr = table._tbl.tblPr
    tblBorders = OxmlElement("w:tblBorders")
    for side in ("top", "left", "bottom", "right", "insideH", "insideV"):
        b = OxmlElement(f"w:{side}")
        b.set(qn("w:val"), "none")
        tblBorders.append(b)
    tblPr.append(tblBorders)


def _add_docx_display_equation(doc, latex: str, eq_label: str) -> None:
    """Add a centered formal textbook equation on its own line with equation number."""
    from docx.enum.table import WD_ALIGN_VERTICAL, WD_TABLE_ALIGNMENT
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.shared import Inches, Pt, RGBColor

    tbl = doc.add_table(rows=1, cols=2)
    tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
    tbl.autofit = False
    _clear_table_borders(tbl)
    row = tbl.rows[0]
    _set_row_cant_split(row)

    c_eq, c_num = row.cells[0], row.cells[1]
    c_eq.width = Inches(5.85)
    c_num.width = Inches(0.65)
    c_eq.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
    c_num.vertical_alignment = WD_ALIGN_VERTICAL.CENTER

    # Subtle formal math-note shading with crisp navy left accent bar
    _set_cell_shading(c_eq, "F5F7FA")
    _set_cell_shading(c_num, "F5F7FA")
    _set_cell_borders(c_eq, left=("single", 18, "14365D"), top=("single", 4, "E2E8F0"), bottom=("single", 4, "E2E8F0"))
    _set_cell_borders(c_num, top=("single", 4, "E2E8F0"), bottom=("single", 4, "E2E8F0"), right=("single", 4, "E2E8F0"))
    _set_cell_margins(c_eq, top=120, bottom=120, left=180, right=80)
    _set_cell_margins(c_num, top=120, bottom=120, left=40, right=120)

    pe = c_eq.paragraphs[0]
    pe.alignment = WD_ALIGN_PARAGRAPH.CENTER
    pe.paragraph_format.space_before = Pt(2)
    pe.paragraph_format.space_after = Pt(2)
    try:
        omml_para = math_fmt.latex_to_omml_lxml(latex, display=True)
        pe._p.append(omml_para)
    except Exception:
        for sp in math_fmt.latex_to_spans(latex):
            r = pe.add_run(sp.text)
            r.font.name = "Cambria Math"
            r.font.size = Pt(11.5)
            r.italic = sp.italic
            r.bold = sp.bold
            if sp.script == "sub":
                r.font.subscript = True
            elif sp.script == "sup":
                r.font.superscript = True

    pn = c_num.paragraphs[0]
    pn.alignment = WD_ALIGN_PARAGRAPH.RIGHT
    pn.paragraph_format.space_before = Pt(2)
    pn.paragraph_format.space_after = Pt(2)
    rn = pn.add_run(f"({eq_label})")
    rn.font.name = "Cambria"
    rn.font.size = Pt(10)
    rn.font.color.rgb = RGBColor(0x4A, 0x58, 0x68)

    # Small breathing space below the equation box before the next paragraph
    spacer = doc.add_paragraph()
    spacer.paragraph_format.space_before = Pt(0)
    spacer.paragraph_format.space_after = Pt(6)
    spacer.paragraph_format.line_spacing = 0.5


def _add_docx_callout(doc, label: str, text: str) -> None:
    """Add a tasteful shaded Definition / Theorem / Note / Example box."""
    from docx.enum.table import WD_TABLE_ALIGNMENT
    from docx.shared import Inches, Pt, RGBColor

    tbl = doc.add_table(rows=1, cols=1)
    tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
    tbl.autofit = False
    _clear_table_borders(tbl)
    row = tbl.rows[0]
    _set_row_cant_split(row)
    cell = row.cells[0]
    cell.width = Inches(6.5)
    _set_cell_shading(cell, "F1F5FA")
    _set_cell_borders(
        cell,
        left=("single", 18, "1D4E89"),
        top=("single", 4, "DCE6F2"),
        bottom=("single", 4, "DCE6F2"),
        right=("single", 4, "DCE6F2"),
    )
    _set_cell_margins(cell, top=100, bottom=100, left=160, right=140)
    p = cell.paragraphs[0]
    p.paragraph_format.space_before = Pt(0)
    p.paragraph_format.space_after = Pt(0)
    p.paragraph_format.line_spacing = 1.18
    lr = p.add_run(f"{label}: ")
    lr.bold = True
    lr.font.name = "Calibri"
    lr.font.size = Pt(10.2)
    lr.font.color.rgb = RGBColor(0x14, 0x36, 0x5D)
    _add_docx_inline_runs(p, text, base_size=10.2)

    spacer = doc.add_paragraph()
    spacer.paragraph_format.space_before = Pt(0)
    spacer.paragraph_format.space_after = Pt(5)
    spacer.paragraph_format.line_spacing = 0.5


def write_docx(path: Path, *, title: str, subtitle: str = "", markdown_body: str,
               metadata: dict | None = None, academic_break: bool = False) -> Path:
    """Create a publication-grade formatted DOCX with native OMML math equations."""
    from docx import Document
    from docx.enum.table import WD_TABLE_ALIGNMENT
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.shared import Inches, Pt, RGBColor

    meta = metadata or {}
    doc = Document()

    # Clean 1-inch margins & header/footer with page numbers
    section = doc.sections[0]
    section.top_margin = Inches(0.9)
    section.bottom_margin = Inches(0.85)
    section.left_margin = Inches(1.0)
    section.right_margin = Inches(1.0)
    section.different_first_page_header_footer = True

    header_p = section.header.paragraphs[0]
    header_p.text = (title or "Research Report")[:90]
    header_p.alignment = WD_ALIGN_PARAGRAPH.RIGHT
    if header_p.runs:
        header_p.runs[0].font.name = "Calibri"
        header_p.runs[0].font.size = Pt(8.5)
        header_p.runs[0].font.color.rgb = RGBColor(0x5A, 0x65, 0x73)

    footer_p = section.footer.paragraphs[0]
    footer_p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    _add_page_number_field(footer_p)

    # Normal style typography
    normal = doc.styles["Normal"]
    normal.font.name = "Calibri"
    normal.font.size = Pt(10.5)
    normal.font.color.rgb = RGBColor(0x1E, 0x24, 0x2B)
    normal.paragraph_format.space_after = Pt(6)
    normal.paragraph_format.line_spacing = 1.2

    navy = RGBColor(0x14, 0x36, 0x5D)
    steel = RGBColor(0x1D, 0x4E, 0x89)
    slate = RGBColor(0x4A, 0x58, 0x68)

    # Title & subtitle with crisp bottom accent rule
    tp = doc.add_paragraph()
    tp.paragraph_format.space_before = Pt(10 if not academic_break else 30)
    tp.paragraph_format.space_after = Pt(6)
    tr = tp.add_run(title or "Research Report")
    tr.bold = True
    tr.font.name = "Calibri"
    tr.font.size = Pt(23)
    tr.font.color.rgb = navy
    _set_paragraph_bottom_border(tp, color="14365D", sz=12, space=4)

    if subtitle:
        sp = doc.add_paragraph()
        sp.paragraph_format.space_before = Pt(4)
        sp.paragraph_format.space_after = Pt(8)
        sr = sp.add_run(subtitle)
        sr.italic = True
        sr.font.name = "Calibri"
        sr.font.size = Pt(12)
        sr.font.color.rgb = slate

    # Metadata bar
    meta_bits = []
    if meta.get("date"):
        meta_bits.append(f"Date: {meta['date']}")
    if meta.get("doc_type"):
        meta_bits.append(f"Type: {meta['doc_type'].replace('_', ' ').title()}")
    if meta.get("citation_style"):
        meta_bits.append(f"Citations: {str(meta['citation_style']).upper()}")
    if meta.get("source_summary"):
        meta_bits.append(meta["source_summary"])
    if meta_bits:
        mt = doc.add_table(rows=1, cols=1)
        mt.alignment = WD_TABLE_ALIGNMENT.CENTER
        mt.autofit = False
        _clear_table_borders(mt)
        mc = mt.rows[0].cells[0]
        mc.width = Inches(6.5)
        _set_cell_shading(mc, "F1F5F9")
        _set_cell_borders(mc, bottom=("single", 4, "CBD5E1"), top=("single", 4, "CBD5E1"))
        _set_cell_margins(mc, top=70, bottom=70, left=120, right=120)
        mp = mc.paragraphs[0]
        mp.paragraph_format.space_after = Pt(0)
        mr = mp.add_run("  |  ".join(meta_bits))
        mr.font.name = "Calibri"
        mr.font.size = Pt(9.2)
        mr.font.color.rgb = slate
        sp_meta = doc.add_paragraph()
        sp_meta.paragraph_format.space_after = Pt(8)
        sp_meta.paragraph_format.line_spacing = 0.5

    blocks = parse_markdown(markdown_body)
    headings = [b for b in blocks if b.kind in ("h1", "h2")]
    total_words = _word_count(markdown_body)

    # Table of contents for sufficiently long documents
    if len(headings) >= 5 or total_words >= 1000:
        toc_h = doc.add_heading("Contents", level=2)
        _set_paragraph_bottom_border(toc_h, color="CBD5E1", sz=4, space=2)
        for run in toc_h.runs:
            run.font.name = "Calibri"
            run.font.color.rgb = navy
        for h in headings:
            entry = doc.add_paragraph()
            entry.paragraph_format.space_after = Pt(2)
            entry.paragraph_format.left_indent = Inches(0.25 if h.kind == "h2" else 0.0)
            er = entry.add_run(_strip_inline_md(h.text))
            er.font.name = "Calibri"
            er.font.size = Pt(9.6)
            er.bold = (h.kind == "h1")
            er.font.color.rgb = navy if h.kind == "h1" else slate
        if academic_break:
            doc.add_page_break()

    seen_ref_break = False
    eq_counter = 0
    for b in blocks:
        if b.kind in ("h1", "h2", "h3"):
            low = b.text.strip().lower()
            if not seen_ref_break and low in ("references", "sources", "bibliography") and total_words >= 500:
                doc.add_page_break()
                seen_ref_break = True
            level = 1 if b.kind == "h1" else 2 if b.kind == "h2" else 3
            hp = doc.add_heading(_strip_inline_md(b.text), level=level)
            hp.paragraph_format.space_before = Pt(15 if level == 1 else 11 if level == 2 else 8)
            hp.paragraph_format.space_after = Pt(5 if level == 1 else 4)
            hp.paragraph_format.keep_with_next = True
            if level == 1:
                _set_paragraph_bottom_border(hp, color="CBD5E1", sz=6, space=2)
            for run in hp.runs:
                run.font.name = "Calibri"
                run.bold = True
                run.italic = (level == 3)
                run.font.color.rgb = navy if level == 1 else steel if level == 2 else slate
                run.font.size = Pt(14.5 if level == 1 else 12.0 if level == 2 else 10.6)
        elif b.kind == "math":
            eq_counter += 1
            eq_label = b.meta or str(eq_counter)
            _add_docx_display_equation(doc, b.text, eq_label)
        elif b.kind == "callout":
            _add_docx_callout(doc, b.meta or "Note", b.text)
        elif b.kind == "p":
            p = doc.add_paragraph()
            p.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
            p.paragraph_format.space_after = Pt(6.5)
            p.paragraph_format.line_spacing = 1.2
            _add_docx_inline_runs(p, b.text)
        elif b.kind == "ul":
            for item in b.items:
                p = doc.add_paragraph(style="List Bullet")
                p.paragraph_format.space_after = Pt(3)
                p.paragraph_format.line_spacing = 1.16
                _add_docx_inline_runs(p, item)
        elif b.kind == "ol":
            for item in b.items:
                p = doc.add_paragraph(style="List Number")
                p.paragraph_format.space_after = Pt(3)
                p.paragraph_format.line_spacing = 1.16
                _add_docx_inline_runs(p, item)
        elif b.kind == "quote":
            p = doc.add_paragraph()
            p.paragraph_format.left_indent = Inches(0.35)
            p.paragraph_format.space_before = Pt(4)
            p.paragraph_format.space_after = Pt(6)
            _add_docx_inline_runs(p, b.text, base_size=10.0, base_color=slate)
        elif b.kind == "code":
            p = doc.add_paragraph()
            p.paragraph_format.left_indent = Inches(0.25)
            p.paragraph_format.space_before = Pt(4)
            p.paragraph_format.space_after = Pt(6)
            r = p.add_run(b.text)
            r.font.name = "Consolas"
            r.font.size = Pt(9.2)
            r.font.color.rgb = RGBColor(0x1E, 0x24, 0x2B)
        elif b.kind == "table" and b.rows:
            cols = max(len(row) for row in b.rows)
            table = doc.add_table(rows=len(b.rows), cols=cols)
            table.alignment = WD_TABLE_ALIGNMENT.CENTER
            _clear_table_borders(table)
            for r_idx, row in enumerate(b.rows):
                _set_row_cant_split(table.rows[r_idx])
                if r_idx == 0:
                    _set_row_header(table.rows[r_idx])
                for c_idx in range(cols):
                    val = row[c_idx] if c_idx < len(row) else ""
                    cell = table.cell(r_idx, c_idx)
                    cell.text = ""
                    _set_cell_margins(cell, top=80, bottom=80, left=110, right=110)
                    if r_idx == 0:
                        _set_cell_shading(cell, "14365D")
                        _set_cell_borders(cell, bottom=("single", 8, "14365D"))
                    else:
                        if r_idx % 2 == 0:
                            _set_cell_shading(cell, "F6F8FB")
                        _set_cell_borders(cell, bottom=("single", 4, "CBD5E1"))
                    cp = cell.paragraphs[0]
                    cp.paragraph_format.space_after = Pt(0)
                    _add_docx_inline_runs(
                        cp,
                        val,
                        base_size=9.6,
                        base_color=RGBColor(0xFF, 0xFF, 0xFF) if r_idx == 0 else None,
                        default_bold=(r_idx == 0),
                    )
            sp_tbl = doc.add_paragraph()
            sp_tbl.paragraph_format.space_after = Pt(6)
            sp_tbl.paragraph_format.line_spacing = 0.5
        elif b.kind == "hr":
            p = doc.add_paragraph()
            p.paragraph_format.space_before = Pt(4)
            p.paragraph_format.space_after = Pt(6)
            _set_paragraph_bottom_border(p, color="CBD5E1", sz=6, space=2)

    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(path))
    return path


# ── ODT generator (pure stdlib OpenDocument 1.2) ─────────────────────────────

_ODT_MANIFEST = """<?xml version="1.0" encoding="UTF-8"?>
<manifest:manifest xmlns:manifest="urn:oasis:names:tc:opendocument:xmlns:manifest:1.0" manifest:version="1.2">
  <manifest:file-entry manifest:full-path="/" manifest:media-type="application/vnd.oasis.opendocument.text"/>
  <manifest:file-entry manifest:full-path="content.xml" manifest:media-type="text/xml"/>
  <manifest:file-entry manifest:full-path="styles.xml" manifest:media-type="text/xml"/>
  <manifest:file-entry manifest:full-path="meta.xml" manifest:media-type="text/xml"/>
</manifest:manifest>"""

_ODT_STYLES = """<?xml version="1.0" encoding="UTF-8"?>
<office:document-styles
  xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0"
  xmlns:style="urn:oasis:names:tc:opendocument:xmlns:style:1.0"
  xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0"
  xmlns:fo="urn:oasis:names:tc:opendocument:xmlns:xsl-fo-compatible:1.0"
  office:version="1.2">
  <office:styles>
    <style:style style:name="Standard" style:family="paragraph" style:class="text">
      <style:paragraph-properties fo:margin-bottom="0.2cm" fo:line-height="120%" fo:text-align="justify"/>
      <style:text-properties style:font-name="Liberation Sans" fo:font-size="10.5pt" fo:color="#1e242b"/>
    </style:style>
    <style:style style:name="Title" style:family="paragraph" style:parent-style-name="Standard">
      <style:paragraph-properties fo:margin-top="0.4cm" fo:margin-bottom="0.2cm" fo:text-align="start" fo:border-bottom="1.5pt solid #14365d" fo:padding-bottom="0.12cm"/>
      <style:text-properties fo:font-size="23pt" fo:font-weight="bold" fo:color="#14365d"/>
    </style:style>
    <style:style style:name="Subtitle" style:family="paragraph" style:parent-style-name="Standard">
      <style:paragraph-properties fo:margin-bottom="0.25cm" fo:text-align="start"/>
      <style:text-properties fo:font-size="12pt" fo:font-style="italic" fo:color="#4a5868"/>
    </style:style>
    <style:style style:name="Meta" style:family="paragraph" style:parent-style-name="Standard">
      <style:paragraph-properties fo:margin-bottom="0.4cm" fo:text-align="start"/>
      <style:text-properties fo:font-size="9.5pt" fo:color="#4a5868"/>
    </style:style>
    <style:style style:name="Heading_1" style:display-name="Heading 1" style:family="paragraph" style:parent-style-name="Standard">
      <style:paragraph-properties fo:margin-top="0.5cm" fo:margin-bottom="0.16cm" fo:text-align="start" fo:keep-with-next="always" fo:border-bottom="0.75pt solid #cbd5e1" fo:padding-bottom="0.06cm"/>
      <style:text-properties fo:font-size="14.5pt" fo:font-weight="bold" fo:color="#14365d"/>
    </style:style>
    <style:style style:name="Heading_2" style:display-name="Heading 2" style:family="paragraph" style:parent-style-name="Standard">
      <style:paragraph-properties fo:margin-top="0.35cm" fo:margin-bottom="0.12cm" fo:text-align="start" fo:keep-with-next="always"/>
      <style:text-properties fo:font-size="12pt" fo:font-weight="bold" fo:color="#1d4e89"/>
    </style:style>
    <style:style style:name="Heading_3" style:display-name="Heading 3" style:family="paragraph" style:parent-style-name="Standard">
      <style:paragraph-properties fo:margin-top="0.24cm" fo:margin-bottom="0.1cm" fo:text-align="start" fo:keep-with-next="always"/>
      <style:text-properties fo:font-size="10.6pt" fo:font-weight="bold" fo:font-style="italic" fo:color="#4a5868"/>
    </style:style>
    <style:style style:name="Quote" style:family="paragraph" style:parent-style-name="Standard">
      <style:paragraph-properties fo:margin-left="0.8cm" fo:margin-bottom="0.2cm" fo:text-align="start"/>
      <style:text-properties fo:font-style="italic" fo:color="#4a5868"/>
    </style:style>
    <style:style style:name="Callout" style:family="paragraph" style:parent-style-name="Standard">
      <style:paragraph-properties fo:margin-top="0.18cm" fo:margin-bottom="0.22cm" fo:padding="0.22cm" fo:background-color="#f1f5fa" fo:border-left="2.25pt solid #1d4e89" fo:text-align="start"/>
      <style:text-properties fo:font-size="10.2pt" fo:color="#1e242b"/>
    </style:style>
    <style:style style:name="Equation" style:family="paragraph" style:parent-style-name="Standard">
      <style:paragraph-properties fo:margin-top="0.22cm" fo:margin-bottom="0.22cm" fo:padding="0.22cm" fo:background-color="#f5f7fa" fo:border-left="2.25pt solid #14365d" fo:text-align="center"/>
      <style:text-properties style:font-name="Liberation Serif" fo:font-size="11.5pt" fo:color="#142030"/>
    </style:style>
    <style:style style:name="EqNum" style:family="paragraph" style:parent-style-name="Standard">
      <style:paragraph-properties fo:text-align="end" fo:margin-top="0cm" fo:margin-bottom="0cm"/>
      <style:text-properties style:font-name="Liberation Serif" fo:font-size="10pt" fo:color="#4a5868"/>
    </style:style>
    <style:style style:name="Code" style:family="paragraph" style:parent-style-name="Standard">
      <style:paragraph-properties fo:margin-left="0.6cm" fo:margin-bottom="0.2cm" fo:background-color="#f4f6f8" fo:text-align="start"/>
      <style:text-properties style:font-name="Liberation Mono" fo:font-size="9.2pt"/>
    </style:style>
    <style:style style:name="T_Bold" style:family="text">
      <style:text-properties fo:font-weight="bold"/>
    </style:style>
    <style:style style:name="T_Italic" style:family="text">
      <style:text-properties fo:font-style="italic"/>
    </style:style>
    <style:style style:name="T_BoldItalic" style:family="text">
      <style:text-properties fo:font-weight="bold" fo:font-style="italic"/>
    </style:style>
    <style:style style:name="T_Code" style:family="text">
      <style:text-properties style:font-name="Liberation Mono" fo:font-size="9.2pt"/>
    </style:style>
    <style:style style:name="T_Link" style:family="text">
      <style:text-properties fo:color="#1d4e89"/>
    </style:style>
    <style:style style:name="T_Sup" style:family="text">
      <style:text-properties style:text-position="super 58%"/>
    </style:style>
    <style:style style:name="T_Sub" style:family="text">
      <style:text-properties style:text-position="sub 58%"/>
    </style:style>
    <style:style style:name="T_Math" style:family="text">
      <style:text-properties style:font-name="Liberation Serif"/>
    </style:style>
    <style:style style:name="T_MathIt" style:family="text">
      <style:text-properties style:font-name="Liberation Serif" fo:font-style="italic"/>
    </style:style>
    <style:style style:name="T_MathBold" style:family="text">
      <style:text-properties style:font-name="Liberation Serif" fo:font-weight="bold"/>
    </style:style>
    <style:style style:name="T_MathSub" style:family="text">
      <style:text-properties style:font-name="Liberation Serif" fo:font-style="italic" style:text-position="sub 58%"/>
    </style:style>
    <style:style style:name="T_MathSup" style:family="text">
      <style:text-properties style:font-name="Liberation Serif" style:text-position="super 58%"/>
    </style:style>
    <style:style style:name="T_HdrWhite" style:family="text">
      <style:text-properties fo:font-weight="bold" fo:color="#ffffff"/>
    </style:style>
    <style:style style:name="TableHeader" style:family="paragraph" style:parent-style-name="Standard">
      <style:paragraph-properties fo:text-align="start" fo:margin-bottom="0cm"/>
      <style:text-properties fo:font-size="9.6pt" fo:font-weight="bold" fo:color="#ffffff"/>
    </style:style>
    <style:style style:name="TableHeaderCell" style:family="table-cell">
      <style:table-cell-properties fo:background-color="#14365d" fo:padding="0.14cm" fo:border-bottom="1pt solid #14365d"/>
    </style:style>
    <style:style style:name="TableCell" style:family="table-cell">
      <style:table-cell-properties fo:padding="0.12cm" fo:border-bottom="0.5pt solid #cbd5e1"/>
    </style:style>
    <style:style style:name="TableCellAlt" style:family="table-cell">
      <style:table-cell-properties fo:background-color="#f6f8fb" fo:padding="0.12cm" fo:border-bottom="0.5pt solid #cbd5e1"/>
    </style:style>
  </office:styles>
  <office:automatic-styles>
    <style:page-layout style:name="pm1">
      <style:page-layout-properties fo:page-width="21cm" fo:page-height="29.7cm"
        fo:margin-top="2.2cm" fo:margin-bottom="2.1cm" fo:margin-left="2.2cm" fo:margin-right="2.2cm"/>
    </style:page-layout>
    <style:style style:name="RefBreak" style:family="paragraph" style:parent-style-name="Heading_1">
      <style:paragraph-properties fo:break-before="page" fo:margin-top="0.1cm" fo:margin-bottom="0.16cm"/>
    </style:style>
  </office:automatic-styles>
  <office:master-styles>
    <style:master-page style:name="Standard" style:page-layout-name="pm1">
      <style:footer>
        <text:p text:style-name="Meta">Page <text:page-number text:select-page="current"/> of <text:page-count/></text:p>
      </style:footer>
    </style:master-page>
  </office:master-styles>
</office:document-styles>"""


def _render_odt_math(latex: str) -> str:
    """Render LaTeX math to richly styled ODT <text:span> runs (real sub/sup/italic)."""
    chunks: list[str] = []
    for sp in math_fmt.latex_to_spans(latex):
        if sp.script == "sub":
            style = "T_MathSub"
        elif sp.script == "sup":
            style = "T_MathSup"
        elif sp.bold:
            style = "T_MathBold"
        elif sp.italic:
            style = "T_MathIt"
        else:
            style = "T_Math"
        chunks.append(f'<text:span text:style-name="{style}">{xml_escape(sp.text)}</text:span>')
    return "".join(chunks)


def _render_odt_inline(text: str) -> str:
    """Render inline Markdown (bold, italic, code, sub/sup, links, math) to ODT XML."""
    out: list[str] = []
    for kind, val in _tokenize_inline(text):
        if kind == "math":
            out.append(_render_odt_math(val))
        elif kind == "b":
            out.append(f'<text:span text:style-name="T_Bold">{xml_escape(val)}</text:span>')
        elif kind == "i":
            out.append(f'<text:span text:style-name="T_Italic">{xml_escape(val)}</text:span>')
        elif kind == "bi":
            out.append(f'<text:span text:style-name="T_BoldItalic">{xml_escape(val)}</text:span>')
        elif kind == "code":
            out.append(f'<text:span text:style-name="T_Code">{xml_escape(val)}</text:span>')
        elif kind == "sup":
            out.append(f'<text:span text:style-name="T_Sup">{xml_escape(val)}</text:span>')
        elif kind == "sub":
            out.append(f'<text:span text:style-name="T_Sub">{xml_escape(val)}</text:span>')
        elif kind == "link":
            label, url = val.split("\t", 1)
            out.append(f'<text:span text:style-name="T_Link">{xml_escape(f"{label} ({url})")}</text:span>')
        else:
            out.append(xml_escape(val))
    return "".join(out)


def write_odt(path: Path, *, title: str, subtitle: str = "", markdown_body: str,
              metadata: dict | None = None) -> Path:
    """Create a valid OpenDocument Text (.odt) file readable by LibreOffice/OpenOffice."""
    meta = metadata or {}
    parts: list[str] = [
        f'<text:p text:style-name="Title">{xml_escape(title or "Research Report")}</text:p>'
    ]
    if subtitle:
        parts.append(f'<text:p text:style-name="Subtitle">{xml_escape(subtitle)}</text:p>')
    meta_bits = []
    if meta.get("date"):
        meta_bits.append(f"Date: {meta['date']}")
    if meta.get("doc_type"):
        meta_bits.append(f"Type: {meta['doc_type'].replace('_', ' ').title()}")
    if meta.get("citation_style"):
        meta_bits.append(f"Citations: {str(meta['citation_style']).upper()}")
    if meta.get("source_summary"):
        meta_bits.append(meta["source_summary"])
    if meta_bits:
        parts.append(f'<text:p text:style-name="Meta">{xml_escape("  |  ".join(meta_bits))}</text:p>')

    blocks = parse_markdown(markdown_body)
    headings = [b for b in blocks if b.kind in ("h1", "h2")]
    total_words = _word_count(markdown_body)
    if len(headings) >= 5 or total_words >= 1000:
        parts.append('<text:h text:style-name="Heading_2" text:outline-level="2">Contents</text:h>')
        for h in headings:
            prefix = "  • " if h.kind == "h2" else "• "
            parts.append(f'<text:p text:style-name="Meta">{xml_escape(prefix + _strip_inline_md(h.text))}</text:p>')

    seen_ref_break = False
    eq_counter = 0
    for b in blocks:
        if b.kind in ("h1", "h2", "h3"):
            lvl = 1 if b.kind == "h1" else 2 if b.kind == "h2" else 3
            style = f"Heading_{lvl}"
            low = b.text.strip().lower()
            if not seen_ref_break and low in ("references", "sources", "bibliography") and total_words >= 500:
                style = "RefBreak"
                seen_ref_break = True
            parts.append(
                f'<text:h text:style-name="{style}" text:outline-level="{lvl}">'
                f'{xml_escape(_strip_inline_md(b.text))}</text:h>'
            )
        elif b.kind == "math":
            eq_counter += 1
            eq_label = b.meta or str(eq_counter)
            parts.append(
                f'<text:p text:style-name="Equation">{_render_odt_math(b.text)}'
                f'<text:tab/><text:span text:style-name="T_Italic">({xml_escape(eq_label)})</text:span></text:p>'
            )
        elif b.kind == "callout":
            label = xml_escape(b.meta or "Note")
            parts.append(
                f'<text:p text:style-name="Callout">'
                f'<text:span text:style-name="T_Bold">{label}: </text:span>'
                f'{_render_odt_inline(b.text)}</text:p>'
            )
        elif b.kind == "p":
            parts.append(f'<text:p text:style-name="Standard">{_render_odt_inline(b.text)}</text:p>')
        elif b.kind in ("ul", "ol"):
            parts.append("<text:list>")
            for idx, item in enumerate(b.items, 1):
                prefix = f"{idx}. " if b.kind == "ol" else "• "
                parts.append(
                    f'<text:list-item><text:p text:style-name="Standard">'
                    f'{xml_escape(prefix)}{_render_odt_inline(item)}</text:p></text:list-item>'
                )
            parts.append("</text:list>")
        elif b.kind == "quote":
            parts.append(f'<text:p text:style-name="Quote">{_render_odt_inline(b.text)}</text:p>')
        elif b.kind == "code":
            for cline in b.text.splitlines() or [""]:
                parts.append(f'<text:p text:style-name="Code">{xml_escape(cline)}</text:p>')
        elif b.kind == "table" and b.rows:
            cols = max(len(r) for r in b.rows)
            t_xml = [f'<table:table table:name="tbl_{len(parts)}">']
            t_xml.append(f'<table:table-column table:number-columns-repeated="{cols}"/>')
            for r_idx, row in enumerate(b.rows):
                t_xml.append("<table:table-row>")
                cell_style = "TableHeaderCell" if r_idx == 0 else ("TableCellAlt" if r_idx % 2 == 0 else "TableCell")
                p_style = "TableHeader" if r_idx == 0 else "Standard"
                for c_idx in range(cols):
                    raw_val = row[c_idx] if c_idx < len(row) else ""
                    inner = xml_escape(_strip_inline_md(raw_val)) if r_idx == 0 else _render_odt_inline(raw_val)
                    t_xml.append(
                        f'<table:table-cell table:style-name="{cell_style}" office:value-type="string">'
                        f'<text:p text:style-name="{p_style}">{inner}</text:p>'
                        f'</table:table-cell>'
                    )
                t_xml.append("</table:table-row>")
            t_xml.append("</table:table>")
            parts.append("".join(t_xml))
        elif b.kind == "hr":
            parts.append('<text:p text:style-name="Meta">────────────────────────────────────</text:p>')

    content_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<office:document-content '
        'xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
        'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0" '
        'xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0" '
        'office:version="1.2">'
        '<office:body><office:text>'
        + "\n".join(parts)
        + '</office:text></office:body></office:document-content>'
    )
    meta_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<office:document-meta '
        'xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/" office:version="1.2">'
        f'<office:meta><dc:title>{xml_escape(title or "Research Report")}</dc:title>'
        f'<dc:creator>A.U.R.A.</dc:creator></office:meta></office:document-meta>'
    )

    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(str(path), "w") as zf:
        # ODF requires `mimetype` as the very first entry, stored uncompressed.
        zf.writestr("mimetype", "application/vnd.oasis.opendocument.text",
                    compress_type=zipfile.ZIP_STORED)
        zf.writestr("META-INF/manifest.xml", _ODT_MANIFEST.encode("utf-8"),
                    compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("styles.xml", _ODT_STYLES.encode("utf-8"),
                    compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("meta.xml", meta_xml.encode("utf-8"),
                    compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("content.xml", content_xml.encode("utf-8"),
                    compress_type=zipfile.ZIP_DEFLATED)
    return path


# ── Plain-text (Notepad) generator ───────────────────────────────────────────

def write_txt(path: Path, *, title: str, subtitle: str = "", markdown_body: str,
              metadata: dict | None = None) -> Path:
    """Create a clean, readable plain-text research document for Notepad."""
    meta = metadata or {}
    lines: list[str] = []
    bar = "=" * max(40, min(78, len(title or "Research Report") + 4))
    lines.append(bar)
    lines.append((title or "Research Report").upper())
    if subtitle:
        lines.append(subtitle)
    lines.append(bar)
    meta_bits = []
    if meta.get("date"):
        meta_bits.append(f"Date: {meta['date']}")
    if meta.get("doc_type"):
        meta_bits.append(f"Type: {meta['doc_type'].replace('_', ' ').title()}")
    if meta.get("citation_style"):
        meta_bits.append(f"Citations: {str(meta['citation_style']).upper()}")
    if meta.get("source_summary"):
        meta_bits.append(meta["source_summary"])
    if meta_bits:
        lines.append(" | ".join(meta_bits))
    lines.append("")

    blocks = parse_markdown(markdown_body)
    top_kind = "h1" if any(b.kind == "h1" for b in blocks) else "h2"
    sub_kind = "h2" if top_kind == "h1" else "h3"
    sec_num = 0
    eq_counter = 0
    for b in blocks:
        if b.kind == top_kind:
            sec_num += 1
            heading = _strip_inline_md(b.text)
            lines.append("")
            lines.append(f"{sec_num}. {heading.upper()}")
            lines.append("-" * max(20, min(72, len(heading) + 4)))
        elif b.kind == sub_kind:
            heading = _strip_inline_md(b.text)
            lines.append("")
            lines.append(heading)
            lines.append("~" * max(12, min(60, len(heading))))
        elif b.kind in ("h1", "h2", "h3"):
            lines.append("")
            lines.append(f"[{_strip_inline_md(b.text)}]")
        elif b.kind == "math":
            eq_counter += 1
            eq_label = b.meta or str(eq_counter)
            eq_text = math_fmt.latex_to_unicode(b.text)
            lines.append("")
            pad = max(4, (64 - len(eq_text)) // 2)
            right_gap = max(2, 68 - pad - len(eq_text) - len(eq_label) - 2)
            lines.append(" " * pad + eq_text + " " * right_gap + f"({eq_label})")
            lines.append("")
        elif b.kind == "callout":
            label = (b.meta or "Note").upper()
            lines.append(f"  [{label}] {_strip_inline_md(b.text)}")
            lines.append("")
        elif b.kind == "p":
            lines.append(_strip_inline_md(b.text))
            lines.append("")
        elif b.kind == "ul":
            for item in b.items:
                lines.append(f"  - {_strip_inline_md(item)}")
            lines.append("")
        elif b.kind == "ol":
            for idx, item in enumerate(b.items, 1):
                lines.append(f"  {idx}. {_strip_inline_md(item)}")
            lines.append("")
        elif b.kind == "quote":
            lines.append(f'  "{_strip_inline_md(b.text)}"')
            lines.append("")
        elif b.kind == "code":
            for cline in b.text.splitlines():
                lines.append(f"    {cline}")
            lines.append("")
        elif b.kind == "table" and b.rows:
            cols = max(len(r) for r in b.rows)
            widths = [
                min(36, max(len(_strip_inline_md(r[c])) if c < len(r) else 0 for r in b.rows))
                for c in range(cols)
            ]
            for r_idx, row in enumerate(b.rows):
                cells = [
                    (_strip_inline_md(row[c] if c < len(row) else ""))[:36].ljust(widths[c])
                    for c in range(cols)
                ]
                lines.append(" | ".join(cells))
                if r_idx == 0:
                    lines.append("-+-".join("-" * w for w in widths))
            lines.append("")
        elif b.kind == "hr":
            lines.append("-" * 60)
            lines.append("")

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    return path


# ── Read-back & verification ─────────────────────────────────────────────────

def read_document_text(path: Path) -> str:
    """Extract text back out of a generated document (including OMML equations)."""
    ext = path.suffix.lower()
    if ext == ".docx":
        from docx import Document

        def _extract_el_text(element) -> str:
            chunks: list[str] = []
            for node in element.iter():
                tag = node.tag.rsplit("}", 1)[-1]
                if tag == "t" and node.text:
                    chunks.append(node.text)
            return "".join(chunks)

        doc = Document(str(path))
        parts = [_extract_el_text(p._p) or p.text for p in doc.paragraphs]
        for tbl in doc.tables:
            for row in tbl.rows:
                row_txt = " ".join(_extract_el_text(cell._tc) or cell.text for cell in row.cells)
                if row_txt.strip():
                    parts.append(row_txt)
        return "\n".join(parts)
    if ext == ".odt":
        with zipfile.ZipFile(str(path), "r") as zf:
            xml_bytes = zf.read("content.xml")
        text = xml_bytes.decode("utf-8", errors="replace")
        text = re.sub(r"<[^>]+>", " ", text)
        return re.sub(r"\s+", " ", text).strip()
    return path.read_text(encoding="utf-8", errors="replace")


def verify_document(path: Path, *, expected_headings: list[str] | None = None,
                    require_references: bool = True, min_words: int = 120,
                    draft_words: int = 0) -> dict:
    """Verify the generated file exists, parses cleanly, and is complete."""
    report = {
        "ok": False,
        "path": str(path),
        "format": path.suffix.lower().lstrip("."),
        "exists": False,
        "bytes": 0,
        "word_count": 0,
        "missing_headings": [],
        "has_references": False,
        "truncated": False,
        "issues": [],
    }
    if not path.is_file():
        report["issues"].append("output file does not exist")
        return report

    report["exists"] = True
    report["bytes"] = path.stat().st_size
    if report["bytes"] == 0:
        report["issues"].append("output file is empty")
        return report

    try:
        content = read_document_text(path)
    except Exception as exc:
        report["issues"].append(f"could not read back generated file ({type(exc).__name__})")
        return report

    words = _word_count(content)
    report["word_count"] = words
    low = content.lower()

    if words < min_words:
        report["issues"].append(f"document is too short ({words} words; expected at least {min_words})")

    if draft_words >= 200 and words < int(draft_words * 0.6):
        report["truncated"] = True
        report["issues"].append(
            f"possible truncation ({words} words written vs {draft_words} in draft)"
        )

    has_refs = any(tok in low for tok in ("references", "sources", "bibliography"))
    report["has_references"] = has_refs
    if require_references and not has_refs:
        report["issues"].append("references/sources section is missing")

    if expected_headings:
        missing = [
            h for h in expected_headings
            if h.strip() and h.strip().lower()[:24] not in low
        ]
        report["missing_headings"] = missing
        if missing:
            report["issues"].append(f"missing section(s): {', '.join(missing[:5])}")

    report["ok"] = len(report["issues"]) == 0
    return report


# ── Editor discovery & launch ────────────────────────────────────────────────

def _find_editor_executable(editor: str) -> str | None:
    ed = str(editor or "").strip().lower()
    if ed == "notepad":
        return shutil.which("notepad.exe") or ("notepad.exe" if sys.platform == "win32" else None)
    if ed == "notepad++":
        found = shutil.which("notepad++")
        if found:
            return found
        for p in (r"C:\Program Files\Notepad++\notepad++.exe", r"C:\Program Files (x86)\Notepad++\notepad++.exe"):
            if Path(p).is_file():
                return p
        return None
    if ed == "word":
        found = shutil.which("winword") or shutil.which("winword.exe")
        if found:
            return found
        candidates = (
            r"C:\Program Files\Microsoft Office\root\Office16\WINWORD.EXE",
            r"C:\Program Files (x86)\Microsoft Office\root\Office16\WINWORD.EXE",
            r"C:\Program Files\Microsoft Office\Office16\WINWORD.EXE",
            r"C:\Program Files\Microsoft Office\Office15\WINWORD.EXE",
        )
        for p in candidates:
            if Path(p).is_file():
                return p
        return None
    if ed in ("libreoffice", "openoffice"):
        found = shutil.which("soffice") or shutil.which("soffice.exe") or shutil.which("libreoffice")
        if found:
            return found
        candidates = (
            r"C:\Program Files\LibreOffice\program\soffice.exe",
            r"C:\Program Files (x86)\LibreOffice\program\soffice.exe",
            r"C:\Program Files\OpenOffice 4\program\soffice.exe",
            r"C:\Program Files (x86)\OpenOffice 4\program\soffice.exe",
        )
        for p in candidates:
            if Path(p).is_file():
                return p
        return None
    return None


def open_in_editor(path: Path, editor: str = "default") -> dict:
    """Safely launch the document in the requested editor, verifying availability."""
    target = Path(path)
    if not target.is_file():
        return {"opened": False, "editor": editor, "error": "document file does not exist"}
    ed = str(editor or "default").strip().lower()
    try:
        if ed and ed != "default":
            exe = _find_editor_executable(ed)
            if exe:
                subprocess.Popen([exe, str(target)], close_fds=True)
                return {"opened": True, "editor": ed, "executable": exe, "path": str(target)}
            # Requested editor not installed — report clearly and try OS default as fallback.
            if sys.platform == "win32":
                os.startfile(str(target))
                return {
                    "opened": True,
                    "editor": "default",
                    "requested_editor": ed,
                    "note": f"{ed} was not found; opened with the system default application instead",
                    "path": str(target),
                }
            return {"opened": False, "editor": ed, "error": f"{ed} is not installed"}

        if sys.platform == "win32":
            os.startfile(str(target))
            return {"opened": True, "editor": "default", "path": str(target)}
        if sys.platform == "darwin":
            subprocess.Popen(["open", str(target)], close_fds=True)
            return {"opened": True, "editor": "default", "path": str(target)}
        opener = shutil.which("xdg-open")
        if opener:
            subprocess.Popen([opener, str(target)], close_fds=True)
            return {"opened": True, "editor": "default", "path": str(target)}
        return {"opened": False, "editor": "default", "error": "no system document opener available"}
    except Exception as exc:
        return {"opened": False, "editor": ed, "error": f"{type(exc).__name__}: {exc}", "path": str(target)}


# ── High-level delivery API ──────────────────────────────────────────────────

def create_research_document(
    *,
    title: str,
    markdown_body: str,
    output_dir: Path,
    task_id: str = "",
    subtitle: str = "",
    editor: str = "",
    fmt: str = "",
    metadata: dict | None = None,
    expected_headings: list[str] | None = None,
    require_references: bool = True,
    min_words: int = 120,
    open_editor: bool = False,
) -> dict:
    """Generate, verify, and optionally open a formatted research document."""
    ed_name, ext = resolve_destination(editor, fmt)
    target_dir = _safe_output_dir(output_dir, Path(output_dir))
    stamp = time.strftime("%Y-%m-%d")
    suffix = f"-{task_id}" if task_id else ""
    stem = f"{stamp}-{_slug(title)}{suffix}"
    out_path = _unique_path(target_dir, stem, ext)

    draft_words = _word_count(markdown_body)
    academic_break = str((metadata or {}).get("doc_type") or "") in (
        "academic_paper", "technical_paper", "literature_review",
    )

    try:
        if ext == "docx":
            write_docx(out_path, title=title, subtitle=subtitle,
                       markdown_body=markdown_body, metadata=metadata,
                       academic_break=academic_break)
        elif ext == "odt":
            write_odt(out_path, title=title, subtitle=subtitle,
                      markdown_body=markdown_body, metadata=metadata)
        elif ext == "txt":
            write_txt(out_path, title=title, subtitle=subtitle,
                      markdown_body=markdown_body, metadata=metadata)
        else:
            header = [f"# {title or 'Research Report'}", ""]
            if subtitle:
                header += [f"*{subtitle}*", ""]
            out_path.write_text("\n".join(header) + markdown_body.strip() + "\n", encoding="utf-8")
    except Exception as exc:
        # Preserve Markdown backup on formatting failure so research is never lost.
        backup_path = _unique_path(target_dir, f"{stem}-draft", "md")
        backup_path.write_text(f"# {title}\n\n{markdown_body}\n", encoding="utf-8")
        return {
            "ok": False,
            "path": str(backup_path),
            "format": ext,
            "error": f"document formatting failed ({type(exc).__name__}: {exc}); draft saved as {backup_path}",
            "verification": {"ok": False, "issues": [str(exc)]},
            "editor": {"opened": False},
        }

    verification = verify_document(
        out_path,
        expected_headings=expected_headings,
        require_references=require_references,
        min_words=min_words,
        draft_words=draft_words,
    )
    editor_result = open_in_editor(out_path, ed_name) if open_editor else {"opened": False, "requested": False}
    return {
        "ok": verification["ok"],
        "path": str(out_path),
        "format": ext,
        "requested_editor": ed_name,
        "verification": verification,
        "editor": editor_result,
    }

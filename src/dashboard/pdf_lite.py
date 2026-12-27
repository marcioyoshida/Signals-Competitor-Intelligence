"""A small text-only PDF writer for the decision register export (#425).

The Lambda bundle has no PDF library, and the register only needs A4 pages of wrapped text in
Portuguese: headings, labelled lines and a footer on every page. This writes PDF 1.4 with the two
standard Helvetica fonts in WinAnsiEncoding (cp1252), which covers every Portuguese letter, so no
font is embedded. Anything outside cp1252 is replaced with "?".

Blocks are ``("h1"|"h2"|"p"|"kv"|"rule"|"space", ...)``:
- ``("h1", text)`` / ``("h2", text)`` — bold heading;
- ``("p", text)`` — a wrapped paragraph;
- ``("kv", label, value)`` — "label: value", the label in bold, the value wrapped under it;
- ``("rule",)`` — a thin line; ``("space",)`` — a blank line.
"""
from __future__ import annotations

import datetime as _dt
import unicodedata
from typing import Any, Iterable, Sequence

PAGE_W, PAGE_H = 595.28, 841.89          # A4 in points
MARGIN = 56.0
BODY, LEAD = 10.0, 14.0
FOOT = 7.5

# Helvetica advance widths (Adobe AFM, 1/1000 em) for ASCII 32..126.
_W = [278, 278, 355, 556, 556, 889, 667, 191, 333, 333, 389, 584, 278, 333, 278, 278,
      556, 556, 556, 556, 556, 556, 556, 556, 556, 556, 278, 278, 584, 584, 584, 556,
      1015, 667, 667, 722, 722, 667, 611, 778, 722, 278, 500, 667, 556, 833, 722, 778,
      667, 778, 722, 667, 611, 722, 667, 944, 667, 667, 611, 278, 278, 278, 469, 556,
      333, 556, 556, 500, 556, 556, 278, 556, 556, 222, 222, 500, 222, 833, 556, 556,
      556, 556, 333, 500, 278, 556, 500, 722, 500, 500, 500, 334, 260, 334, 584]


def _cw(ch: str) -> int:
    o = ord(ch)
    if 32 <= o <= 126:
        return _W[o - 32]
    base = unicodedata.normalize("NFD", ch)[:1]          # "ç" -> "c", "ã" -> "a"
    if base and 32 <= ord(base) <= 126:
        return _W[ord(base) - 32]
    return 556


def text_width(s: str, size: float, bold: bool = False) -> float:
    return sum(_cw(c) for c in s) * size / 1000.0 * (1.06 if bold else 1.0)


def wrap(s: str, width: float, size: float = BODY, bold: bool = False) -> list[str]:
    """Greedy word wrap to ``width`` points; a word longer than a line is cut."""
    out: list[str] = []
    for para in str(s or "").split("\n"):
        line = ""
        for word in para.split():
            cand = f"{line} {word}" if line else word
            if text_width(cand, size, bold) <= width:
                line = cand
                continue
            if line:
                out.append(line)
            while text_width(word, size, bold) > width:      # a URL or hash longer than the line
                cut = len(word)
                while cut > 1 and text_width(word[:cut], size, bold) > width:
                    cut -= 1
                out.append(word[:cut])
                word = word[cut:]
            line = word
        out.append(line)
    return out


def _esc(s: str) -> bytes:
    raw = s.encode("cp1252", errors="replace")
    return raw.replace(b"\\", b"\\\\").replace(b"(", b"\\(").replace(b")", b"\\)")


def _txt(x: float, y: float, s: str, font: str, size: float) -> bytes:
    return b"BT /%s %.2f Tf %.2f %.2f Td (" % (font.encode(), size, x, y) + _esc(s) + b") Tj ET\n"


def _layout(blocks: Iterable[Sequence[Any]]) -> list[list[bytes]]:
    """Blocks -> one list of drawing operations per page (the footer is added later)."""
    width = PAGE_W - 2 * MARGIN
    top, bottom = PAGE_H - MARGIN, MARGIN + 2 * LEAD
    pages: list[list[bytes]] = [[]]
    y = top

    def need(h: float) -> None:
        nonlocal y
        if y - h < bottom:
            pages.append([])
            y = top

    for b in blocks:
        kind = b[0]
        if kind in ("h1", "h2"):
            size = 14.0 if kind == "h1" else 11.5
            lines = wrap(b[1], width, size, True)
            need(len(lines) * (size + 4) + 6)
            y -= 4
            for ln in lines:
                y -= size + 4
                pages[-1].append(_txt(MARGIN, y, ln, "F2", size))
            y -= 4
        elif kind == "p":
            for ln in wrap(b[1], width):
                need(LEAD)
                y -= LEAD
                pages[-1].append(_txt(MARGIN, y, ln, "F1", BODY))
        elif kind == "kv":
            label, value = str(b[1]), str(b[2] if b[2] not in (None, "") else "—")
            lab = f"{label}: "
            lw = text_width(lab, BODY, True)
            first = wrap(value, width - lw)
            need(LEAD)
            y -= LEAD
            pages[-1].append(_txt(MARGIN, y, lab, "F2", BODY))
            if len(first) == 1:
                pages[-1].append(_txt(MARGIN + lw, y, first[0], "F1", BODY))
            else:
                for ln in wrap(value, width - 12):
                    need(LEAD)
                    y -= LEAD
                    pages[-1].append(_txt(MARGIN + 12, y, ln, "F1", BODY))
        elif kind == "rule":
            need(10)
            y -= 6
            pages[-1].append(b"0.6 G 0.5 w %.2f %.2f m %.2f %.2f l S 0 G\n" % (MARGIN, y, PAGE_W - MARGIN, y))
            y -= 4
        elif kind == "space":
            y -= LEAD / 2
        else:
            raise ValueError(f"unknown block {kind!r}")
    return pages


def render(blocks: Iterable[Sequence[Any]], *, title: str, footer: str,
           now: _dt.datetime | None = None) -> bytes:
    """The PDF bytes. ``footer`` is printed on every page, followed by "página n de N"."""
    pages = _layout(blocks)
    n = len(pages)
    objs: list[bytes] = []                   # object k+1 is objs[k]
    objs.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    objs.append(b"")                         # Pages, filled once the page ids are known
    objs.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
    objs.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>")
    kids = []
    for i, ops in enumerate(pages, 1):
        foot = _txt(MARGIN, MARGIN, f"{footer} · página {i} de {n}", "F1", FOOT)
        stream = b"".join(ops) + foot
        objs.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
        content_id = len(objs)
        objs.append(b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 %.2f %.2f] "
                    b"/Resources << /Font << /F1 3 0 R /F2 4 0 R >> >> /Contents %d 0 R >>"
                    % (PAGE_W, PAGE_H, content_id))
        kids.append(len(objs))
    objs[1] = b"<< /Type /Pages /Kids [%s] /Count %d >>" % (
        b" ".join(b"%d 0 R" % k for k in kids), n)
    stamp = (now or _dt.datetime.now(_dt.timezone.utc)).strftime("D:%Y%m%d%H%M%SZ")
    objs.append(b"<< /Title (" + _esc(title) + b") /Producer (" + _esc("Onça Setorial") + b") /CreationDate ("
                + stamp.encode() + b") >>")
    info_id = len(objs)

    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for k, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % k + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    out += b"".join(b"%010d 00000 n \n" % o for o in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R /Info %d 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objs) + 1, info_id, xref)
    return bytes(out)

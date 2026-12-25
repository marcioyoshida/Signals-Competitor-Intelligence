#!/usr/bin/env python3
"""#418: one masthead, footer and stylesheet for every public page.

The site has no build step, so each page carries its own copy between markers and this script
stamps it:  python scripts/public_shell.py        (--check only reports; a test runs it)."""
from __future__ import annotations

import re
import sys
from pathlib import Path

SITE = Path(__file__).resolve().parents[1] / "src/dashboard/site"
#: page -> the menu entry it belongs to
PAGES = {
    "pricing.html": "/pricing.html", "sample/index.html": "/sample/", "sample/regulatorio.html": "/sample/regulatorio.html",
    "docs/index.html": "/docs/", "docs/baas.html": "", "docs/celular-seguranca.html": "", "docs/privacy.html": "",
    "docs/terms.html": "", "docs/excluir-conta.html": "",
}
MENU = (("/sample/regulatorio.html", "Para Regulatório"), ("/sample/", "Amostra"), ("/docs/", "Guia"),
        ("/pricing.html", "Planos"))
HEAD = """<!--shell:head-->
<link rel="icon" type="image/png" sizes="192x192" href="/v3/icons/icon-192.png" />
<meta name="theme-color" content="#f5f3ee" media="(prefers-color-scheme: light)" />
<meta name="theme-color" content="#0e1214" media="(prefers-color-scheme: dark)" />
<link rel="stylesheet" href="/v2/app.css" />
<link rel="stylesheet" href="/v2/public.css" />
<script src="/v2/public.js"></script>
<!--/shell:head-->"""


def wordmark() -> str:
    js = (SITE / "v2/context.js").read_text(encoding="utf-8")
    svg = re.search(r"const SI_LOGO = '(<svg.*?</svg>)'", js, re.S).group(1)
    return re.sub(r'\s(?:width|height)="\d+"(?=[^>]*>)|\sclass="si-logo"', "", svg, count=0)


def top(current: str) -> str:
    items = "".join(
        f'<a href="{h}"{" aria-current=" + chr(34) + "page" + chr(34) if h == current else ""}'
        f'{" data-web-only" if h == "/pricing.html" else ""}>{t}</a>' for h, t in MENU)
    return ("<!--shell:top-->\n"
            f'<div class="pub-top"><div class="pub-top__in"><a class="pub-logo" href="/sample/regulatorio.html" aria-label="Onça, início">{wordmark()}</a>'
            f'<a class="pub-in-m" href="/exec">Entrar</a>'
            f'<nav class="pub-nav" aria-label="Páginas públicas">{items}<a class="in" href="/exec">Entrar</a></nav>'
            '<button class="pub-theme" type="button" aria-label="Alternar tema claro ou escuro"><svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true">'
            '<path fill="currentColor" d="M12 3a9 9 0 1 0 0 18V3Z"/><circle cx="12" cy="12" r="8.25" fill="none" stroke="currentColor" stroke-width="1.5"/></svg></button>'
            "</div></div>\n<!--/shell:top-->")


FOOT = ('<!--shell:foot-->\n<footer class="pub-foot"><div class="pub-foot__in"><span>Onça Setorial · Smart Signals LLC</span>'
        '<a href="mailto:contato@onssa.org">contato@onssa.org</a><a href="/docs/celular-seguranca.html">Segurança</a>'
        '<a href="/docs/privacy.html">Privacidade</a><a href="/docs/terms.html">Termos</a></div></footer>\n<!--/shell:foot-->')


def stamp(html: str, current: str) -> str:
    for name, block in (("head", HEAD), ("top", top(current)), ("foot", FOOT)):
        html, n = re.subn(rf"<!--shell:{name}-->(?:.*?<!--/shell:{name}-->)?", lambda _: block, html, count=1, flags=re.S)
        if not n:
            raise SystemExit(f"marker shell:{name} missing")
    return html


def main() -> int:
    stale = []
    for page, current in PAGES.items():
        f = SITE / page
        old = f.read_text(encoding="utf-8")
        new = stamp(old, current)
        if new != old:
            stale.append(page)
            if "--check" not in sys.argv:
                f.write_text(new, encoding="utf-8")
    print("stale:" if "--check" in sys.argv else "stamped:", stale)
    return 1 if stale and "--check" in sys.argv else 0


if __name__ == "__main__":
    raise SystemExit(main())

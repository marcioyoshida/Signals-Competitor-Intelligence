"""#418: the public pages share one identity, and the position page shows a real, cited brief."""
import re
from pathlib import Path

from scripts import public_shell

SITE = Path(__file__).resolve().parents[1] / "src/dashboard/site"


def test_every_public_page_carries_the_current_shell():
    for page, current in public_shell.PAGES.items():
        html = (SITE / page).read_text(encoding="utf-8")
        assert public_shell.stamp(html, current) == html, f"{page}: run scripts/public_shell.py"
        assert html.index("app-guard.js") < html.index("/v2/public.js"), page
        assert len(re.findall(r"<h1[ >]", html)) == 1, page


def test_no_emoji_logo_and_no_private_palette():
    for f in [*SITE.glob("*.html"), *SITE.glob("docs/*.html"), *SITE.glob("sample/*.html")]:
        assert "\U0001F406" not in f.read_text(encoding="utf-8"), f.name
    for page in public_shell.PAGES:
        style = "".join(re.findall(r"<style>(.*?)</style>", (SITE / page).read_text(encoding="utf-8"), re.S))
        assert not re.search(r"#[0-9a-fA-F]{3,8}\b(?=[^{}]*;)", re.sub(r"/\*.*?\*/", "", style, flags=re.S)), page
    css = re.sub(r"/\*.*?\*/", "", (SITE / "v2/public.css").read_text(encoding="utf-8"), flags=re.S)
    assert not re.search(r":\s*#[0-9a-fA-F]{3,8}", css)


def test_the_two_doors_are_explained_and_self_service_is_gone():
    html = (SITE / "pricing.html").read_text(encoding="utf-8")
    assert "Autoatendimento" not in html and "Mais popular" not in html
    for door in ("<h2>Para você</h2>", "<h2>Para a empresa</h2>", "gratuito, por convite", "Pedir convite"):
        assert door in html, door
    assert "não tem cadastro público" in html


def test_the_position_page_is_real_and_cited():
    html = (SITE / "sample/regulatorio.html").read_text(encoding="utf-8")
    for n in (639, 633, 634):
        assert f"Resolução BCB nº {n}" in html
        assert f"exibenormativo?tipo=Resolu%C3%A7%C3%A3o+BCB&amp;numero={n}" in html
    for part in ("O que aconteceu", "Por que importa <small>inferência</small>", "O que considerar", "Exemplo real"):
        assert part in html
    assert "/feed" not in html                       # a fixed, dated example: nothing licensed is fetched
    assert not re.search(r"\bC(?:SO|RO|CO|PO|EO)\b|Tamandu", html)

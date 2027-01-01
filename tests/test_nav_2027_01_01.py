"""Fixes from the 2027-01-01 navigation test (#450-#456): guards pinned in the page sources."""
import re
from pathlib import Path

V3 = Path("src/dashboard/site/v3/index.html").read_text()
CTX = Path("src/dashboard/site/v2/context.js").read_text()
CSS = Path("src/dashboard/site/v2/app.css").read_text()


def _fn(src, name):
    i = src.index(f"function {name}(")
    return src[i:src.index("\n}\n", i)]


def test_450_nothing_repaints_over_the_gate():
    assert 'if (document.body.classList.contains("is-gated")) return;' in _fn(V3, "render").split("\n")[3]


def test_451_insolvency_evidence_opens_the_register_record():
    insp, tgt = _fn(V3, "inspect"), _fn(V3, "inspectTarget")
    assert "inspectDistress(id)" in insp and "distressOf(id)" in tgt
    assert "(r.evidence || []).indexOf(id)" in _fn(V3, "distressOf")
    assert "inspect(inspectTarget(evId) || evId)" in _fn(V3, "onEvidence")


def test_452_view_tabs_step_down_from_480px():
    assert "@media (max-width: 480px) { #viewTabs a { padding:0 8px;" in V3
    assert V3.index("@media (max-width: 480px) { #viewTabs a") > V3.index("#viewTabs a { min-height:44px; padding:0 15px;")


def test_453_back_closes_the_drawer_on_the_web_too():
    assert re.search(r"const DR_HIST_ON = true;", V3)


def test_454_entry_board_shows_the_newest_run_of_each_card():
    i = CTX.index("function mountEntryBoard(")
    assert "U.newestById(feed(D))" in CTX[i:i + 1500]


def test_455_touch_hit_areas():
    assert ".gate-links a::before" in CSS and 'class="em-d gate-links"' in CTX
    assert ".sc-btn::before" in V3


def test_456_saas_block_is_not_a_strip():
    assert 'class="empty empty--block"' in CTX and "#board .panel .empty.empty--block" in V3

"""No-build page composition and embedded-data safety."""
import base64
import hashlib
import json
import re
from pathlib import Path

import pytest

from pixelhq import page

ROOT = Path(__file__).resolve().parents[1]


def test_page_inlines_markup_styles_script_and_data():
    ui = ROOT / "pixelhq" / "ui"
    assert sorted(p.name for p in ui.iterdir()) == ["index.html", "js", "style.css"]
    assert not (ROOT / "pixelhq" / "ui.html").exists() and not (ui / "app.js").exists()
    markup = (ui / "index.html").read_text(encoding="utf-8")
    css = (ui / "style.css").read_text(encoding="utf-8")
    js = page.bundle_js()
    assert markup.count("/*PIXELHQ_CSS*/") == markup.count("/*PIXELHQ_JS*/") == 1
    data = {"demo": True, "bots": [], "sample": "A sample <quest>"}
    expected = markup.replace("/*PIXELHQ_CSS*/", css).replace("/*PIXELHQ_JS*/", js)
    expected = expected.replace(page.IMPORT_LINE, page.font_faces(), 1)
    expected = expected.replace("/*PIXELHQ_DATA*/null", page.script_json(data), 1)
    assert markup.count(page.CSP_MARK) == 1
    expected = expected.replace(page.CSP_MARK, page.csp(re.search(r"<script>(.*?)</script>", expected, re.S).group(1)))
    html = page.page_html(data)
    assert html == expected
    assert '"demo": true' in html
    assert 'id="detail"' in html and "function liveTab()" in html
    assert "@font-face" in html and "data:font/woff2;base64," in html
    assert "fonts.googleapis.com" not in html
    assert "?actions=1" in html
    assert "/*PIXELHQ_CSS*/" not in html and "/*PIXELHQ_JS*/" not in html


def test_page_without_data_keeps_host_loading_and_data_cannot_break_out():
    assert "/*PIXELHQ_DATA*/null" in page.page_html()
    data = {"ref": "</script><script>alert('sample')</script>"}
    html = page.page_html(data)
    scripts = re.findall(r"<script>(.*?)</script>", html, re.S)
    assert len(scripts) == 1
    assert page.script_json(data) in scripts[0] and "</script>" not in scripts[0]


def test_review_form_has_local_styles_for_readable_controls():
    css = (ROOT / "pixelhq" / "ui" / "style.css").read_text(encoding="utf-8")
    assert ".review-dims" in css and ".review-ref" in css
    assert ".review fieldset" in css and ".review select" in css and ".review input" in css


@pytest.mark.parametrize("text", ["Fix <!--<script> parser", "</script><script>alert(1)</script>", "a <b> & c", "-->"])
def test_embedded_text_cannot_change_the_script_state_and_round_trips(text):
    data = {"title": text, "bots": []}
    blob = page.script_json(data)
    assert "<" not in blob and ">" not in blob and "&" not in blob
    assert json.loads(blob) == data
    html = page.page_html(data)
    scripts = re.findall(r"<script>(.*?)</script>", html, re.S)
    assert len(scripts) == 1 and blob in scripts[0]


# ---------------------------------------------------------------- the page's own Content-Security-Policy

def _policy(html: str) -> dict:
    """The policy of the page as ``{directive: [sources]}``; it must be declared before any style or script."""
    head = html[:html.index("<style>")]
    assert "<script" not in head
    found = re.findall(r'<meta http-equiv="Content-Security-Policy" content="([^"]*)">', html)
    assert len(found) == 1 and found[0] in head
    return {part.split()[0]: part.split()[1:] for part in found[0].split(";") if part.strip()}


@pytest.mark.parametrize("data", [None, {"demo": True, "bots": []}, {"title": "</script><img src=x onerror=alert(1)> \u00e9 \u2028"}])
def test_the_policy_allows_exactly_the_one_inline_script_by_its_hash(data):
    html = page.page_html(data)
    scripts = re.findall(r"<script>(.*?)</script>", html, re.S)
    assert len(scripts) == 1 and "<script" not in html.replace("<script>", "", 1)
    digest = base64.b64encode(hashlib.sha256(scripts[0].encode("utf-8")).digest()).decode()
    policy = _policy(html)
    assert policy["script-src"] == [f"'sha256-{digest}'"]
    assert policy["default-src"] == ["'none'"] and policy["base-uri"] == ["'none'"] and policy["form-action"] == ["'none'"]
    assert policy["style-src"] == ["'unsafe-inline'"] and policy["font-src"] == ["data:"]
    assert set(policy) == {"default-src", "script-src", "style-src", "font-src", "base-uri", "form-action"}
    assert page.CSP_MARK not in html


def test_the_policy_follows_the_embedded_data():
    first, second = page.page_html({"bots": [1]}), page.page_html({"bots": [2]})
    assert _policy(first)["script-src"] != _policy(second)["script-src"] != _policy(page.page_html())["script-src"]


def test_the_page_needs_nothing_the_policy_forbids():
    """No inline event handlers, no script URLs, no outside resources: the policy must not break the page."""
    html = page.page_html()
    scripts = re.findall(r"<script>(.*?)</script>", html, re.S)[0]
    markup = html.replace(scripts, "")
    assert re.search(r"\son[a-z]+\s*=", re.sub(r"<style>.*?</style>", "", markup, flags=re.S)) is None
    assert re.search(r"""\son(click|change|input|error|load|submit|key\w+|mouse\w+)\s*=\s*["'\\]""", scripts) is None
    assert "javascript:" not in html and "eval(" not in scripts and "new Function" not in scripts
    urls = set(re.findall(r"url\(([a-z]+):", html))
    assert urls <= {"data"}, urls
    assert not re.search(r"""<(img|link|iframe|object|embed|audio|video)\b""", html)
    assert not re.search(r"""\b(fetch|XMLHttpRequest|WebSocket|EventSource|importScripts)\s*\(""", scripts)

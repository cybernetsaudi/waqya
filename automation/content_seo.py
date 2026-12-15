"""
Post-publish HTML optimization for Yoast SEO checks.

Ensures focus keyphrase in introduction, density, H2 subheadings, and image alt text.
Idempotent: safe to run on backfill without stacking boilerplate.
"""

from __future__ import annotations

import re
from html import escape

from html_utils import wp_plain_text
from yoast_seo import build_image_alt, count_keyphrase

_SKIP_BLOCKS = re.compile(
    r"<aside[^>]*>.*?</aside>|<footer[^>]*>.*?</footer>|"
    r'<section[^>]*class="[^"]*waqya-related.*?</section>|'
    r"<script[^>]*>.*?</script>",
    re.I | re.S,
)

_INTRO_BOILERPLATE = re.compile(
    r"((?:[A-Za-zÀ-ÿ0-9][^.]{0,90}?\s+)?is at the centre of this story:\s*)+",
    re.I,
)

_DENSITY_SNIPPETS = (
    "That tension around {focus} is not going away.",
    "Observers say {focus} will shape the debate for months.",
    "The question is who benefits if {focus} dominates the agenda.",
)

_H2_TEMPLATES = (
    "Why {focus} matters now",
    "The stakes around {focus}",
    "What {focus} means next",
    "{focus}: what to watch",
)


def _focus_pattern(focus: str) -> re.Pattern[str]:
    focus = re.escape(focus.strip().lower())
    if " " in focus:
        return re.compile(re.escape(focus), re.I)
    return re.compile(rf"\b{focus}\b", re.I)


def _contains_focus(text: str, focus: str) -> bool:
    return bool(_focus_pattern(focus).search(wp_plain_text(text)))


def _main_body_html(html: str) -> str:
    return _SKIP_BLOCKS.sub("", html)


def _content_after_aside(html: str) -> tuple[str, int]:
    """Return (suffix after aside, byte offset in full html where suffix starts)."""
    m = re.search(r"<aside[^>]*>.*?</aside>\s*", html, re.I | re.S)
    if m:
        return html[m.end() :], m.end()
    return html, 0


def _first_main_paragraph_span(html: str) -> tuple[int, int, str] | None:
    """Byte span (start, end) and inner HTML of the first main-column paragraph."""
    suffix, offset = _content_after_aside(html)
    local = re.search(r"<p>(.*?)</p>", suffix, re.I | re.S)
    if not local:
        return None
    return offset + local.start(1), offset + local.end(1), local.group(1)


def clean_seo_artifacts(html: str, focus: str = "") -> str:
    """Remove stacked intro prefixes, auto H2s, and density filler from prior runs."""
    if not html:
        return html

    def clean_para_inner(inner: str) -> str:
        inner = _INTRO_BOILERPLATE.sub("", inner)
        inner = re.sub(
            r"^((?:[A-Za-zÀ-ÿ0-9][^.]{0,90}?\s+)?frames the debate here:\s*)+",
            "",
            inner,
            flags=re.I,
        )
        return inner.lstrip()

    span = _first_main_paragraph_span(html)
    if span:
        start, end, inner = span
        html = html[:start] + clean_para_inner(inner) + html[end:]

    if focus:
        for template in _H2_TEMPLATES:
            title = template.format(focus=focus)
            html = re.sub(
                rf"<h2>\s*{re.escape(title)}\s*</h2>\s*",
                "",
                html,
                flags=re.I,
            )
        for snippet in _DENSITY_SNIPPETS:
            line = snippet.format(focus=focus)
            html = re.sub(
                rf"<p>\s*{re.escape(line)}\s*</p>\s*",
                "",
                html,
                flags=re.I,
            )

    return html




def _count_body_h2(html: str) -> int:
    return len(re.findall(r"<h2[^>]*>", _main_body_html(html), re.I))




def _fix_image_alts(html: str, focus: str, headline: str) -> str:
    """Give an image an alt only when it has none.

    This used to overwrite every alt with "keyphrase — headline (photo)", which
    replaced the photo's real description with keyword filler.
    """

    def repl(match: re.Match[str]) -> str:
        tag = match.group(0)
        alt_m = re.search(r'alt=["\']([^"\']*)["\']', tag, re.I)
        if alt_m and alt_m.group(1).strip():
            return tag
        alt = escape(headline.strip()[:120])
        if alt_m:
            return re.sub(r'alt=["\'][^"\']*["\']', f'alt="{alt}"', tag, count=1, flags=re.I)
        return tag.replace("<img ", f'<img alt="{alt}" ', 1)

    return re.sub(r"<img\b[^>]*>", repl, html, flags=re.I)


def optimize_post_html(html: str, focus: str, headline: str) -> str:
    """Light SEO pass: image alt text only; preserve editorial voice."""
    if not html:
        return html

    if focus:
        html = clean_seo_artifacts(html, focus)

    html = _fix_image_alts(html, focus or headline[:40], headline)
    return html


def body_plain_word_count(html: str) -> int:
    return len(wp_plain_text(_SKIP_BLOCKS.sub(" ", html)).split())

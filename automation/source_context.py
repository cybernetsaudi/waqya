"""
Source context for one story: the publisher's own article text and other
outlets' headlines on the same event.

The writer used to see only a headline and a 500-character feed blurb, and
filled the rest from memory. This gives it facts to work from, and gives the
fact check (quality_gate.fact_check) something to verify against. The text is
input for facts only: the prompt forbids copying it and the fact check holds
any article that repeats a run of its words.
"""

from __future__ import annotations

import html
import logging
import re

import requests

log = logging.getLogger(__name__)

USER_AGENT = "WaqyaBot/1.0 (+https://waqya.com)"
MAX_SOURCE_CHARS = 4000

_STOP = set(
    """
    the a an and or but of to in on for with at by from as is are was were be been
    it its this that these those after before over under into out up down new says
    said say will would could should may might has have had not no more most than
    who what when where why how his her their they them he she we you our us amid
    about against between during
    """.split()
)


def fetch_source_text(url: str) -> str:
    """Plain text of the article's paragraphs, or "" if it cannot be read."""
    if not url or "news.google.com" in url:
        return ""
    try:
        resp = requests.get(
            url,
            timeout=15,
            headers={"User-Agent": USER_AGENT, "Accept": "text/html"},
        )
        if resp.status_code != 200 or "html" not in resp.headers.get("Content-Type", ""):
            return ""
        page = resp.text[:800_000]
    except Exception:
        log.info("Source text not fetched: %s", url)
        return ""

    page = re.sub(r"(?is)<(script|style|noscript|nav|footer|header|aside|form|figure)\b.*?</\1>", " ", page)
    article = re.search(r"(?is)<article\b.*?</article>", page)
    scope = article.group(0) if article else page
    paras: list[str] = []
    for m in re.finditer(r"(?is)<p\b[^>]*>(.*?)</p>", scope):
        text = html.unescape(re.sub(r"<[^>]+>", " ", m.group(1)))
        text = re.sub(r"\s+", " ", text).strip()
        # Skip bylines, cookie notices, share prompts and other short furniture.
        if len(text) >= 60:
            paras.append(text)
    out = "\n".join(paras)[:MAX_SOURCE_CHARS]
    return out if len(out) >= 300 else ""


def _tokens(text: str) -> set[str]:
    return {
        t
        for t in re.findall(r"[a-z0-9]{3,}", (text or "").lower())
        if t not in _STOP
    }


def related_coverage(story: dict, pool: list[dict], limit: int = 5) -> list[dict]:
    """Other outlets' headlines on the same event, best match first."""
    base = _tokens(story.get("title", ""))
    if len(base) < 3:
        return []
    own_publisher = (story.get("publisher") or story.get("source") or "").lower()
    scored: list[tuple[float, dict]] = []
    seen_titles: set[str] = set()
    for other in pool:
        if other.get("url") == story.get("url"):
            continue
        title = (other.get("title") or "").strip()
        key = title.lower()
        if not title or key in seen_titles:
            continue
        publisher = (other.get("publisher") or other.get("source") or "").strip()
        if publisher.lower() == own_publisher:
            continue
        toks = _tokens(title)
        shared = base & toks
        if len(shared) < 3:
            continue
        overlap = len(shared) / max(1, min(len(base), len(toks)))
        if overlap < 0.45:
            continue
        seen_titles.add(key)
        scored.append((overlap, {"title": title, "publisher": publisher}))
    scored.sort(key=lambda x: x[0], reverse=True)
    return [item for _score, item in scored[:limit]]


def attach_context(story: dict, pool: list[dict]) -> None:
    """Add ``source_text`` and ``related`` to a picked story, in place."""
    story["source_text"] = fetch_source_text(story.get("url", ""))
    story["related"] = related_coverage(story, pool)
    log.info(
        "Context for '%s': %d chars of source text, %d other outlets",
        story.get("title", "")[:50],
        len(story["source_text"]),
        len(story["related"]),
    )

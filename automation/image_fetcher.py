"""
Image fetcher — hero + inline images for each article.

Strategy (relevance first, free only):
  1. Person death/tributes: source og:image or Wikipedia portrait of THAT person.
  2. Otherwise prefer source og:image as featured.
  3. Pexels with concrete visual queries (entities / places / desk scenes).
  Never use a random stock portrait for a named-person story.

Requires PEXELS_API_KEY in .env (not .env.example).
"""

from __future__ import annotations

import html
import logging
import os
import re
import time
from dataclasses import dataclass, field
from typing import Optional

import requests
import yaml

from image_dedup import (
    ImageBatchContext,
    fingerprint,
    is_image_used,
    is_source_url_used,
    mark_image_used,
)

log = logging.getLogger(__name__)

CONFIG_PATH = os.path.join(os.path.dirname(__file__), "config.yaml")
USER_AGENT = "WaqyaBot/1.0 (+https://waqya.com)"

# Words that produce useless stock photos when used alone as search terms.
_STOP_VISUAL = {
    "a", "an", "the", "and", "or", "of", "in", "on", "to", "for", "with", "from",
    "is", "are", "was", "were", "be", "been", "being", "its", "it's", "this", "that",
    "when", "what", "why", "how", "who", "whom", "whose", "which", "will", "would",
    "could", "should", "can", "may", "might", "must", "not", "no", "yes", "just",
    "into", "over", "under", "after", "before", "about", "against", "between",
    "through", "during", "again", "further", "then", "once", "here", "there",
    "all", "each", "few", "more", "most", "other", "some", "such", "than", "too",
    "very", "s", "t", "don", "now", "new", "says", "said", "amid", "raises",
    "fears", "raises", "challenge", "impossible", "becomes", "again", "first",
    "price", "cut", "got", "just", "pack", "capable", "story", "news", "latest",
    "update", "explainer", "analysis", "commentary", "opinion", "breaking",
    "instability", "impact", "crisis", "concern", "concerns", "warning",
    "warnings", "threat", "threats", "risk", "risks", "hope", "hopes",
    "regional", "global", "major", "massive", "sudden", "growing", "rising",
}

# Desk → concrete scene phrases Pexels handles well.
_DESK_SCENES: dict[str, list[str]] = {
    "middle-east": [
        "Middle East city skyline dusk",
        "Arabic street market crowd",
        "desert highway border checkpoint",
    ],
    "south-asia": [
        "South Asia city monsoon street",
        "New Delhi parliament building",
        "Karachi harbor shipping",
    ],
    "united-kingdom": [
        "London parliament Big Ben",
        "UK politics Downing Street",
        "British newspaper newsroom",
    ],
    "united-states": [
        "Washington DC Capitol building",
        "White House exterior day",
        "US flag congress hearing",
    ],
    "war-conflict": [
        "soldiers military convoy desert",
        "damaged city buildings conflict",
        "military checkpoint border",
    ],
    "diplomacy": [
        "diplomats handshake summit table",
        "UN general assembly hall",
        "flags international summit",
    ],
    "technology-ai": [
        "server room data center lights",
        "circuit board microchip closeup",
        "AI robot hand computer screen",
    ],
    "markets-finance": [
        "stock exchange trading floor",
        "Wall Street stock tickers",
        "financial charts laptop desk",
    ],
    "business-economy": [
        "container ship cargo port",
        "office skyline business district",
        "factory production line workers",
    ],
    "health-medicine": [
        "hospital corridor doctors",
        "medical laboratory microscope",
        "vaccine syringe sterile tray",
    ],
    "climate-environment": [
        "flooded street climate disaster",
        "smoke pollution industrial plant",
        "solar panels renewable energy",
    ],
    "fashion-style": [
        "runway fashion show models",
        "designer clothing boutique rack",
        "fashion week street style",
    ],
    "entertainment-arts": [
        "film camera cinema set",
        "concert stage lights crowd",
        "retro gaming console desk",
    ],
    "politics-government": [
        "parliament assembly chamber",
        "ballot box election voting",
        "government building columns",
    ],
    "science": [
        "laboratory research scientist",
        "telescope observatory night sky",
        "particle physics experiment",
    ],
}


@dataclass
class FetchedImage:
    data: bytes
    filename: str
    mime_type: str
    alt_text: str
    credit: str
    pexels_id: Optional[int] = None
    source: str = "pexels"  # pexels | commons | openverse
    wp_media_id: Optional[int] = None
    wp_url: Optional[str] = None


@dataclass
class ArticleImages:
    featured: Optional[FetchedImage] = None
    inline: list[FetchedImage] = field(default_factory=list)


def _load_config() -> dict:
    with open(CONFIG_PATH) as f:
        return yaml.safe_load(f)


def _download(url: str, timeout: int = 25) -> Optional[bytes]:
    try:
        resp = requests.get(url, timeout=timeout, headers={"User-Agent": USER_AGENT})
        resp.raise_for_status()
        if len(resp.content) < 1024:
            return None
        return resp.content
    except Exception:
        log.exception("Image download failed: %s", url)
        return None


def _pexels_key() -> str:
    return os.environ.get("PEXELS_API_KEY", "").strip()


def _clean_query(text: str, *, max_words: int = 6) -> str:
    """Short, safe search string for stock photo APIs."""
    text = html.unescape(re.sub(r"<[^>]+>", "", text or ""))
    text = re.sub(r"[^\w\s'-]", " ", text)
    words = [w for w in text.split() if w and w.lower() not in _STOP_VISUAL]
    return " ".join(words[:max_words]) if words else ""


def _extract_entities(headline: str, tags: list[str]) -> list[str]:
    """Pull likely place/person/org nouns for photo search."""
    out: list[str] = []
    seen: set[str] = set()

    def add(raw: str) -> None:
        q = _clean_query(raw, max_words=4)
        key = q.lower()
        if len(q) < 3 or key in seen:
            return
        # Drop leftover abstract singletons after stop-word stripping.
        toks = key.split()
        if len(toks) == 1 and (toks[0] in _STOP_VISUAL or len(toks[0]) < 4):
            return
        if all(t in _STOP_VISUAL for t in toks):
            return
        seen.add(key)
        out.append(q)

    for m in re.finditer(r"\b([A-Z][a-z]+(?:\s+[A-Z][a-z]+){0,3})\b", headline or ""):
        phrase = m.group(1)
        # Skip capitalized verbs / fillers at start of title-case sentence fragments.
        first = phrase.split()[0].lower()
        if first in _STOP_VISUAL or first.endswith("ing"):
            if " " not in phrase:
                continue
            phrase = " ".join(phrase.split()[1:])
        add(phrase)

    for tag in tags or []:
        if " " in tag or tag[:1].isupper() or "-" not in tag:
            add(tag)

    return out[:8]


def _desk_scenes(desk: str) -> list[str]:
    if not desk:
        return []
    key = desk.strip().lower().replace("_", "-")
    return list(_DESK_SCENES.get(key, []))


def _build_visual_queries(
    headline: str,
    image_query: str,
    tags: list[str],
    desk: str,
    *,
    count: int,
) -> list[str]:
    """Concrete, distinct Pexels queries ordered by expected relevance."""
    queries: list[str] = []
    seen: set[str] = set()

    def add(q: str) -> None:
        q = (q or "").strip()[:80]
        key = q.lower()
        if not q or key in seen:
            return
        # Reject overly abstract single words.
        words = key.split()
        if len(words) == 1 and words[0] in _STOP_VISUAL:
            return
        seen.add(key)
        queries.append(q)

    # Topical scenes only. Named people and organisations are handled by the
    # entity lookup; asking a stock library for them returned lookalikes.
    llm_q = _clean_query(image_query, max_words=5)
    if llm_q:
        add(llm_q)

    for scene in _desk_scenes(desk):
        add(scene)

    if not queries:
        add("world news journalism")

    return queries[: max(count, 6)]



_PERSON_STORY_RE = re.compile(
    r"\b("
    r"dies?|died|passes?\s+away|passed\s+away|obituar|"
    r"tributes?\s+paid|funeral|mourning|grief for|in\s+memoriam|"
    r"killed|assassinated|late\s+[A-Z]|"
    r"death(?!\s+sentence|\s+toll|\s+row)"
    r")\b",
    re.I,
)

_GENERIC_NAME_BITS = {
    "Death", "Grief", "Nation", "System", "Icon", "Attention", "Collective",
    "Reflection", "Tribute", "Tributes", "Presenter", "Senator", "Former",
    "Emir", "Global", "Huge", "Crowds", "Street", "Streets", "Future",
}


def _html_unescape_url(url: str) -> str:
    return html.unescape((url or "").replace("&#038;", "&")).strip()


def detect_person_subjects(headline: str, tags: list[str] | None = None) -> list[str]:
    """Named people who must appear in the hero when the story is about them."""
    headline = html.unescape(headline or "")
    if not _PERSON_STORY_RE.search(headline) and not re.search(
        r"\bDeath\b|\bDies\b|\bFuneral\b", headline
    ):
        return []

    subjects: list[str] = []
    seen: set[str] = set()

    def add(name: str) -> None:
        name = re.sub(r"\s+", " ", (name or "").strip(" ,.—–-'\"")).strip()
        name = re.sub(r"['’]s$", "", name)
        if len(name.split()) < 2 and len(name) < 5:
            return
        if any(bit.lower() == name.lower() for bit in _GENERIC_NAME_BITS):
            return
        key = name.lower()
        if key in seen or len(name) < 4:
            return
        toks = [t for t in re.findall(r"[A-Za-z]+", name) if t.lower() not in _STOP_VISUAL]
        if not toks or all(t in _GENERIC_NAME_BITS for t in toks):
            return
        seen.add(key)
        subjects.append(name)

    for pat in (
        r"^([A-Z][a-z]+(?:\s+[A-Z][a-z'\-]+){1,4})['’]s\s+(?:Death|Funeral|Legacy)",
        r"\b([A-Z][a-z]+(?:\s+[A-Z][a-z'\-]+){0,3})['’]s\s+funeral\b",
        r"(?:Death|Deaths|Funeral|Obituary|Tributes?(?:\s+paid)?(?:\s+to)?)\s+(?:of\s+|to\s+)?"
        r"(?:TV presenter\s+|US Senator\s+|Senator\s+|actor\s+)?"
        r"([A-Z][a-z]+(?:\s+[A-Z][a-z'\-]+){1,4})",
        r"(Sheikh\s+[A-Z][a-z]+(?:\s+(?:bin|ibn|al|Al|von|de|da|van)\s+[A-Z][a-z]+)+)",
        r"(?:US Senator|Senator|President|King|Queen|Prime Minister)\s+"
        r"([A-Z][a-z]+(?:\s+[A-Z][a-z]+){1,3})",
        r"^([A-Z][a-z]+(?:\s+[A-Z][a-z'\-]+){1,3})\s+(?:dies|died|passes|passed)",
        r"\b((?:[A-Z][a-z]+\s+){1,2}[A-Z][a-z]+)\s+dies\b",
        r"^([A-Z][a-z]+(?:\s+[A-Z][a-z'\-]+){1,3})\s*[:—–-]",
    ):
        for m in re.finditer(pat, headline):
            add(m.group(m.lastindex or 1))

    for tag in tags or []:
        if re.search(r"\s", tag) and tag[:1].isupper():
            add(tag)

    return subjects[:3]


def _subject_tokens(name: str) -> list[str]:
    return [
        t.lower()
        for t in re.findall(r"[A-Za-z]+", name)
        if len(t) >= 3 and t.lower() not in _STOP_VISUAL and t not in _GENERIC_NAME_BITS
    ]


def _photo_matches_subject(photo: dict, subjects: list[str]) -> bool:
    if not subjects:
        return True
    hay = " ".join(
        [
            (photo.get("alt") or ""),
            (photo.get("url") or ""),
            (photo.get("photographer") or ""),
        ]
    ).lower()
    for name in subjects:
        toks = _subject_tokens(name)
        if not toks:
            continue
        if toks[-1] in hay:
            return True
        if len(toks) >= 2 and all(t in hay for t in toks[-2:]):
            return True
    return False


def _photo_relevance(photo: dict, query: str) -> int:
    """Score how well a Pexels result matches the search intent."""
    hay = " ".join(
        [
            (photo.get("alt") or ""),
            (photo.get("url") or ""),
        ]
    ).lower()
    score = 0
    for token in re.findall(r"[a-z0-9]+", (query or "").lower()):
        if len(token) < 3 or token in _STOP_VISUAL:
            continue
        if token in hay:
            score += 2
    if any(w in hay for w in ("selfie", "studio backdrop", "fashion model")):
        score -= 2
    return score


def _photo_to_image(
    photo: dict,
    idx: int,
    query: str,
    *,
    exclude_pexels: set[str] | None = None,
    allow_reuse: bool = False,
) -> Optional[FetchedImage]:
    pexels_id = photo.get("id")
    if pexels_id is not None:
        pid = str(pexels_id)
        if exclude_pexels and pid in exclude_pexels:
            return None
        if not allow_reuse and is_image_used(pexels_id=pexels_id):
            return None

    # large2x is up to 1880px wide; "large" (940px) is below Google Discover's 1200px floor.
    srcs = photo.get("src", {})
    src = srcs.get("large2x") or srcs.get("large") or srcs.get("medium")
    if not src:
        return None
    data = _download(src)
    if not data:
        return None
    if not allow_reuse and is_image_used(data, pexels_id=pexels_id):
        return None

    photographer = html.escape(photo.get("photographer") or "Pexels")
    link = photo.get("url") or "https://www.pexels.com"
    credit = (
        f'Photo: <a href="{html.escape(link, quote=True)}" '
        f'rel="noopener noreferrer" target="_blank">{photographer}</a> / Pexels'
    )
    alt = (photo.get("alt") or query or "News photo").strip()[:120]
    return FetchedImage(
        data=data,
        filename=f"image-{idx}.jpg",
        mime_type="image/jpeg",
        alt_text=alt,
        credit=credit,
        pexels_id=int(pexels_id) if pexels_id is not None else None,
    )


def _pexels_search(
    query: str,
    per_page: int = 4,
    start_page: int = 1,
    max_pages: int = 4,
    *,
    exclude_pexels: set[str] | None = None,
    require_subjects: list[str] | None = None,
    allow_reuse: bool = False,
) -> list[FetchedImage]:
    api_key = _pexels_key()
    if not api_key or not query:
        if not api_key:
            log.warning("PEXELS_API_KEY not set")
        return []

    candidates: list[tuple[int, dict]] = []
    try:
        for page in range(start_page, start_page + max_pages):
            resp = requests.get(
                "https://api.pexels.com/v1/search",
                params={
                    "query": query,
                    "per_page": min(15, max(per_page * 3, 12)),
                    "page": page,
                    "orientation": "landscape",
                },
                headers={"Authorization": api_key},
                timeout=20,
            )
            resp.raise_for_status()
            photos = resp.json().get("photos", [])
            if not photos:
                break
            for photo in photos:
                if require_subjects and not _photo_matches_subject(photo, require_subjects):
                    continue
                score = _photo_relevance(photo, query)
                # No match at all between the query and the photo's description:
                # leave the slot empty rather than fill it with a stranger.
                if score < 2:
                    continue
                candidates.append((score, photo))
            if len(candidates) >= per_page * 4:
                break

        candidates.sort(key=lambda x: x[0], reverse=True)
        out: list[FetchedImage] = []
        for _score, photo in candidates:
            if len(out) >= per_page:
                break
            img = _photo_to_image(
                photo,
                len(out) + 1,
                query,
                exclude_pexels=exclude_pexels,
                allow_reuse=allow_reuse,
            )
            if img:
                out.append(img)
        return out
    except Exception:
        log.exception("Pexels search failed: %s", query)
        return []


# --- Free, licensed entity photos: Wikidata -> Wikimedia Commons, then Openverse ---

# Licences we can republish with a credit line. Anything else (fair use, "see
# file page", NC/ND variants, unknown) is rejected.
_FREE_LICENSE_RE = re.compile(
    r"^(public domain|pd\b|pd-|cc0|cc[ -]by(?:[ -]sa)?[ -]\d|ogl)", re.I
)
_NOT_A_PHOTO_RE = re.compile(
    r"(logo|signature|coat of arms|flag of|icon|diagram|chart|map of|locator|"
    r"seal of|emblem|wordmark|\.svg|screenshot)",
    re.I,
)
# A real person's portrait must never illustrate a crime or allegation story:
# a namesake's face there is a defamation risk, not a styling problem.
_CRIME_RE = re.compile(
    r"\b(charged|arrest(?:ed|s)?|accused|suspect(?:ed|s)?|murder(?:ed|s)?|rape[ds]?|"
    r"convicted|sentenced|on trial|stabb\w+|shot dead|kill(?:ed|er|ing|s)?|abus\w+|"
    r"fraud|assault\w*|allegations?|alleged(?:ly)?|scandal)\b",
    re.I,
)
_ENTITY_STOP = {"the", "and", "for", "group", "inc", "ltd", "plc", "corp", "company", "city", "state"}
_NO_ENTITY = {"", "none", "n/a", "na", "-", "unknown", "null"}


def _wm_get(url: str, params: dict) -> dict:
    resp = requests.get(
        url,
        params={**params, "format": "json"},
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
        timeout=15,
    )
    resp.raise_for_status()
    return resp.json()


def _wikidata_lookup(name: str) -> Optional[dict]:
    """Resolve a name to a Wikidata entity, only on an exact label/alias match."""
    name = re.sub(r"\s+", " ", (name or "").strip())
    if name.lower() in _NO_ENTITY or len(name) < 3:
        return None
    try:
        hits = _wm_get(
            "https://www.wikidata.org/w/api.php",
            {"action": "wbsearchentities", "search": name, "language": "en", "limit": 5},
        ).get("search", [])
        hit = next(
            (
                h
                for h in hits
                if (h.get("match") or {}).get("type") in ("label", "alias")
                and ((h.get("match") or {}).get("text") or "").strip().lower() == name.lower()
            ),
            None,
        )
        if not hit:
            return None
        claims = (
            _wm_get(
                "https://www.wikidata.org/w/api.php",
                {"action": "wbgetentities", "ids": hit["id"], "props": "claims"},
            )
            .get("entities", {})
            .get(hit["id"], {})
            .get("claims", {})
        )

        def _values(prop: str) -> list:
            out = []
            for c in claims.get(prop, []):
                v = ((c.get("mainsnak") or {}).get("datavalue") or {}).get("value")
                if v is not None:
                    out.append(v)
            return out

        instance_of = [v.get("id") for v in _values("P31") if isinstance(v, dict)]
        p18 = [v for v in _values("P18") if isinstance(v, str)]
        return {
            "id": hit["id"],
            "label": hit.get("label") or name,
            "description": hit.get("description") or "",
            "is_human": "Q5" in instance_of,
            # Countries are too broad for one photo to mean anything ("Iran" returned
            # a caravanserai); those stories use a topical stock photo instead.
            "is_country": bool({"Q6256", "Q3624078"} & set(instance_of)),
            "p18": p18[0] if p18 else "",
        }
    except Exception:
        log.exception("Wikidata lookup failed for %s", name)
        return None


def _entity_tokens(label: str) -> list[str]:
    return [
        t.lower()
        for t in re.findall(r"[^\W\d_]{3,}", label or "", re.UNICODE)
        if t.lower() not in _ENTITY_STOP
    ]


def _commons_files(params: dict) -> list[dict]:
    """Commons file pages with size, licence and author, in result order."""
    data = _wm_get(
        "https://commons.wikimedia.org/w/api.php",
        {
            "action": "query",
            "prop": "imageinfo",
            "iiprop": "url|size|mime|extmetadata",
            "iiurlwidth": 1280,
            "iiextmetadatafilter": "LicenseShortName|LicenseUrl|Artist|ImageDescription",
            **params,
        },
    )
    pages = list((data.get("query") or {}).get("pages", {}).values())
    pages.sort(key=lambda p: p.get("index", 0))
    out: list[dict] = []
    for p in pages:
        info = (p.get("imageinfo") or [{}])[0]
        if not info.get("url"):
            continue
        meta = info.get("extmetadata") or {}

        def _m(key: str) -> str:
            return html.unescape(re.sub(r"<[^>]+>", "", (meta.get(key) or {}).get("value") or "")).strip()

        width = int(info.get("width") or 0)
        out.append(
            {
                "title": p.get("title", ""),
                "url": info.get("thumburl") if width > 1280 and info.get("thumburl") else info["url"],
                "page": info.get("descriptionurl") or "",
                "width": width,
                "height": int(info.get("height") or 0),
                "mime": info.get("mime") or "",
                "license": _m("LicenseShortName"),
                "license_url": _m("LicenseUrl"),
                "artist": re.sub(r"\s+", " ", _m("Artist"))[:60],
                "description": _m("ImageDescription")[:300],
            }
        )
    return out


def _commons_usable(c: dict, *, min_width: int) -> bool:
    return (
        c["mime"] in ("image/jpeg", "image/png")
        and c["width"] >= min_width
        and bool(_FREE_LICENSE_RE.match(c["license"]))
        and not _NOT_A_PHOTO_RE.search(c["title"])
    )


def _commons_to_image(c: dict, entity_label: str) -> Optional[FetchedImage]:
    data = _download(c["url"], timeout=30)
    if not data:
        # Wikimedia allows two concurrent media downloads and answers bursts with 429.
        time.sleep(4)
        data = _download(c["url"], timeout=30)
    if not data:
        return None
    ext = "png" if c["mime"] == "image/png" else "jpg"
    title = re.sub(r"^File:", "", c["title"])
    title = re.sub(r"\.[A-Za-z]{3,4}$", "", title)
    title = re.sub(r"\s*\(\d{6,}\)\s*$", "", title).replace("_", " ").strip()
    alt = title if entity_label.split()[-1].lower() in title.lower() else f"{entity_label}: {title}"
    artist = html.escape(c["artist"] or "Wikimedia Commons contributor")
    licence = html.escape(c["license"])
    if c["license_url"]:
        licence = (
            f'<a href="{html.escape(c["license_url"], quote=True)}" '
            f'rel="noopener noreferrer license" target="_blank">{licence}</a>'
        )
    credit = (
        f'Photo: <a href="{html.escape(c["page"], quote=True)}" rel="noopener noreferrer" '
        f'target="_blank">{artist}</a> / Wikimedia Commons ({licence})'
    )
    return FetchedImage(
        data=data,
        filename=f"commons-{abs(hash(c['title'])) % 100000}.{ext}",
        mime_type=c["mime"],
        alt_text=alt[:120],
        credit=credit,
        source="commons",
    )


def _from_commons(entity: dict) -> Optional[FetchedImage]:
    """Photo of the actual person, organisation or place, with licence and credit."""
    label = entity["label"]
    tokens = _entity_tokens(label)
    if not tokens:
        return None
    try:
        found = _commons_files(
            {
                "generator": "search",
                "gsrsearch": f'"{label}" filetype:bitmap filew:>1199',
                "gsrnamespace": 6,
                "gsrlimit": 12,
            }
        )
    except Exception:
        log.exception("Commons search failed for %s", label)
        found = []

    def _names_entity(c: dict) -> bool:
        title = c["title"].lower()
        if entity["is_human"]:
            return tokens[-1] in title  # surname in the file name
        hay = f"{title} {c['description'].lower()}"
        return all(t in hay for t in tokens[:3])

    # Places and organisations: the curated lead image is usually the best one.
    if not entity["is_human"] and entity.get("p18"):
        try:
            for c in _commons_files({"titles": f"File:{entity['p18']}"}):
                if _commons_usable(c, min_width=1200) and c["height"] and c["width"] / c["height"] >= 1.2:
                    img = _commons_to_image(c, label)
                    if img:
                        return img
        except Exception:
            log.exception("Commons P18 lookup failed for %s", label)

    good = [c for c in found if _commons_usable(c, min_width=1200) and _names_entity(c)]
    # Wide images first: a featured slot wants roughly 16:9.
    good.sort(key=lambda c: 0 if c["height"] and c["width"] / c["height"] >= 1.2 else 1)
    for c in good[:3]:
        img = _commons_to_image(c, label)
        if img:
            return img

    if entity.get("p18"):
        try:
            lead = _commons_files({"titles": f"File:{entity['p18']}"})
        except Exception:
            log.exception("Commons P18 lookup failed for %s", label)
            lead = []
        for c in lead:
            if _commons_usable(c, min_width=800):
                return _commons_to_image(c, label)
    return None


def _from_openverse(entity: dict) -> Optional[FetchedImage]:
    """Creative Commons photo of an organisation or place (not used for people)."""
    label = entity["label"]
    tokens = _entity_tokens(label)
    if not tokens:
        return None
    try:
        resp = requests.get(
            "https://api.openverse.org/v1/images/",
            params={
                "q": f'"{label}"',
                "license_type": "commercial",
                "aspect_ratio": "wide",
                "page_size": 12,
            },
            headers={"User-Agent": USER_AGENT},
            timeout=15,
        )
        resp.raise_for_status()
        results = resp.json().get("results", [])
    except Exception:
        log.exception("Openverse search failed for %s", label)
        return None

    for r in results:
        title = (r.get("title") or "").strip()
        if int(r.get("width") or 0) < 1200 or not r.get("url"):
            continue
        if "nd" in (r.get("license") or "") or _NOT_A_PHOTO_RE.search(title):
            continue
        if not all(t in title.lower() for t in tokens[:3]):
            continue
        data = _download(r["url"], timeout=30)
        if not data:
            continue
        licence = f"CC {(r.get('license') or '').upper()} {r.get('license_version') or ''}".strip()
        if r.get("license") in ("cc0", "pdm"):
            licence = "Public domain"
        licence_html = html.escape(licence)
        if r.get("license_url"):
            licence_html = (
                f'<a href="{html.escape(r["license_url"], quote=True)}" '
                f'rel="noopener noreferrer license" target="_blank">{licence_html}</a>'
            )
        landing = html.escape(r.get("foreign_landing_url") or r["url"], quote=True)
        creator = html.escape((r.get("creator") or "Unknown author")[:60])
        return FetchedImage(
            data=data,
            filename=f"openverse-{abs(hash(r['url'])) % 100000}.jpg",
            mime_type="image/jpeg",
            alt_text=title[:120] or label,
            credit=(
                f'Photo: <a href="{landing}" rel="noopener noreferrer" target="_blank">'
                f"{creator}</a> ({licence_html})"
            ),
            source="openverse",
        )
    return None


def _entity_photo(names: list[str], headline: str, desk: str) -> Optional[FetchedImage]:
    crime = bool(_CRIME_RE.search(headline or "")) or desk.strip().lower() == "crime-justice"
    for name in names[:2]:
        entity = _wikidata_lookup(name)
        if not entity:
            log.info("No exact Wikidata match for image entity '%s'", name)
            continue
        if entity.get("is_country"):
            continue
        if entity["is_human"] and crime:
            log.info("Skipping portrait of '%s' on a crime/allegation story", entity["label"])
            continue
        img = _from_commons(entity)
        if not img and not entity["is_human"]:
            img = _from_openverse(entity)
        if img:
            log.info("Entity photo for '%s' (%s) from %s", entity["label"], entity["id"], img.source)
            return img
    return None


def fetch_article_images(
    headline: str,
    image_query: str,
    source_url: str,
    tags: list[str] | None = None,
    *,
    desk: str = "",
    exclude_pexels: set[str] | None = None,
    batch_ctx: ImageBatchContext | None = None,
    allow_reuse: bool = False,
    image_entity: str = "",
) -> ArticleImages:
    """
    Fetch 1 featured + N inline images.

    Order: a licensed photo of the story's main person, organisation or place
    (Wikimedia Commons, then Openverse), then topical Pexels stock. The source
    article's own og:image is never copied: it belongs to the publisher or a
    photo agency, and a "Source" credit is not a licence.
    """
    config = _load_config()
    img_cfg = config.get("images", {})
    if not img_cfg.get("enabled", True):
        return ArticleImages()

    inline_count = int(img_cfg.get("inline_count", 1))
    total_needed = 1 + inline_count
    tag_list = list(tags or [])
    subjects = detect_person_subjects(headline, tag_list)

    queries = _build_visual_queries(headline, image_query, tag_list, desk, count=6)

    collected: list[FetchedImage] = []
    merged_exclude: set[str] = set(exclude_pexels or set())
    if batch_ctx:
        merged_exclude |= batch_ctx.exclude_pexels

    def _add(img: FetchedImage) -> bool:
        fp = fingerprint(img.data)
        # A politician's portrait may legitimately repeat across stories.
        if img.source == "pexels" and batch_ctx and batch_ctx.is_session_duplicate(img.data):
            return False
        if fp in {fingerprint(x.data) for x in collected}:
            return False
        collected.append(img)
        if batch_ctx:
            batch_ctx.reserve(img)
        if img.pexels_id is not None:
            merged_exclude.add(str(img.pexels_id))
        return True

    if img_cfg.get("entity_photos", True):
        names = [image_entity] if (image_entity or "").strip().lower() not in _NO_ENTITY else []
        names += [s for s in subjects if s not in names]
        if names:
            photo = _entity_photo(names, headline, desk)
            if photo:
                _add(photo)

    for q in queries:
        if len(collected) >= total_needed:
            break
        need = total_needed - len(collected)
        batch = _pexels_search(
            q,
            per_page=max(need, 2),
            start_page=1,
            max_pages=2,
            exclude_pexels=merged_exclude,
            allow_reuse=allow_reuse,
        )
        for img in batch:
            if len(collected) >= total_needed:
                break
            _add(img)

    result = ArticleImages()
    if collected:
        result.featured = collected[0]
        result.inline = collected[1 : 1 + inline_count]
        for img in collected:
            mark_image_used(img.data, img.pexels_id, context=headline[:120])
        log.info(
            "Images for '%s': featured from %s + %d inline (queries=%s)",
            headline[:50],
            result.featured.source,
            len(result.inline),
            "; ".join(queries[:3]),
        )
    else:
        log.warning("No images found for: %s", headline)
    return result


def fetch_featured_image(
    headline: str,
    image_query: str,
    source_url: str,
    tags: list[str] | None = None,
) -> Optional[FetchedImage]:
    images = fetch_article_images(headline, image_query, source_url, tags)
    return images.featured

"""
Article generator — takes raw news stories and produces
original commentary articles via the OpenAI API.
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import yaml

from llm_client import LLMAuthError, LLMError, chat_completion, ensure_providers

log = logging.getLogger(__name__)

PROMPTS_DIR = Path(__file__).parent / "prompts"
CONFIG_PATH = Path(__file__).parent / "config.yaml"


def _load_prompt(name: str) -> str:
    return (PROMPTS_DIR / f"{name}.md").read_text()


def _load_config() -> dict:
    with open(CONFIG_PATH) as f:
        return yaml.safe_load(f)


@dataclass
class Article:
    headline: str
    body: str
    meta_description: str
    tags: list[str]
    excerpt: str
    category: str
    source_title: str
    source_url: str
    source_name: str
    image_query: str = ""
    image_entity: str = ""
    images: object = None  # image_fetcher.ArticleImages
    waqya_read: str = ""
    source_story: dict | None = None
    quality_score: int = 0
    is_breaking: bool = False
    focus_keyword: str = ""
    seo_title: str = ""
    headline_ar: str = ""
    headline_ur: str = ""
    iptc_topic: str = ""
    iptc_code: str = ""
    iptc_label: str = ""
    wp_category: str = ""
    subjects: list[str] = None
    regions: list[str] = None
    article_format: str = ""
    interview_tone: str = ""
    llm_body_provider: str = ""
    llm_headline_provider: str = ""
    llm_body_model: str = ""
    llm_headline_model: str = ""

    def __post_init__(self):
        if self.subjects is None:
            self.subjects = []
        if self.regions is None:
            self.regions = []


def generate_article(story: dict, config: dict) -> Optional[Article]:
    """
    Generate a full commentary article for a single news story.
    Returns None on failure.
    """
    if story.get("story_format") == "on_the_record":
        return generate_on_the_record(story, config)

    from taxonomy import (
        normalize_tags,
        primary_catalog_for_prompt,
        region_tags_list,
        resolve_primary,
        topic_tags_list,
    )

    commentary_prompt = _load_prompt("commentary")
    headline_prompt = (
        _load_prompt("headline")
        .replace("{{IPTC_CATALOG}}", primary_catalog_for_prompt())
        .replace("{{REGION_TAGS}}", ", ".join(region_tags_list()[:25]))
        .replace("{{TOPIC_TAGS}}", ", ".join(topic_tags_list()[:25]))
    )

    from editorial_calendar import today_focus
    from taxonomy import suggest_primary_from_story

    suggested_primary = story.get("suggested_primary") or suggest_primary_from_story(
        story["title"], story.get("summary", ""), story.get("category")
    )
    cal_focus = today_focus(config)

    user_input = (
        f"NEWS STORY\n"
        f"Title: {story['title']}\n"
        f"Source: {story['source']}\n"
        f"Summary: {story['summary']}\n"
        f"URL: {story['url']}\n"
        f"Published: {story.get('published', 'Unknown')}\n"
        f"Suggested desk (editorial section): {suggested_primary}\n"
    )
    if cal_focus:
        user_input += f"{cal_focus}\n"

    source_text = (story.get("source_text") or "").strip()
    if source_text:
        user_input += (
            f"\nSOURCE ARTICLE TEXT from {story['source']} "
            "(use for facts only; never reuse its sentences or phrasing):\n"
            f"{source_text}\n"
        )
    related = story.get("related") or []
    if related:
        user_input += "\nOTHER OUTLETS COVERING THIS (headlines only):\n" + "\n".join(
            f"- {r['title']} ({r['publisher']})" for r in related
        ) + "\n"

    from yoast_seo import suggest_focus_keyword

    pre_focus = suggest_focus_keyword(
        headline=story.get("title", ""),
        summary=story.get("summary", ""),
        primary_key=suggested_primary,
    )
    # No keyphrase quota: the regex guess ("Balancing Act", "Trump trumps") was
    # repeated 3-5 times per article and read as stuffing. ``pre_focus`` is only
    # the fallback if the headline step returns no FOCUS_KEYWORD.

    # Step 1: Generate the article body (Gemini → Groq fallback)
    try:
        body, body_provider, body_model = chat_completion(
            system=commentary_prompt,
            user=user_input,
            config=config,
            task="body",
        )
    except (LLMError, LLMAuthError):
        log.exception("Body generation failed for: %s", story["title"])
        raise

    # Step 2: Generate headline + metadata (Groq → Gemini fallback)
    try:
        meta_raw, headline_provider, headline_model = chat_completion(
            system=headline_prompt,
            # The source headline carries the entities readers search for.
            user=f"SOURCE HEADLINE: {story['title']}\nSOURCE: {story['source']}\n\nARTICLE:\n{body}",
            config=config,
            task="headline",
        )
    except (LLMError, LLMAuthError):
        log.exception("Headline generation failed for: %s", story["title"])
        raise

    parsed = _parse_headline_response(meta_raw)
    headline = parsed["headline"] or story["title"]
    meta_desc = parsed["meta"] or parsed["excerpt"] or body[:155]
    excerpt = parsed["excerpt"] or meta_desc
    image_query = parsed["image_query"]

    suggested = story.get("suggested_primary") or story.get("_suggested_primary")
    primary = resolve_primary(
        parsed.get("primary") or suggested or parsed.get("iptc_topic") or parsed.get("category"),
        feed_category=story.get("category"),
        title=story.get("title", ""),
        summary=story.get("summary", ""),
    )
    # Avoid catch-all desk when a specific desk fits the story
    if primary["primary_key"] == "current-affairs" and suggested and suggested != "current-affairs":
        alt = resolve_primary(suggested, feed_category=story.get("category"))
        if alt["primary_key"] != "current-affairs":
            primary = alt
    region_tags = [
        r.strip()
        for r in (parsed.get("region_tags") or parsed.get("regions", "")).split(",")
        if r.strip()
    ]
    topic_tag_list = [
        t.strip() for t in parsed.get("topic_tags", "").split(",") if t.strip()
    ]
    subjects = [s.strip() for s in parsed.get("subjects", "").split(",") if s.strip()]
    tags = normalize_tags(
        parsed["tags"],
        regions=region_tags,
        topic_tags=topic_tag_list,
        max_tags=8,
    )
    waqya_read = parsed.get("waqya_read", "")
    from yoast_seo import build_meta_description, build_seo_title

    focus = parsed.get("focus_keyword") or pre_focus
    seo_title = parsed.get("seo_title") or build_seo_title(focus, headline)
    meta_desc = build_meta_description(focus, meta_desc, headline)

    return Article(
        headline=headline,
        body=body,
        meta_description=meta_desc,
        focus_keyword=focus,
        seo_title=seo_title,
        tags=tags,
        excerpt=excerpt,
        category=primary["primary_key"],
        source_title=story["title"],
        source_url=story["url"],
        source_name=story["source"],
        image_query=image_query,
        image_entity=parsed.get("image_entity", ""),
        waqya_read=waqya_read,
        source_story=story,
        iptc_topic=primary["primary_key"],
        iptc_code=parsed.get("iptc_code") or primary["iptc_code"],
        iptc_label=primary["label"],
        wp_category=primary["wp_category"],
        subjects=subjects,
        regions=region_tags,
        headline_ar=parsed.get("headline_ar", ""),
        headline_ur=parsed.get("headline_ur", ""),
        llm_body_provider=body_provider,
        llm_headline_provider=headline_provider,
        llm_body_model=body_model,
        llm_headline_model=headline_model,
    )


def generate_on_the_record(story: dict, config: dict) -> Optional[Article]:
    """On The Record interview review with assigned tone."""
    from interview_review import pick_interview_tone
    from taxonomy import (
        normalize_tags,
        primary_catalog_for_prompt,
        region_tags_list,
        resolve_primary,
        suggest_primary_from_story,
        topic_tags_list,
    )

    tone = story.get("interview_tone") or pick_interview_tone(
        story, config.get("on_the_record", {}).get("tones")
    )
    review_prompt = (
        _load_prompt("interview-review")
        .replace("{{TONE}}", tone)
    )
    headline_prompt = (
        _load_prompt("headline")
        .replace("{{IPTC_CATALOG}}", primary_catalog_for_prompt())
        .replace("{{REGION_TAGS}}", ", ".join(region_tags_list()[:25]))
        .replace("{{TOPIC_TAGS}}", ", ".join(topic_tags_list()[:25]))
    )

    suggested_primary = story.get("suggested_primary") or suggest_primary_from_story(
        story["title"], story.get("summary", ""), story.get("category")
    )
    if suggested_primary == "current-affairs":
        suggested_primary = config.get("on_the_record", {}).get("default_desk", "united-states")

    from yoast_seo import suggest_focus_keyword

    pre_focus = suggest_focus_keyword(
        headline=story.get("title", ""),
        summary=story.get("summary", ""),
        primary_key=suggested_primary,
    )

    user_input = (
        f"ON THE RECORD — INTERVIEW REVIEW\n"
        f"Assigned tone: {tone}\n"
        f"Title: {story['title']}\n"
        f"Source: {story['source']}\n"
        f"Summary: {story['summary']}\n"
        f"URL: {story['url']}\n"
        f"Published: {story.get('published', 'Unknown')}\n"
        f"Desk: {suggested_primary}\n"
        f"SEO FOCUS KEYPHRASE: {pre_focus}\n"
    )

    try:
        body, body_provider, body_model = chat_completion(
            system=review_prompt,
            user=user_input,
            config=config,
            task="body",
        )
    except (LLMError, LLMAuthError):
        log.exception("On The Record body failed: %s", story["title"])
        raise

    try:
        meta_raw, headline_provider, headline_model = chat_completion(
            system=headline_prompt
            + "\n\nThis is an On The Record interview review. Headline should signal opinion/review, not neutral wire copy.",
            user=body,
            config=config,
            task="headline",
        )
    except (LLMError, LLMAuthError):
        log.exception("On The Record headline failed: %s", story["title"])
        raise

    parsed = _parse_headline_response(meta_raw)
    headline = parsed["headline"] or story["title"]
    meta_desc = parsed["meta"] or parsed["excerpt"] or body[:155]
    excerpt = parsed["excerpt"] or meta_desc
    image_query = parsed["image_query"] or f"{story['title']} interview"

    primary = resolve_primary(
        parsed.get("primary") or suggested_primary,
        feed_category=story.get("category"),
        title=story.get("title", ""),
        summary=story.get("summary", ""),
    )
    region_tags = [
        r.strip()
        for r in (parsed.get("region_tags") or parsed.get("regions", "")).split(",")
        if r.strip()
    ]
    topic_tag_list = [
        t.strip() for t in parsed.get("topic_tags", "").split(",") if t.strip()
    ]
    subjects = [s.strip() for s in parsed.get("subjects", "").split(",") if s.strip()]
    otr_tag = config.get("on_the_record", {}).get("tag", "On The Record")
    tags = normalize_tags(
        [otr_tag] + parsed["tags"],
        regions=region_tags,
        topic_tags=topic_tag_list,
        max_tags=8,
    )
    waqya_read = parsed.get("waqya_read", "")
    from yoast_seo import build_meta_description, build_seo_title

    focus = parsed.get("focus_keyword") or pre_focus
    seo_title = parsed.get("seo_title") or build_seo_title(focus, headline)
    meta_desc = build_meta_description(focus, meta_desc, headline)

    return Article(
        headline=headline,
        body=body,
        meta_description=meta_desc,
        focus_keyword=focus,
        seo_title=seo_title,
        tags=tags,
        excerpt=excerpt,
        category=primary["primary_key"],
        source_title=story["title"],
        source_url=story["url"],
        source_name=story["source"],
        image_query=image_query,
        waqya_read=waqya_read,
        source_story=story,
        iptc_topic=primary["primary_key"],
        iptc_code=parsed.get("iptc_code") or primary["iptc_code"],
        iptc_label=primary["label"],
        wp_category=primary["wp_category"],
        subjects=subjects,
        regions=region_tags,
        headline_ar=parsed.get("headline_ar", ""),
        headline_ur=parsed.get("headline_ur", ""),
        article_format="on_the_record",
        interview_tone=tone,
        llm_body_provider=body_provider,
        llm_headline_provider=headline_provider,
        llm_body_model=body_model,
        llm_headline_model=headline_model,
    )


def _parse_headline_response(raw: str) -> dict:
    fields = {
        "headline": "",
        "meta": "",
        "tags": [],
        "excerpt": "",
        "image_query": "",
        "image_entity": "",
        "primary": "",
        "iptc_topic": "",
        "iptc_code": "",
        "category": "",
        "subjects": "",
        "regions": "",
        "region_tags": "",
        "topic_tags": "",
        "waqya_read": "",
        "focus_keyword": "",
        "seo_title": "",
        "headline_ar": "",
        "headline_ur": "",
    }
    key_map = {
        "HEADLINE": "headline",
        "HEADLINE_AR": "headline_ar",
        "HEADLINE_UR": "headline_ur",
        "META": "meta",
        "TAGS": "tags",
        "EXCERPT": "excerpt",
        "IMAGE_QUERY": "image_query",
        "IMAGE_ENTITY": "image_entity",
        "PRIMARY": "primary",
        "IPTC_TOPIC": "iptc_topic",
        "IPTC_CODE": "iptc_code",
        "CATEGORY": "category",
        "SUBJECTS": "subjects",
        "REGIONS": "regions",
        "REGION_TAGS": "region_tags",
        "TOPIC_TAGS": "topic_tags",
        "WAQYA_READ": "waqya_read",
        "FOCUS_KEYWORD": "focus_keyword",
        "SEO_TITLE": "seo_title",
    }

    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        for prefix, key in key_map.items():
            if line.upper().startswith(f"{prefix}:"):
                val = line.split(":", 1)[1].strip()
                if key == "tags":
                    fields["tags"] = [t.strip() for t in val.split(",") if t.strip()]
                else:
                    fields[key] = val
                break

    if not fields["primary"]:
        fields["primary"] = fields.get("iptc_topic") or fields.get("category", "")
    if not fields["region_tags"] and fields["regions"]:
        fields["region_tags"] = fields["regions"]
    return fields


def attach_images(articles: list[Article], config: dict | None = None) -> None:
    """Fetch hero + inline images; one shared dedup pool per pipeline run."""
    from image_dedup import prepare_pipeline_image_pool
    from image_fetcher import fetch_article_images

    if config is None:
        config = _load_config()

    batch_ctx = prepare_pipeline_image_pool(config)
    for article in articles:
        article.images = fetch_article_images(
            headline=article.headline,
            image_query=article.image_query,
            image_entity=article.image_entity,
            source_url=article.source_url,
            tags=article.tags,
            desk=article.category or article.wp_category or "",
            batch_ctx=batch_ctx,
        )


def generate_batch(stories: list[dict]) -> list[Article]:
    """Generate articles for a batch of stories."""
    config = _load_config()
    if not ensure_providers(config):
        from notifier import notify_error

        notify_error(
            "No LLM API keys configured. Set GEMINI_API_KEY and/or GROQ_API_KEY "
            "in GitHub Secrets (or .env locally)."
        )
        return []

    delay = config.get("pipeline", {}).get("delay_between_articles_seconds", 25)

    articles: list[Article] = []
    failures: list[str] = []
    for i, story in enumerate(stories):
        if i > 0 and delay:
            log.info("Waiting %ds before next article (rate limit)", delay)
            time.sleep(delay)
        log.info("Generating article for: %s", story["title"])
        try:
            article = generate_article(story, config)
        except (LLMError, LLMAuthError) as exc:
            msg = f"{story['title'][:80]}: {exc}"
            log.warning("Skipping story after LLM failure: %s", msg)
            failures.append(msg)
            continue
        if article:
            articles.append(article)
            log.info("  → %s", article.headline)
        else:
            log.warning("  → FAILED, skipping")

    if failures:
        from notifier import notify_error

        notify_error(
            "LLM skipped "
            f"{len(failures)} stor{'y' if len(failures) == 1 else 'ies'} "
            f"(continued with {len(articles)} generated):\n"
            + "\n".join(failures[:3])
        )

    if articles and config.get("images", {}).get("enabled", True):
        log.info("Fetching featured images for %d articles", len(articles))
        attach_images(articles, config)

    log.info("Generated %d / %d articles", len(articles), len(stories))
    return articles


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    from dotenv import load_dotenv
    load_dotenv(os.path.join(os.path.dirname(__file__), "..", ".env"))

    sample = {
        "title": "Global chip shortage eases as new fabs come online",
        "source": "Reuters",
        "summary": "The global semiconductor shortage that has plagued industries for three years is finally showing signs of easing as major chip manufacturers bring new fabrication plants online.",
        "url": "https://reuters.com/example",
        "category": "tech",
        "published": "2026-05-14",
    }
    articles = generate_batch([sample])
    if articles:
        a = articles[0]
        print(f"\n{'='*60}")
        print(f"HEADLINE: {a.headline}")
        print(f"META: {a.meta_description}")
        print(f"TAGS: {', '.join(a.tags)}")
        print(f"{'='*60}")
        print(a.body)

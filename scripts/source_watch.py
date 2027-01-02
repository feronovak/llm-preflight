"""Nightly source watch: compare public upstream sources with the bundle.

Reads the bundled pricing and retirement data, fetches the official model list
page of Anthropic, OpenAI, Gemini, xAI, Mistral, DeepSeek, Qwen, Moonshot, Z.ai,
MiniMax and Cohere, the public OpenRouter model list and every official page the
bundle cites (plus the deprecation or lifecycle page of each provider that
publishes one), and reports what changed: a new model, a new OpenRouter author
the watch does not cover (`new-provider`), a price signal, a changed page, a page
that could not be read. It never edits bundled data; OpenRouter is a signal, the
official page is the source. State is one snapshot file: `--previous` in, `--write` out.
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import os
import re
import sys
import urllib.request
from collections import Counter
from collections.abc import Callable
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from llm_preflight import clock
from llm_preflight.catalog import normalized_model_id
from llm_preflight.model_data import (
    BUNDLED_BEHAVIOURS,
    BUNDLED_CALL_RULES,
    BUNDLED_MODEL_FAMILIES,
)
from llm_preflight.pricing import (
    PUBLIC_PRICING,
    PUBLIC_PRICING_SOURCES,
    apply_public_pricing,
)
from llm_preflight.retirements import (
    ANTHROPIC_DEPRECATIONS_URL,
    FOUNDRY_RETIREMENTS_URL,
    GEMINI_DEPRECATIONS_URL,
    OPENAI_DEPRECATIONS_URL,
    PUBLIC_RETIREMENTS,
)

OPENROUTER_URL = "https://openrouter.ai/api/v1/models"
DEPRECATION_URLS = {
    "ANTHROPIC_DEPRECATIONS_URL": ANTHROPIC_DEPRECATIONS_URL,
    "OPENAI_DEPRECATIONS_URL": OPENAI_DEPRECATIONS_URL,
    "GEMINI_DEPRECATIONS_URL": GEMINI_DEPRECATIONS_URL,
    "FOUNDRY_RETIREMENTS_URL": FOUNDRY_RETIREMENTS_URL,
    "MISTRAL_LIFECYCLE_URL": "https://docs.mistral.ai/inference/model-lifecycle",
    "XAI_RELEASE_NOTES_URL": "https://docs.x.ai/developers/release-notes",
    "DEEPSEEK_UPDATES_URL": "https://api-docs.deepseek.com/updates",
    "QWEN_DEPRECATIONS_URL": "https://www.alibabacloud.com/help/en/model-studio/model-depreciation",
    "MOONSHOT_MODELS_URL": "https://platform.kimi.ai/docs/models",  # lists #deprecated-models
    "MINIMAX_RELEASE_NOTES_URL": "https://platform.minimax.io/docs/release-notes/models",
    "COHERE_DEPRECATIONS_URL": "https://docs.cohere.com/docs/deprecations",
    "BEDROCK_LIFECYCLE_URL": "https://docs.aws.amazon.com/bedrock/latest/userguide/model-lifecycle.html",
}
# Z.ai (checked 2026-12-02): no deprecation or lifecycle page; docs.z.ai
# release notes name no retirement. Its sunsets reach the watch through the model
# page and OpenRouter only. Look again when it publishes one.
# Official model list page per provider, read without a key. A page that lists
# no ID of the provider's family has been reshaped or blocked.
MODEL_PAGES = {
    "anthropic": "https://platform.claude.com/docs/en/about-claude/models/overview",
    "openai": "https://developers.openai.com/api/docs/models",
    "gemini": "https://aistudio.google.com/docs/models",
    "xai": "https://docs.x.ai/developers/models",
    "mistral": "https://docs.mistral.ai/models",
    "deepseek": "https://api-docs.deepseek.com/quick_start/pricing",
    "qwen": "https://www.alibabacloud.com/help/en/model-studio/models",
    "moonshot": "https://platform.kimi.ai/docs/models",
    "zai": "https://docs.z.ai/guides/overview/overview",
    "minimax": "https://platform.minimax.io/docs/guides/models-intro",
    "cohere": "https://docs.cohere.com/docs/models",
}
MODEL_ID_PREFIXES = {
    provider: family["page_ids"]
    for provider, family in BUNDLED_MODEL_FAMILIES.items()
    if "page_ids" in family
}
# Where a provider's page puts an ID besides a cell, bold text or `/models/` link.
MODEL_ID_ANCHORS = {"zai": r"/v?llm/"}
# Pages whose model IDs are the text of links to API guides: those links are kept.
MODEL_ID_IN_LINKS = frozenset({"qwen", "minimax"})
OPENROUTER_SOURCE = "openrouter"
SNAPSHOT_VERSION = 1
TIMEOUT_SECONDS = 20
MAX_BYTES = 5_000_000
MIN_TEXT_CHARS = 200
BOT_WALL_MAX_CHARS = 3000
EXCERPT_LINES = 20
EXCERPT_CHARS = 200
COLLAPSE_RATIO = 5
# OpenRouter author prefix per bundle provider (catalog.py knows xai and gemini).
OPENROUTER_AUTHORS = {
    "xai": "x-ai",
    "gemini": "google",
    "moonshot": "moonshotai",
    "mistral": "mistralai",
    "zai": "z-ai",
}
# Authors that are not labs: OpenRouter's own routers.
OPENROUTER_ROUTER_AUTHORS = frozenset({"openrouter"})
# Price signals reviewed against the official page and closed as no change:
# (provider, model) -> (bundled in/out, OpenRouter in/out, checked date). Only an
# exact match on both pairs is listed as acknowledged; any price move fires again.
ACKNOWLEDGED_PRICE_SIGNALS: dict[
    tuple[str, str], tuple[tuple[float, float], tuple[float, float], str]
] = {
    ("zai", "glm-5.3-flash"): ((0.15, 0.5), (0.0399, 0.0784), "2026-11-21"),
}
BOT_WALL_MARKERS = (
    "just a moment",
    "enable javascript",
    "verify you are human",
    "captcha",
    "access denied",
    "attention required",
)
_BLOCK_TAGS = {
    "p", "div", "br", "li", "ul", "ol", "tr", "table", "section", "article",
    "h1", "h2", "h3", "h4", "h5", "h6", "pre", "header", "footer", "main",
}  # fmt: skip
_SKIPPED_TAGS = {"script", "style", "noscript", "template", "svg"}
GEMINI_DOCS_PREFIX = "https://aistudio.google.com/docs/"
_CHROME_TAGS = {"nav", "footer"}
_DATED_SUFFIX = re.compile(r"-\d{8}$")
_DASHED_DATE_SUFFIX = re.compile(r"-\d{4}-\d{2}-\d{2}$")
# A link whose target is not a model page; its text is a guide or API name.
_OTHER_LINK = re.compile(
    r"""<a\s[^>]*href=["'](?![^"']*/models/)[^"']*["'][^>]*>.*?</a>""",
    re.DOTALL | re.IGNORECASE,
)
# Text that reads as one model name: words, digits, dots and dashes only.
_MODEL_TEXT = re.compile(r"[\w.\u2013\u2014-]+")
_ASSET = re.compile(r"\.(?:png|webp|jpe?g|svg|gif)$")
# A changed page line is a finding only when it names a cited model or carries
# one of these signals; any other change is reported as ignored.
PRICE_SIGNAL = re.compile(
    r"[$€£¥]\s?\d|\b(?:usd|eur|gbp)\b|\d\s?%|\d+\.\d{2,}"
    r"|\bper\s+(?:million|thousand|1m|1k|token)|/\s?[mk]tok",
    re.IGNORECASE,
)
# A price per second, image, video or generation. No bundled row is billed that
# way (rows are per token), so it is no price signal by itself. "token" or "text"
# later in the same price phrase makes it a token price, such as "$8 / image input
# tokens"; the phrase ends at punctuation, "|" or the next price, and a comma list
# runs on to "tokens". A bracket holding only a token count, as in "per image
# (1290 tokens)", is the size of one image and is removed with the price; what
# follows it is still checked. 1000 is left out, it reads as a rate.
MEDIA_PRICE = re.compile(
    r"[$€£¥]\s?\d+(?:\.\d+)?\s*(?:/|\bper\s)\s*(?:\d+\s*)?(?:generated\s+)?"
    r"(?:s|sec|seconds?|images?|videos?|generations?|times)\b"
    r"(?:\s*\((?!1,?000\b)(?:[1-9],?\d{3}|[1-9]\d{2})\s+tokens\))?"
    r"(?!(?:[^$€£¥,;.|]|\.(?!\s))*?\b(?:tokens?|text)\b)"
    r"(?!(?:[^$€£¥;.|]|\.(?!\s))*?\btokens?\b)",
    re.IGNORECASE,
)
_NUMBER = re.compile(r"\d+(?:\.\d+)?")
_MONTHS = "jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec"
DATE_SIGNAL = re.compile(
    rf"\b\d{{4}}-\d{{2}}-\d{{2}}\b|\b(?:{_MONTHS})[a-z]*\.?\s+\d|\b\d{{1,2}}\s+(?:{_MONTHS})"
    r"|\b(?:19|20)\d{2}\b|\bq[1-4]\b",
    re.IGNORECASE,
)
RETIREMENT_SIGNAL = re.compile(
    r"\b(?:deprecat\w*|retir\w*|sunset\w*|shut\s?down|end[- ]of[- ]life|eol"
    r"|discontinu\w*|decommission\w*|legacy|no longer (?:available|supported))",
    re.IGNORECASE,
)


class FetchError(Exception):
    """A source could not be read; the message is safe to report."""


class HTTPSOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follow a redirect only when its target is https, on every hop."""

    # The signature is urllib's, which calls this override positionally.
    def redirect_request(  # type: ignore[no-untyped-def]  # noqa: PLR0913, PLR0917
        self, req, fp, code, msg, headers, newurl
    ):
        if not newurl.startswith("https://"):
            raise FetchError("not an https URL")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch(url: str) -> bytes:
    """GET a public URL with a size cap; raise FetchError with a short reason."""
    if not url.startswith("https://"):
        raise FetchError("not an https URL")
    request = urllib.request.Request(
        url, headers={"User-Agent": "llm-preflight-source-watch"}
    )
    urllib.request.install_opener(urllib.request.build_opener(HTTPSOnlyRedirectHandler))
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:  # nosec B310
            body = response.read(MAX_BYTES + 1)
    except FetchError:
        raise
    except Exception as error:
        status = getattr(error, "code", None)
        raise FetchError(
            f"HTTP {status}" if status else type(error).__name__
        ) from error
    if len(body) > MAX_BYTES:
        raise FetchError("response too large")
    return body


class _TextExtractor(HTMLParser):
    """Page text; with `container` set, only that landmark's content.

    Inside the container `nav` and `footer` subtrees are dropped, and so is a
    table row for which `is_sibling(first text)` is true.
    """

    def __init__(
        self,
        container: str | None = None,
        is_sibling: Callable[[str], bool] | None = None,
    ) -> None:
        super().__init__()
        self.parts: list[str] = []
        self._container = container
        self._is_sibling = is_sibling
        self._skip = 0
        self._inside = 0 if container else 1
        self._chrome = 0
        self._row_open = False
        self._row_dropped = False
        self.tags: set[str] = set()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _SKIPPED_TAGS:
            self._skip += 1
            return
        if not self._skip:
            self.tags.add(tag)
        if tag == self._container:
            self._inside += 1
        elif tag in _CHROME_TAGS and self._container and self._inside:
            self._chrome += 1
        elif tag == "tr" and self._is_sibling:
            self._row_open, self._row_dropped = True, False
        if tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIPPED_TAGS:
            self._skip = max(0, self._skip - 1)
            return
        if tag == self._container:
            self._inside = max(0, self._inside - 1)
            if not self._inside:
                self._chrome = 0
                self._row_open = self._row_dropped = False
        elif tag in _CHROME_TAGS:
            self._chrome = max(0, self._chrome - 1)
        elif tag in ("tr", "table"):
            self._row_open = self._row_dropped = False
        if tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._row_open and not self._skip and data.strip():
            self._row_open = False
            assert self._is_sibling is not None
            self._row_dropped = self._is_sibling(data)
        if not (self._skip or self._chrome or self._row_dropped) and self._inside:
            self.parts.append(data)


def _lines(html: str, extractor: _TextExtractor) -> list[str]:
    try:
        extractor.feed(html)
        extractor.close()
    except (AssertionError, ValueError) as error:  # older html.parser versions
        raise FetchError("unparseable HTML") from error
    lines = (" ".join(line.split()) for line in "".join(extractor.parts).splitlines())
    return [line for line in lines if line]


def normalise_html(html: str) -> list[str]:
    """Reduce a page to its non-empty, whitespace-collapsed text lines."""
    return _lines(html, _TextExtractor())


def _container_lines(html: str, rows: list[str]) -> list[str]:
    """Scoped lines of `article`, else `main`, else the whole page.

    Landmarks are read from parsed tags, so one inside a script or a comment
    does not count. An `article` inside `main` that holds only part of it (a
    promo beside the price table) loses to `main`; an `article` beside `main`
    is read together with it.
    """
    probe = _TextExtractor()
    _lines(html, probe)
    is_sibling = _sibling_matcher(rows)
    found = [t for t in ("article", "main") if t in probe.tags]
    scoped = {t: _lines(html, _TextExtractor(t, is_sibling)) for t in found}
    if "article" in scoped and "main" in scoped:
        article, main = scoped["article"], scoped["main"]
        if set(article) <= set(main):
            return main
        if set(main) <= set(article):
            return article
        return main + [line for line in article if line not in set(main)]
    return scoped[found[0]] if found else _lines(html, _TextExtractor(None, is_sibling))


def _sibling_matcher(rows: list[str]) -> Callable[[str], bool] | None:
    """Match other models' table rows, only when `rows` cite one model."""
    models = {_sibling_id(m) for m in map(_row_model, rows)}
    if len(models) != 1 or "" in models:
        return None
    cited = models.pop()
    prefix = cited.split("-")[0] + "-"
    cited_words = set(cited.split("-"))

    def is_sibling(text: str) -> bool:
        slug = _sibling_id(text)
        return (
            _MODEL_TEXT.fullmatch(slug) is not None
            and slug.startswith(prefix)
            and any(c.isdigit() for c in slug)
            and set(slug.split("-")) != cited_words
            and not slug.startswith(cited + "-")
        )

    return is_sibling


def _row_model(row: str) -> str:
    """The model ID a `pricing`/`retirement` row cites, or "" for a constant."""
    return row.split("/", 1)[1] if "/" in row else ""


def scoped_lines(html: str, rows: list[str]) -> list[str]:
    """Text lines of the content that cites the bundle, without page chrome.

    Anything that cannot be classified stays in, so a miss is noise, not silence.
    """
    return _container_lines(html, rows)


def unreadable_reason(
    full: list[str], scoped: list[str], before: dict[str, Any] | None = None
) -> str | None:
    """Why a page is clearly not the content, or None.

    A page that shrank to a fifth of its previous line count is a JS shell or
    a stripped page, not an edit. Compare like with like: scoped lines against
    a scoped entry, the whole page against an older whole-page entry. The bot
    wall check reads the whole page, since scoped content is often short.
    """
    full_text = "\n".join(full)
    if len(full_text) < MIN_TEXT_CHARS or len("\n".join(scoped)) < MIN_TEXT_CHARS:
        return "near-empty text"
    if before:
        current = scoped if before.get("scoped") else full
        if len(current) * COLLAPSE_RATIO < len(before["lines"]):
            return "content collapsed against previous snapshot"
    if len(full_text) < BOT_WALL_MAX_CHARS and any(
        m in full_text.casefold() for m in BOT_WALL_MARKERS
    ):
        return "bot wall"
    return None


def watched_url(url: str) -> str:
    """The URL the watch reads: Google's client-rendered docs serve text as `.md`."""
    if url.startswith(GEMINI_DOCS_PREFIX) and not url.endswith(".md"):
        return url + ".md"
    return url


def normalise_markdown(text: str) -> list[str]:
    """Whitespace-collapsed non-empty lines of a markdown page; never parsed as HTML."""
    if text.lstrip().lower().startswith(("<!doctype", "<html")):
        raise FetchError("not markdown")
    lines = (" ".join(line.split()) for line in text.splitlines())
    return [line for line in lines if line]


def page_lines(url: str, body: str, rows: list[str]) -> tuple[list[str], list[str]]:
    """The whole-page lines and the scoped lines; markdown is both, unparsed."""
    if url.startswith(GEMINI_DOCS_PREFIX) and url.endswith(".md"):
        lines = normalise_markdown(body)
        return lines, lines
    return normalise_html(body), scoped_lines(body, rows)


def text_hash(lines: list[str]) -> str:
    return hashlib.sha256("\n".join(lines).encode()).hexdigest()[:16]


def cited_urls() -> dict[str, list[str]]:
    """Every official URL the bundle cites, with the rows that cite it."""
    cites: dict[str, list[str]] = {}
    for (provider, model), url in PUBLIC_PRICING_SOURCES.items():
        cites.setdefault(watched_url(url), []).append(f"pricing {provider}/{model}")
    for (provider, model), row in PUBLIC_RETIREMENTS.items():
        cites.setdefault(watched_url(row["source_url"]), []).append(
            f"retirement {provider}/{model}"
        )
    for (provider, model), row in BUNDLED_BEHAVIOURS.items():
        for url in {
            entry["source_url"] for key, entry in row.items() if key != "as_of"
        }:
            cites.setdefault(watched_url(url.partition("#")[0]), []).append(
                f"behaviour {provider}/{model}"
            )
    for key, rule in BUNDLED_CALL_RULES.items():
        if wording := rule.get("turned_on"):
            url = watched_url(wording["source_url"].partition("#")[0])
            cites.setdefault(url, []).append(f"call rule {'.'.join(key)}")
    for name, url in DEPRECATION_URLS.items():
        cites.setdefault(watched_url(url), []).append(f"retirements constant {name}")
    return {url: sorted(rows) for url, rows in sorted(cites.items())}


def _comparable_id(model_id: str) -> str:
    return normalized_model_id(_DATED_SUFFIX.sub("", model_id))


def _sibling_id(text: str) -> str:
    """Comparable ID of a row's first cell; a `-YYYY-MM-DD` snapshot suffix is dropped."""
    return _comparable_id(
        _DASHED_DATE_SUFFIX.sub("", "-".join(text.casefold().split()))
    )


def model_ids(provider: str, body: str) -> set[str]:
    """Model IDs a provider's page names: a table cell, bold code, a model link
    slug or a JSON `name`. Prose, aliases and asset file names are not read."""
    prefix = MODEL_ID_PREFIXES[provider]
    anchors = "|".join(("", *filter(None, [MODEL_ID_ANCHORS.get(provider)])))
    pattern = (
        rf"""(?:>|\*\*|/models/|"name":"{anchors})\s*"""
        rf"""({prefix}[A-Za-z0-9.-]*?)\s*(?=[<*"?#)])"""
    )
    if provider not in MODEL_ID_IN_LINKS:
        body = _OTHER_LINK.sub("", body)
    return {i for i in re.findall(pattern, body) if not _ASSET.search(i)}


def official_findings(
    read: Any,
) -> tuple[list[dict[str, Any]], dict[str, set[str]]]:
    """`new-model` findings from each official page, and the IDs each one lists."""
    findings: list[dict[str, Any]] = []
    listed: dict[str, set[str]] = {}
    for provider, page in MODEL_PAGES.items():
        url = watched_url(page)
        try:
            ids = model_ids(provider, read(url).decode("utf-8", errors="replace"))
            if not ids:
                raise FetchError("no model IDs listed")
        except FetchError as error:
            findings.append(
                {"key": f"fetch-failed:{url}", "type": "fetch-failed", "url": url, "reason": str(error)}
            )  # fmt: skip
            continue
        listed[provider] = {_comparable_id(i) for i in ids}
        known = {_comparable_id(m) for (p, m) in PUBLIC_PRICING if p == provider}
        findings += [
            {"key": f"new-model:{provider}:{i}", "type": "new-model", "provider": provider,
             "model": i, "source": url}
            for i in sorted(ids) if _comparable_id(i) not in known
        ]  # fmt: skip
    return findings, listed


def _per_million(value: Any) -> float | None:
    try:
        price = float(value) * 1_000_000
    except (TypeError, ValueError):
        return None
    return round(price, 6) if price >= 0 else None


def _is_readable_item(item: Any) -> bool:
    """True when an item has an `id` and a parseable prompt price."""
    if not isinstance(item, dict) or not isinstance(item.get("id"), str):
        return False
    pricing = item.get("pricing")
    return isinstance(pricing, dict) and _per_million(pricing.get("prompt")) is not None


def _has_modalities(item: Any) -> bool:
    """True when an item declares `architecture.output_modalities` as a list."""
    architecture = item.get("architecture") if isinstance(item, dict) else None
    return isinstance(architecture, dict) and isinstance(
        architecture.get("output_modalities"), list
    )


def _is_text_model(item: dict[str, Any]) -> bool:
    """True when OpenRouter declares text among the model's outputs."""
    architecture = item.get("architecture")
    outputs = (
        architecture.get("output_modalities")
        if isinstance(architecture, dict)
        else None
    )
    return isinstance(outputs, list) and "text" in outputs


def _new_provider_findings(items: list[Any], covered: set[str]) -> list[dict[str, Any]]:
    """One `new-provider` finding per OpenRouter author the watch does not cover,
    with the author's text models. The author is a signal; the official pages of
    the provider are the source of any row."""
    models: dict[str, list[str]] = {}
    for item in items:
        model_id = item.get("id") if isinstance(item, dict) else None
        if not isinstance(model_id, str) or "/" not in model_id or ":" in model_id:
            continue
        author, name = model_id.split("/", 1)
        if author in covered or author in OPENROUTER_ROUTER_AUTHORS or not name:
            continue
        if author.startswith("~"):  # an alias of a vendor's model, not a lab
            continue
        if _is_text_model(item):
            models.setdefault(author, []).append(name)
    return [
        {"key": f"new-provider:{author}", "type": "new-provider", "author": author,
         "models": sorted(set(names)), "source": OPENROUTER_SOURCE}
        for author, names in sorted(models.items())
    ]  # fmt: skip


def openrouter_findings(
    payload: Any,
    listed: dict[str, set[str]] | None = None,
    acknowledged: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """`new-model` and `price-signal` findings for covered providers, and a
    `new-provider` finding for each other OpenRouter author with a text model.

    A model an official page lists is that page's finding, not this one's. A new
    model of a provider whose official page was read is marked `openrouter_only`.
    """
    items = payload.get("data") if isinstance(payload, dict) else None
    if (
        not isinstance(items, list)
        or not any(_is_readable_item(i) for i in items)
        or not any(_has_modalities(i) for i in items)
    ):
        raise FetchError("unexpected JSON shape")
    bundled = {(p, _comparable_id(m)): m for p, m in PUBLIC_PRICING}
    today = clock.today_utc()
    providers = {p for p, _ in PUBLIC_PRICING} | set(MODEL_PAGES)
    authors = {OPENROUTER_AUTHORS.get(p, p): p for p in providers}
    findings = _new_provider_findings(items, set(authors))
    for item in items:
        model_id = item.get("id") if isinstance(item, dict) else None
        if not isinstance(model_id, str) or "/" not in model_id or ":" in model_id:
            continue
        author, name = model_id.split("/", 1)
        provider = authors.get(author)
        if provider is None:
            continue
        model = bundled.get((provider, _comparable_id(name)))
        if model is None:
            if _comparable_id(name) in (listed or {}).get(provider, ()):
                continue
            findings.append(
                {"key": f"new-model:{provider}:{name}", "type": "new-model",
                 "provider": provider, "model": name, "openrouter_id": model_id,
                 "source": OPENROUTER_SOURCE, "openrouter_only": provider in (listed or {})}
            )  # fmt: skip
            continue
        in_force = apply_public_pricing({"provider": provider, "model": model}, today)
        bundled_in, bundled_out = (
            in_force.get("input_cost_per_million"),
            in_force.get("output_cost_per_million"),
        )
        pricing = item.get("pricing") if isinstance(item.get("pricing"), dict) else {}
        seen_in, seen_out = (
            _per_million(pricing.get("prompt")),
            _per_million(pricing.get("completion")),
        )
        if seen_in is None or seen_out is None:
            continue
        if (seen_in, seen_out) != (bundled_in, bundled_out):
            signal = {
                "key": f"price-signal:{provider}:{model}", "type": "price-signal",
                "provider": provider, "model": model,
                "bundled_per_million": {"input": bundled_in, "output": bundled_out},
                "openrouter_per_million": {"input": seen_in, "output": seen_out},
            }  # fmt: skip
            known = ACKNOWLEDGED_PRICE_SIGNALS.get((provider, model))
            if known and known[:2] == ((bundled_in, bundled_out), (seen_in, seen_out)):
                if acknowledged is not None:
                    acknowledged.append({**signal, "checked": known[2]})
            else:
                findings.append(signal)
    return findings


def _excerpt(lines: list[str]) -> list[str]:
    return [line[:EXCERPT_CHARS] for line in lines][:EXCERPT_LINES]


def _changed_lines(old: list[str], new: list[str]) -> list[str]:
    body = list(difflib.unified_diff(old, new, lineterm="", n=0))[2:]
    return [f"{line[0]} {line[1:]}" for line in body if line[0] in "+-"]


def changed_excerpt(old: list[str], new: list[str]) -> list[str]:
    """Bounded `-`/`+` lines between two page versions."""
    return _excerpt(_changed_lines(old, new))


def _names_cited_model(text: str, rows: list[str]) -> bool:
    slug = normalized_model_id("-".join(text.casefold().split()))
    cited = {_comparable_id(_row_model(row)) for row in rows} - {""}
    return any(model in slug for model in cited)


def _number_edit(changed: list[str]) -> bool:
    """True when a removed and an added line differ only in their numbers, such
    as a bare `0.3` -> `0.5` price cell under a header that names the unit."""
    old, new = ([line[2:] for line in changed if line[0] == c] for c in "-+")
    shapes = {_NUMBER.sub("#", line) for line in old}
    return any(
        _NUMBER.sub("#", line) in shapes and line not in old
        for line in new
        if _NUMBER.search(line)
    )


def is_relevant_change(changed: list[str], rows: list[str]) -> bool:
    """True when a changed line names a cited model or has a text price, date
    or retirement word, or a number was edited in place. Anything else (layout,
    promo, navigation, image or video prices) is not data."""
    if any(_names_cited_model(line[2:], rows) for line in changed):
        return True
    text = [MEDIA_PRICE.sub("", line) for line in changed]
    return _number_edit(text) or any(
        s.search(line)
        for line in text
        for s in (PRICE_SIGNAL, DATE_SIGNAL, RETIREMENT_SIGNAL)
    )


def _legacy_changes(before: list[str], scoped: list[str], full: list[str]) -> list[str]:
    """Changes of scoped content against an old whole-page entry, once.

    Sets, not a sequence diff: lines like `Pricing` occur in both chrome and
    content. A line removed outside the first and last scoped anchor is missed.
    Only a line that occurs once in `before` anchors, so a repeated line cannot
    pull a removed chrome block into the span.
    """
    outside = set(Counter(full) - Counter(scoped))
    once = {line for line, count in Counter(before).items() if count == 1}
    anchors = (set(scoped) - outside) & once
    seen = set(before)
    added = [line for line in scoped if line not in seen]
    spots = [i for i, line in enumerate(before) if line in anchors]
    present = set(full)
    removed = (
        [line for line in before[spots[0] : spots[-1] + 1] if line not in present]
        if spots
        else []
    )
    return [f"- {line}" for line in removed] + [f"+ {line}" for line in added]


def watch_pages(
    previous: dict[str, Any] | None,
    read: Any = fetch,
    ignored: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Fetch every cited page; return findings and the next `pages` snapshot.

    A change with no cited model, text price, date or retirement word is no finding;
    it is appended to `ignored`, and the snapshot still records the new page.
    """
    old_pages = (previous or {}).get("pages", {})
    pages: dict[str, Any] = {}
    findings = []
    for url, rows in cited_urls().items():
        try:
            full, lines = page_lines(
                url, read(url).decode("utf-8", errors="replace"), rows
            )
            reason = unreadable_reason(full, lines, old_pages.get(url))
            if reason:
                raise FetchError(reason)
        except FetchError as error:
            findings.append(
                {"key": f"fetch-failed:{url}", "type": "fetch-failed", "url": url, "reason": str(error)}
            )  # fmt: skip
            if url in old_pages:
                pages[url] = old_pages[url]
            continue
        digest = text_hash(lines)
        pages[url] = {"hash": digest, "lines": lines, "scoped": True}
        before = old_pages.get(url)
        if previous is None or not before:
            continue
        if before.get("scoped"):
            changed = (
                _changed_lines(before["lines"], lines)
                if before["hash"] != digest
                else []
            )
        else:
            changed = _legacy_changes(before["lines"], lines, full)
        if changed and not is_relevant_change(changed, rows):
            if ignored is not None:
                ignored.append(
                    {"url": url, "changed_lines": _excerpt(changed), "cited_by": rows}
                )
        elif changed:
            changed = _excerpt(changed)
            findings.append(
                {"key": f"page-changed:{url}:{digest}", "type": "page-changed", "url": url,
                 "changed_lines": changed, "cited_by": rows}
            )  # fmt: skip
    return findings, pages


def run(
    previous: dict[str, Any] | None,
    read: Any = fetch,
    ignored: list[dict[str, Any]] | None = None,
    acknowledged: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """All findings plus the snapshot to write."""
    findings, listed = official_findings(read)
    try:
        findings += openrouter_findings(
            json.loads(read(OPENROUTER_URL)), listed, acknowledged
        )
    except (FetchError, ValueError) as error:
        reason = str(error) if isinstance(error, FetchError) else "invalid JSON"
        findings.append(
            {"key": f"fetch-failed:{OPENROUTER_URL}", "type": "fetch-failed", "url": OPENROUTER_URL, "reason": reason}
        )  # fmt: skip
    page_findings, pages = watch_pages(previous, read, ignored)
    return findings + page_findings, {"version": SNAPSHOT_VERSION, "pages": pages}


def load_snapshot(path: Path) -> dict[str, Any] | None:
    """The previous snapshot, or None when the file does not exist yet."""
    if not path.exists():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    pages = data.get("pages") if isinstance(data, dict) else None
    if (
        not isinstance(data, dict)
        or data.get("version") != SNAPSHOT_VERSION
        or not isinstance(pages, dict)
        or not all(_valid_page(entry) for entry in pages.values())
    ):
        raise ValueError(
            f"{path}: not a version {SNAPSHOT_VERSION} source-watch snapshot"
        )
    return data


def _valid_page(entry: Any) -> bool:
    return (
        isinstance(entry, dict)
        and isinstance(entry.get("hash"), str)
        and isinstance(entry.get("lines"), list)
        and all(isinstance(line, str) for line in entry["lines"])
    )


def write_snapshot(path: Path, snapshot: dict[str, Any]) -> None:
    """Write through a temp file so a killed run never leaves a torn snapshot."""
    temp = path.with_name(path.name + ".tmp")
    try:
        temp.write_text(
            json.dumps(snapshot, indent=1, sort_keys=True), encoding="utf-8"
        )
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


_CONTROL = re.compile("[\x00-\x1f\x7f-\x9f]")


def _escape_controls(text: str) -> str:
    return _CONTROL.sub(lambda match: f"\\x{ord(match.group()):02x}", text)


def render_text(
    findings: list[dict[str, Any]],
    ignored: list[dict[str, Any]] | None = None,
    acknowledged: list[dict[str, Any]] | None = None,
) -> str:
    lines = [
        f"{item['type']}: {item['key']}"
        + (f" (source: {item['source']})" if item.get("source") else "")
        + (" (OpenRouter-only)" if item.get("openrouter_only") else "")
        + (f" models: {', '.join(item['models'])}" if item.get("models") else "")
        for item in findings
    ] or ["source watch: no findings"]
    for item in ignored or []:
        lines.append(
            f"ignored page change (no cited model, text price, date or retirement word): {item['url']}"
        )
        lines += [f"  {line}" for line in item["changed_lines"]]
    for item in acknowledged or []:
        lines.append(
            f"acknowledged price signal: {item['key']} (checked {item['checked']})"
        )
    return "\n".join(_escape_controls(line) for line in lines)


def main(argv: list[str] | None = None, read: Any = fetch) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--previous", type=Path, help="snapshot from the last run")
    parser.add_argument("--write", type=Path, help="write the new snapshot here")
    parser.add_argument("--json", action="store_true", help="print findings as JSON")
    args = parser.parse_args(argv)
    try:
        previous = load_snapshot(args.previous) if args.previous else None
    except (OSError, ValueError) as error:
        print(f"source watch: cannot read previous snapshot: {error}", file=sys.stderr)
        return 2
    ignored: list[dict[str, Any]] = []
    acknowledged: list[dict[str, Any]] = []
    findings, snapshot = run(previous, read, ignored, acknowledged)
    print(
        json.dumps(
            {"findings": findings, "ignored": ignored, "acknowledged": acknowledged},
            indent=2,
        )
        if args.json
        else render_text(findings, ignored, acknowledged)
    )
    if args.write:
        try:
            write_snapshot(args.write, snapshot)
        except OSError as error:
            print(f"source watch: cannot write snapshot: {error}", file=sys.stderr)
            return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())

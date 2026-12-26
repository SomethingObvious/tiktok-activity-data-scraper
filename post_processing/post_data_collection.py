"""Count how often each author, location, label, hashtag and topic shows up in the scrape.

Reads scraper_data/scraper_output/post_data.json and writes one table per field, as
text and as JSON, under scraper_data/post_processing/, where report.py reads them.
It also writes posts.csv, creators.csv, topics_summary.csv, analytics_summary.json,
and optionally an activity.db SQLite database for SQL / pandas / Excel analysis.

Hashtags get a topic and a detail from topics.csv next to this file, so #gymtok and
#workout count toward Fitness, and #goldenretriever toward Dogs and Golden Retriever.
A tag it doesn't know stays its own topic and goes in unlabelled_tags.csv, and a row
in my_topics.csv at the top of the repo teaches it one. With --label, a language model
fills in my_topics.csv for every tag the table doesn't know.

    python post_processing/post_data_collection.py
    python post_processing/post_data_collection.py --input path/to/post_data.json
    python post_processing/post_data_collection.py --label --min-posts 2
    python post_processing/post_data_collection.py --export user_data_tiktok.json --export-only
"""

from __future__ import annotations

import argparse
import contextlib
import csv
import io
import itertools
import json
import math
import os
import re
import sqlite3
import statistics
import sys
import time
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, TypeAlias
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

import httpx
from loguru import logger as log
from tenacity import (
    RetryCallState,
    Retrying,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential_jitter,
)
from tqdm import tqdm

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from post_processing.diversification_map import (  # noqa: E402
    map_diversification_label,
    map_poi_category,
)

DEFAULT_INPUT = Path("scraper_data") / "scraper_output" / "post_data.json"
DEFAULT_OUTPUT_DIR = Path("scraper_data") / "post_processing"
TOPICS_FILE = Path(__file__).with_name("topics.csv")
# Your own labels, read after the shipped table so they win. Same columns.
MY_TOPICS_FILE = Path(__file__).parent.parent / "my_topics.csv"
MY_POST_TOPICS_FILE = Path(__file__).parent.parent / "my_post_topics.json"
FILLER = "FILLER"
# Catches endless spellings of #fyp, #viral, and #trending past the shipped table
# without hitting real words like forum, trendyol, trendyoutfits, or pertedepoids.
FILLER_START = re.compile(
    r"^(fyp|fy\d|foryou|foru(?!m)|viral|xyz|xyb|trend(?!y)|parati|4u|pourtoi|f[uü]rdich|fuerdich|perte$|goviral|blowthisup)"
)
# Long-stem single-sided substring fallback requires at least this length and >=60% coverage.
MIN_PIECE = 7
MIN_SUBSTRING_COVERAGE = 0.60
# Common TikTok compound modifiers used with real topics (#makeuptips, #ramenlover, #studyguide).
COMPOUND_MODIFIERS = frozenset(
    {
        "addict",
        "army",
        "boy",
        "boys",
        "challenge",
        "clip",
        "clips",
        "club",
        "community",
        "content",
        "core",
        "creator",
        "creators",
        "culture",
        "dad",
        "daily",
        "edit",
        "edits",
        "era",
        "fam",
        "family",
        "fan",
        "fans",
        "gang",
        "girl",
        "girls",
        "guide",
        "guides",
        "hack",
        "hacks",
        "haul",
        "hauls",
        "hub",
        "humor",
        "idea",
        "ideas",
        "inspo",
        "jokes",
        "kitten",
        "lifestyle",
        "looks",
        "love",
        "lover",
        "lovers",
        "meme",
        "memes",
        "mom",
        "nation",
        "outfit",
        "outfits",
        "owner",
        "page",
        "post",
        "posts",
        "puppy",
        "recipe",
        "recipes",
        "review",
        "reviews",
        "routine",
        "season",
        "squad",
        "stories",
        "story",
        "style",
        "tip",
        "tips",
        "tok",
        "toks",
        "tutorial",
        "tutorials",
        "vibe",
        "vibes",
        "vid",
        "video",
        "videos",
        "vids",
        "vlog",
        "vlogs",
        "world",
    }
)
# High-collision stems that produce frequent false positives as single-sided substrings.
SUBSTRING_STOPLIST = frozenset(
    {
        "anthro",
        "black",
        "company",
        "eleven",
        "expedition",
        "family",
        "fiction",
        "gemini",
        "gunpla",
        "hunters",
        "notebook",
        "replay",
        "runway",
        "season",
        "shadow",
        "therapy",
        "thingstodo",
        "vision",
    }
)
# Non-plural words whose trailing 's' would otherwise collide with unrelated short tags.
NON_PLURAL_S = frozenset(
    {"atlas", "blows", "compass", "discuss", "glass", "less", "logos", "mars", "odds", "was"}
)
DESC_HASHTAG_RE = re.compile(r"#([^\s#@.,!?;:()\[\]{}\"'/\\]+)")
DESC_MENTION_RE = re.compile(r"(?:^|(?<=[\s(\[{/]))@([A-Za-z0-9._]{2,32})")
URL_RE = re.compile(r"https?://\S+", flags=re.IGNORECASE)
CAPTION_PHRASE_STOPLIST = frozenset(
    {
        "badboy",
        "bestfriend",
        "bestfriends",
        "goodboy",
        "goodgirl",
        "goodmorning",
        "goodnight",
        "lastnight",
        "newyear",
        "nextyear",
        "rightnow",
        "saturdaynight",
        "theboys",
        "thegirls",
        "theoffice",
        "thisweek",
        "thisyear",
    }
)
THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", flags=re.IGNORECASE | re.DOTALL)
UNCLOSED_THINK_RE = re.compile(r"<think>.*\Z", flags=re.IGNORECASE | re.DOTALL)
EXCEL_FORMULA_RE = re.compile(r"^(?:[ \t\r\n]*[=+\-@]|[\t\r\n])")

# --label works with any server that speaks the chat completions API, set through
# LABEL_BASE_URL, LABEL_MODEL and LABEL_API_KEY. The default labels a couple of thousand
# tags for a few cents, and 100 a request keeps the answers short enough that a model
# rarely drops a line.
DEFAULT_LABEL_BASE_URL = "https://api.anthropic.com/v1"
DEFAULT_LABEL_MODEL = "claude-haiku-5-5"
LABEL_BATCH = 100
POST_LABEL_BATCH = 25
MIN_TIKTOK_EPOCH = 1_388_534_400  # 2014-01-01 UTC (before Musical.ly/TikTok existed)
RETRYABLE_LLM_STATUSES = frozenset({408, 409, 429})
LABEL_PROMPT = """You label TikTok hashtags so a report can show what someone watches.

Each input line is `tag<TAB>seen with: other tags on the same videos`. For every line, in the
same order, write `tag<TAB>Topic<TAB>Detail` with the tag copied exactly, and nothing else.

- Topic is one of the topics listed below, copied exactly, or FILLER.
- Use the seen-with tags to tell what a short or unclear tag means. Split run-together words
  and translate tags in other languages.
- FILLER is for tags that could be on any video: fyp and viral in any spelling or language,
  moods and reactions (love, cute, omg), colours, days, years and plain numbers, engagement
  bait (follow, like, share), TikTok features (duet, stitch, capcut), and anything unreadable.
- People and Personal Accounts is for a name or handle you don't recognise. Someone well known
  goes to their field instead, with their name as the Detail.
- Detail is the specific thing the tag names, written like its English Wikipedia article title
  (goldenretriever is Dogs with Golden Retriever). Leave it empty when the tag just names the
  topic, or when you aren't sure.

Topics:
"""

POST_LABEL_PROMPT = """You classify TikTok posts that had no informative hashtags.

Each input line is `post_id<TAB>context`. For every line, in the same order, write
`post_id<TAB>Topic<TAB>Detail` with post_id copied exactly, and nothing else.

- Topic must be one of the topics listed below, copied exactly, or FILLER if unclear.
- Detail is optional (English Wikipedia title style) or empty.

Topics:
"""

CSV_COLUMNS = (
    "id",
    "url",
    "likedAt",
    "createTime",
    "author",
    "verified",
    "followers",
    "desc",
    "hashtags",
    "topics",
    "details",
    "sound",
    "soundAuthor",
    "originalSound",
    "language",
    "duration",
    "plays",
    "likes",
    "comments",
    "shares",
    "saves",
    "reposts",
    "location",
    "labels",
    "isAd",
    "isAigc",
    "isFavorite",
    # Extended columns appended after existing ones for 100% backward compatibility.
    "authorNickname",
    "mentions",
    "suggestedWords",
    "topicsExtended",
    "topicSource",
    "engagementRate",
    "contentAgeDays",
    "mediaType",
    "poiName",
    "poiCity",
    "effects",
    "sources",
    "stickerText",
    "slideCount",
    "poiCategory",
    "anchors",
)

Label = tuple[str, str]
Ask: TypeAlias = Callable[[str, str], str | None]


class _RetryableLLMError(Exception):
    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


def _atomic_write_text(path: Path, text: str, *, encoding: str = "utf-8") -> None:
    """Write text atomically via PID-scoped temp file with Windows lock retries."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with tmp.open("w", encoding=encoding, newline="") as file:
            file.write(text)
            file.flush()
            os.fsync(file.fileno())
        for attempt in range(5):
            try:
                tmp.replace(path)
                return
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.1 * (2**attempt))
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _atomic_write_json(path: Path, obj: Any, *, indent: int = 4) -> None:
    _atomic_write_text(path, json.dumps(obj, ensure_ascii=False, indent=indent), encoding="utf-8")


def _fold_accents(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def _norm_tag(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    # Strip emoji variation selector U+FE0F so ❤ and ❤️ resolve to the same key.
    return unicodedata.normalize("NFKC", raw).replace("\ufe0f", "").strip().lstrip("#").casefold()


def _detect_delimiter(sample: str) -> str:
    first_line = sample.splitlines()[0] if sample else ""
    if "\t" in first_line and "," not in first_line:
        return "\t"
    if ";" in first_line and "," not in first_line:
        return ";"
    return ","


def _as_list(value: Any) -> list[Any] | tuple[Any, ...]:
    """Return value if it is a JSON list/tuple, else empty tuple (never iterates strings/ints)."""
    return value if isinstance(value, (list, tuple)) else ()


def _safe_str(value: Any) -> str | None:
    """Coerce scalar values safely to str; return None for containers or non-finite floats."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return str(value) if math.isfinite(value) else None
    return None


def _safe_bool(value: Any) -> bool | None:
    """Parse boolean or string-boolean fields safely without treating 'false' or '0' as True."""
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if isinstance(value, float) and not math.isfinite(value):
            return None
        return value != 0
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("true", "1", "yes"):
            return True
        if low in ("false", "0", "no", ""):
            return False
    return None


def _activity_timestamp(post: Mapping[str, Any]) -> str | None:
    """Return the primary export activity timestamp across all supported scrape sources."""
    for key in ("likedAt", "favoritedAt", "watchedAt", "sharedAt", "repostedAt"):
        val = _safe_str(post.get(key))
        if val and val.strip():
            return val.strip()
    return None


def _positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError(f"needs to be 1 or more, got {value!r}")
    return number


def load_topics(*paths: Path) -> dict[str, Label]:
    """Read tag,topic,detail tables, with a later file's row winning over an earlier one."""
    table: dict[str, Label] = {}
    for path in paths:
        raw = path.read_bytes()
        if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
            try:
                text = raw.decode("utf-16")
            except UnicodeDecodeError:
                log.warning(f"{path} is not valid UTF-16; skipping")
                continue
        else:
            try:
                text = raw.decode("utf-8-sig")
            except UnicodeDecodeError:
                log.warning(f"{path} is not valid UTF-8; falling back to cp1252 encoding")
                text = raw.decode("cp1252")
        if not text.strip():
            continue
        delimiter = _detect_delimiter(text)
        reader = csv.DictReader(text.splitlines(), delimiter=delimiter)
        fieldnames = {name.strip().lower() for name in (reader.fieldnames or []) if name}
        if not {"tag", "topic"} <= fieldnames:
            log.warning(
                f"{path} is missing required 'tag' and 'topic' columns (found {reader.fieldnames})"
            )
            continue
        for row in reader:
            norm_row = {
                (k.strip().lower() if isinstance(k, str) else ""): (v or "")
                for k, v in row.items()
            }
            tag = _norm_tag(norm_row.get("tag", ""))
            topic = norm_row.get("topic", "").strip()
            if tag and topic:
                detail = "" if topic == FILLER else norm_row.get("detail", "").strip()
                table[tag] = (topic, detail)
    return table


def _affix_candidates(key: str) -> list[str]:
    """Generate safe normalized affix/plural variants of a hashtag key."""
    candidates: list[str] = []

    def add(value: str) -> None:
        if value and value != key and value not in candidates:
            candidates.append(value)

    def strip_tok(word: str) -> str:
        cur = word
        if cur.startswith("tiktok") and len(cur) > 6:
            cur = cur[6:]
        for suffix in ("oftiktok", "tiktok", "tok"):
            if cur.endswith(suffix) and len(cur) > len(suffix) + 2:
                cur = cur[: -len(suffix)]
                break
        return cur

    def depluralize(word: str) -> list[str]:
        forms: list[str] = []
        if word in NON_PLURAL_S or len(word) < 5:
            return forms
        if word.endswith("ies") and len(word) >= 6:
            forms.append(word[:-3] + "y")
        if word.endswith(("ches", "shes", "xes", "zes", "sses")) and len(word) >= 6:
            forms.append(word[:-2])
        if word.endswith("s") and not word.endswith(("ss", "us", "is")):
            forms.append(word[:-1])
        return forms

    tok_stripped = strip_tok(key)
    add(tok_stripped)
    # Strip trailing/leading year affixes (dogs2024, f12025, 2025dogs) when stem is meaningful.
    year_suffix = re.fullmatch(r"([a-z][a-z0-9]{1,})20\d\d", key)
    if year_suffix:
        stem = year_suffix.group(1)
        if len(stem) >= 3 or any(ch.isdigit() for ch in stem):
            add(stem)
            add(strip_tok(stem))
    year_prefix = re.fullmatch(r"20\d\d([a-z][a-z0-9]{2,})", key)
    if year_prefix:
        stem = year_prefix.group(1)
        add(stem)
        add(strip_tok(stem))
    for stem in depluralize(key):
        add(stem)
        add(strip_tok(stem))
    if tok_stripped != key:
        for stem in depluralize(tok_stripped):
            add(stem)
    return candidates


def _compound_match(key: str, topics: Mapping[str, Label]) -> Label | None:
    """Split key = left + right when halves form a real TikTok compound tag."""
    if len(key) < 6:
        return None
    best: tuple[int, int, int, Label] | None = None

    for split in range(3, len(key) - 2):
        left, right = key[:split], key[split:]
        left_lbl = topics.get(left)
        right_lbl = topics.get(right)
        left_is_topic = (
            left_lbl is not None and left_lbl[0] not in (FILLER, "People and Personal Accounts")
        )
        right_is_topic = (
            right_lbl is not None and right_lbl[0] not in (FILLER, "People and Personal Accounts")
        )
        left_mod = left in COMPOUND_MODIFIERS or bool(FILLER_START.fullmatch(left))
        right_mod = right in COMPOUND_MODIFIERS or bool(FILLER_START.fullmatch(right))

        options: list[tuple[int, int, int, Label]] = []
        # Case A: topic + explicit TikTok modifier (#makeuptips, #ramenlover, #fypdogs, #lovedogs).
        if left_is_topic and right_mod and left_lbl is not None and len(left) >= 4:
            options.append((len(left), 1 if left_lbl[1] else 0, 1, left_lbl))
        if right_is_topic and left_mod and right_lbl is not None and len(right) >= 4:
            options.append((len(right), 1 if right_lbl[1] else 0, 0, right_lbl))
        # Case B: two real topics — accept when both halves agree (95% precision) OR when the
        # winning side is a long specific topic (>=10 chars, e.g. dubairealestate).
        if left_is_topic and right_is_topic and left_lbl is not None and right_lbl is not None:
            if left_lbl[0] == right_lbl[0]:
                winner = left_lbl if (left_lbl[1] or not right_lbl[1]) else right_lbl
                options.append((len(key), 1 if winner[1] else 0, 1, winner))
            else:
                if len(left) >= 10:
                    options.append((len(left), 1 if left_lbl[1] else 0, 1, left_lbl))
                if len(right) >= 10:
                    options.append((len(right), 1 if right_lbl[1] else 0, 0, right_lbl))

        for candidate in options:
            if best is None or candidate[:3] > best[:3]:
                best = candidate
    return best[3] if best is not None else None


def label_for(tag: str, topics: Mapping[str, Label]) -> Label | None:
    """The (topic, detail) for a hashtag, FILLER for one that says nothing, or None if unknown."""
    raw = _norm_tag(tag)
    if not raw:
        return None

    key_u = re.sub(r"\W", "", raw)
    key = key_u.replace("_", "")
    ascii_key = _fold_accents(key)

    # 1. Exact normalized matches (raw keeps punctuation/emoji, key_u keeps _, key strips both).
    for candidate in dict.fromkeys((raw, key_u, key, ascii_key)):
        if candidate and candidate in topics:
            topic, detail = topics[candidate]
            return (FILLER, "") if topic == FILLER else (topic, detail)

    if not key:
        return None

    # 2. Safe iterative affix and plural normalization.
    for base in dict.fromkeys((key, ascii_key)):
        for candidate in _affix_candidates(base):
            if candidate in topics:
                topic, detail = topics[candidate]
                return (FILLER, "") if topic == FILLER else (topic, detail)

    # 3. High-precision two-part compound split (keeps #fypdogs -> Dogs, #makeuptips -> Makeup).
    for base in dict.fromkeys((key, ascii_key)):
        compound = _compound_match(base, topics)
        if compound is not None:
            return compound

    # 4. Filler prefixes checked BEFORE single-sided substring fallback (fixes #trending2025).
    if FILLER_START.match(ascii_key):
        return (FILLER, "")

    # 5. Guarded long-stem single-sided fallback (prefix wins ties over suffix).
    best_piece: Label | None = None
    best_rank: tuple[int, int, int] = (-1, -1, -1)
    for base in dict.fromkeys((key, ascii_key)):
        if base in NON_PLURAL_S:
            continue
        min_len = max(MIN_PIECE, int(len(base) * MIN_SUBSTRING_COVERAGE + 0.999))
        for size in range(len(base) - 1, min_len - 1, -1):
            for is_prefix, piece in ((1, base[:size]), (0, base[-size:])):
                if piece in SUBSTRING_STOPLIST or piece.isdigit():
                    continue
                if is_prefix and size == len(base) - 1 and base.endswith("ss"):
                    continue
                lbl = topics.get(piece)
                if not lbl or lbl[0] in (FILLER, "People and Personal Accounts"):
                    continue
                rank = (size, 1 if lbl[1] else 0, is_prefix)
                if rank > best_rank:
                    best_rank = rank
                    best_piece = lbl
            if best_piece is not None and best_rank[0] == size:
                return best_piece

    return best_piece


class TopicMatcher:
    """Memoized topic lookup bound to a specific snapshot of a topics mapping."""

    def __init__(self, topics: Mapping[str, Label]) -> None:
        self.topics = topics
        self.allowed_topics = {topic for topic, _ in topics.values() if topic != FILLER}
        self._cache: dict[str, Label | None] = {}
        # High-precision detail-bearing phrase index for Tier-4 caption/suggestedWord matching.
        self._phrase_index: dict[str, Label] = {}
        for k, v in topics.items():
            folded = _fold_accents(k)
            if (
                len(folded) >= 7
                and folded.isalpha()
                and v[0] not in (FILLER, "People and Personal Accounts")
                and v[1]
                and folded not in SUBSTRING_STOPLIST
                and folded not in CAPTION_PHRASE_STOPLIST
            ):
                self._phrase_index.setdefault(folded, v)

    def label(self, tag: str) -> Label | None:
        if tag in self._cache:
            return self._cache[tag]
        res = label_for(tag, self.topics)
        self._cache[tag] = res
        return res

    def match_phrase_text(self, text: str) -> list[Label]:
        """Match high-precision detail-bearing two-word phrases in captions or suggested words."""
        if not text:
            return []
        cleaned = URL_RE.sub(" ", text)
        cleaned = DESC_MENTION_RE.sub(" ", cleaned)
        cleaned = DESC_HASHTAG_RE.sub(" ", cleaned)
        words = re.findall(r"[^\W\d_]{2,}", _fold_accents(cleaned).lower())
        hits: list[Label] = []
        seen: set[str] = set()
        # Only accept two-word joined phrases carrying a specific detail (e.g. "golden retriever")
        # to avoid false positives on everyday English sentences.
        for i in range(len(words) - 1):
            joined = words[i] + words[i + 1]
            if joined in CAPTION_PHRASE_STOPLIST:
                continue
            lbl = self._phrase_index.get(joined)
            if lbl and lbl[0] not in seen:
                seen.add(lbl[0])
                hits.append(lbl)
        return hits[:3]


def hashtags_of(post: dict[str, Any]) -> list[str]:
    """The post's hashtags in lower case, each once. TikTok treats #Cats and #cats as one."""
    tags: dict[str, None] = {}

    def add(raw: Any) -> None:
        tag = _norm_tag(raw)
        if tag:
            tags[tag] = None

    for content in _as_list(post.get("contents")):
        if isinstance(content, Mapping):
            for extra in _as_list(content.get("textExtra")):
                if isinstance(extra, Mapping):
                    add(extra.get("hashtagName"))

    for extra in _as_list(post.get("textExtra")):
        if isinstance(extra, Mapping):
            add(extra.get("hashtagName"))

    for challenge in _as_list(post.get("challenges")):
        if isinstance(challenge, Mapping):
            add(challenge.get("title"))

    for raw_tag in _as_list(post.get("hashtags")):
        add(raw_tag)

    # Fallback to inline #tags in desc when structured hashtag lists are absent.
    if not tags and isinstance(post.get("desc"), str):
        for match in DESC_HASHTAG_RE.finditer(post["desc"]):
            candidate = match.group(1)
            # Skip numeric rankings like "rank #1" or "#2".
            if candidate.isdigit():
                continue
            add(candidate)

    return list(tags)


def mentions_of(post: dict[str, Any]) -> list[str]:
    """Unique lowercased @handles mentioned in structured textExtra or caption text."""
    handles: dict[str, None] = {}

    def add(raw: Any) -> None:
        if isinstance(raw, str):
            clean = raw.strip().lstrip("@").rstrip(".").lower()
            if clean and re.fullmatch(r"[a-z0-9._]{2,32}", clean):
                handles[clean] = None

    for raw in _as_list(post.get("mentions")):
        add(raw)
    for content in _as_list(post.get("contents")):
        if isinstance(content, Mapping):
            for extra in _as_list(content.get("textExtra")):
                if isinstance(extra, Mapping):
                    add(extra.get("userUniqueId"))
    for extra in _as_list(post.get("textExtra")):
        if isinstance(extra, Mapping):
            add(extra.get("userUniqueId"))
    if not handles and isinstance(post.get("desc"), str):
        for match in DESC_MENTION_RE.finditer(post["desc"]):
            add(match.group(1))
    return list(handles)


def labels_of(
    post: dict[str, Any],
    topics: Mapping[str, Label],
    matcher: TopicMatcher | None = None,
) -> tuple[list[str], list[str]]:
    """The post's topics and details, each once. An unknown tag stands as its own #topic."""
    found: dict[str, None] = {}
    details: dict[str, None] = {}
    lookup = matcher.label if matcher is not None else (lambda t: label_for(t, topics))
    for tag in hashtags_of(post):
        topic, detail = lookup(tag) or (f"#{tag}", "")
        if topic != FILLER:
            found[topic] = None
            if detail:
                details[detail] = None
    return list(found), list(details)


def classify_post_extended(
    post: dict[str, Any],
    matcher: TopicMatcher,
    post_overrides: Mapping[str, Label] | None = None,
) -> tuple[list[str], list[str], str]:
    """Multi-signal post classification falling back past hashtags when a post has none.

    Returns (topics, details, source) where source is one of:
    'hashtag', 'diversification', 'entity', 'caption', 'llm', 'unlabelled', or 'none'.
    """
    raw_topics, details = labels_of(post, matcher.topics, matcher)
    # Ignore People and Personal Accounts when deciding if hashtags gave a real subject topic.
    mapped_topics = [
        t for t in raw_topics if not t.startswith("#") and t != "People and Personal Accounts"
    ]
    if mapped_topics:
        return mapped_topics, details, "hashtag"

    # Tier 2: TikTok's own diversificationLabels mapped to canonical topics.
    div_topics: dict[str, None] = {}
    for lbl in _as_list(post.get("diversificationLabels")):
        if isinstance(lbl, str):
            mapped = map_diversification_label(lbl, matcher.allowed_topics or None)
            if mapped:
                div_topics[mapped] = None
    if div_topics:
        return list(div_topics), details, "diversification"

    # Tier 3: Structured entities (POI category and anchors).
    poi = post.get("poi")
    if isinstance(poi, Mapping):
        for field_name in ("category", "ttTypeNameTiny", "ttTypeNameMedium", "ttTypeNameSuper"):
            val = poi.get(field_name)
            if isinstance(val, str):
                mapped = map_poi_category(val, matcher.allowed_topics or None)
                if mapped:
                    return [mapped], details, "entity"
    for anc in _as_list(post.get("anchors")):
        if isinstance(anc, Mapping) and isinstance(anc.get("keyword"), str):
            lbl = matcher.label(anc["keyword"])
            if lbl and lbl[0] not in (FILLER, "People and Personal Accounts"):
                a_details = list(dict.fromkeys([*details, *([lbl[1]] if lbl[1] else [])]))
                return [lbl[0]], a_details, "entity"

    # Tier 4: High-precision phrase matches in suggestedWords, stickerText, carousel/series titles,
    # and caption text.
    text_parts: list[str] = []
    for sw in _as_list(post.get("suggestedWords")):
        if isinstance(sw, str):
            text_parts.append(sw)
    for st in _as_list(post.get("stickerText")):
        if isinstance(st, str):
            text_parts.append(st)
    if isinstance(post.get("imagePostTitle"), str):
        text_parts.append(post["imagePostTitle"])
    mix_info = post.get("mixInfo")
    if isinstance(mix_info, Mapping) and isinstance(mix_info.get("name"), str):
        text_parts.append(mix_info["name"])
    if isinstance(post.get("desc"), str):
        text_parts.append(post["desc"])
    phrase_hits = matcher.match_phrase_text(" ".join(text_parts))
    if phrase_hits:
        p_topics = list(dict.fromkeys(t for t, _ in phrase_hits))
        p_details = list(dict.fromkeys([*details, *(d for _, d in phrase_hits if d)]))
        return p_topics, p_details, "caption"

    # Tier 5: Cached opt-in LLM post-level label.
    pid = str(post.get("id") or "")
    if post_overrides and pid in post_overrides:
        topic, detail = post_overrides[pid]
        if topic and topic != FILLER:
            p_details = list(dict.fromkeys([*details, *([detail] if detail else [])]))
            return [topic], p_details, "llm"

    if raw_topics:
        return raw_topics, details, "unlabelled"
    return [], details, "none"


def _duration_bucket(seconds: int | None, is_photo: bool) -> str:
    if is_photo:
        return "Photo / Carousel"
    if seconds is None or seconds <= 0:
        return "Unknown"
    if seconds < 15:
        return "<15s"
    if seconds < 30:
        return "15-30s"
    if seconds < 60:
        return "30-60s"
    if seconds < 180:
        return "1-3m"
    if seconds < 600:
        return "3-10m"
    return "10m+"


def _follower_tier(followers: int | None) -> str:
    if followers is None or followers < 0:
        return "Unknown"
    if followers < 10_000:
        return "Nano (<10K)"
    if followers < 100_000:
        return "Micro (10K-100K)"
    if followers < 1_000_000:
        return "Mid (100K-1M)"
    if followers < 10_000_000:
        return "Macro (1M-10M)"
    return "Mega (10M+)"


def _play_bucket(plays: int | None) -> str:
    if plays is None or plays < 0:
        return "Unknown"
    if plays < 10_000:
        return "<10K"
    if plays < 100_000:
        return "10K-100K"
    if plays < 1_000_000:
        return "100K-1M"
    if plays < 10_000_000:
        return "1M-10M"
    return "10M+"


def _safe_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError, OverflowError):
        return None


def _parse_unix_timestamp(value: Any) -> datetime | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        ts = float(value)
    except (TypeError, ValueError):
        return None
    if ts > 1e11:
        ts /= 1000.0
    if ts < MIN_TIKTOK_EPOCH or ts >= 4_102_444_800:  # Between 2014-01-01 and 2100-01-01
        return None
    try:
        return datetime.fromtimestamp(ts, UTC)
    except (OSError, OverflowError, ValueError):
        return None


def _parse_iso_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is not None:
            return parsed.astimezone(UTC)
        return parsed.replace(tzinfo=UTC)
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(text[:19], fmt).replace(tzinfo=UTC)
        except ValueError:
            continue
    return None


def _format_timestamp(value: Any) -> str | None:
    dt = _parse_unix_timestamp(value)
    return dt.strftime("%Y-%m-%d %H:%M:%S") if dt else None


def _dedupe_posts(posts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    deduped: list[dict[str, Any]] = []
    seen: set[str] = set()
    dups = 0
    for post in posts:
        if not isinstance(post, dict):
            continue
        pid = str(post["id"]).strip() if post.get("id") not in (None, "") else ""
        if pid:
            if pid in seen:
                dups += 1
                continue
            seen.add(pid)
        deduped.append(post)
    if dups:
        log.warning(f"Skipped {dups} duplicate post ID(s) in post_data.json")
    return deduped


def count_frequencies(
    posts: list[dict[str, Any]],
    topics: Mapping[str, Label] | None = None,
    *,
    matcher: TopicMatcher | None = None,
    post_overrides: Mapping[str, Label] | None = None,
) -> dict[str, Counter]:
    """Count each field's values across posts, with each hashtag, topic and detail once per post.

    Filler hashtags are left out of the hashtag counts, and unknown ones get a table of their own.
    """
    active_matcher = matcher or TopicMatcher(topics or {})
    counts: dict[str, Counter] = {
        key: Counter()
        for key in (
            "uniqueId",
            "verified",
            "locationCreated",
            "diversificationLabels",
            "suggestedWords",
            "hashtagName",
            "topic",
            "detail",
            "unlabelled",
            # Extended counters
            "topicExtended",
            "sound",
            "soundAuthor",
            "language",
            "durationBucket",
            "followerTier",
            "mentions",
            "poi",
            "poiCity",
            "effects",
            "anchors",
            "mediaType",
        )
    }
    for post in posts:
        if not isinstance(post, dict):
            continue
        author = post.get("author") or {}
        if not isinstance(author, Mapping):
            author = {}
        raw_uid = _safe_str(author.get("uniqueId"))
        counts["uniqueId"][raw_uid.strip() if raw_uid and raw_uid.strip() else "Unknown"] += 1
        counts["verified"][bool(_safe_bool(author.get("verified")))] += 1
        raw_loc = _safe_str(post.get("locationCreated"))
        loc_val = raw_loc.strip() if raw_loc and raw_loc.strip() else "Unknown"
        counts["locationCreated"][loc_val] += 1

        div_labels = {
            s.strip()
            for s in _as_list(post.get("diversificationLabels"))
            if isinstance(s, str) and s.strip()
        }
        counts["diversificationLabels"].update(div_labels)

        sugg_words = {
            s.strip()
            for s in _as_list(post.get("suggestedWords"))
            if isinstance(s, str) and s.strip()
        }
        counts["suggestedWords"].update(sugg_words)

        tags = hashtags_of(post)
        found_topics: dict[str, None] = {}
        found_details: dict[str, None] = {}
        for tag in tags:
            label = active_matcher.label(tag)
            if label is None:
                counts["unlabelled"][tag] += 1
                found_topics[f"#{tag}"] = None
                counts["hashtagName"][tag] += 1
            else:
                topic, detail = label
                if topic != FILLER:
                    counts["hashtagName"][tag] += 1
                    found_topics[topic] = None
                    if detail:
                        found_details[detail] = None
        counts["topic"].update(found_topics.keys())
        counts["detail"].update(found_details.keys())

        ext_topics, _, _ = classify_post_extended(post, active_matcher, post_overrides)
        counts["topicExtended"].update(ext_topics)

        music = post.get("music")
        if isinstance(music, Mapping):
            title = (_safe_str(music.get("title")) or "").strip()
            m_author = (_safe_str(music.get("authorName")) or "").strip()
            if title:
                sound_label = f"{title} — {m_author}" if m_author else title
                counts["sound"][sound_label] += 1
            if m_author:
                counts["soundAuthor"][m_author] += 1

        lang = post.get("textLanguage")
        if isinstance(lang, str) and lang.strip() and lang.strip().lower() != "un":
            counts["language"][lang.strip().lower()] += 1

        is_photo = bool(_safe_bool(post.get("isPhotoPost"))) or post.get("mediaType") == "photo"
        counts["mediaType"]["Photo / Carousel" if is_photo else "Video"] += 1
        raw_video = post.get("video")
        dur = _safe_int(raw_video.get("duration")) if isinstance(raw_video, Mapping) else None
        counts["durationBucket"][_duration_bucket(dur, is_photo)] += 1
        counts["followerTier"][_follower_tier(_safe_int(author.get("followerCount")))] += 1
        counts["mentions"].update(mentions_of(post))

        poi = post.get("poi")
        if isinstance(poi, Mapping):
            poi_name = (_safe_str(poi.get("name")) or "").strip()
            poi_city = (_safe_str(poi.get("city")) or "").strip()
            if poi_name:
                counts["poi"][poi_name] += 1
            if poi_city:
                counts["poiCity"][poi_city] += 1

        for eff in _as_list(post.get("effectStickers")):
            if isinstance(eff, Mapping):
                eff_name = (_safe_str(eff.get("name")) or "").strip()
                if eff_name:
                    counts["effects"][eff_name] += 1

        for anc in _as_list(post.get("anchors")):
            if isinstance(anc, Mapping):
                anc_kw = (_safe_str(anc.get("keyword")) or "").strip()
                if anc_kw:
                    counts["anchors"][anc_kw] += 1

    return counts


def _post_url(post: Mapping[str, Any]) -> str:
    pid = _safe_str(post.get("id"))
    if not pid or not pid.strip():
        return ""
    author = post.get("author") or {}
    handle = (
        (_safe_str(author.get("uniqueId")) if isinstance(author, Mapping) else None) or "i"
    ).strip() or "i"
    kind = (
        "photo"
        if (bool(_safe_bool(post.get("isPhotoPost"))) or post.get("mediaType") == "photo")
        else "video"
    )
    return f"https://www.tiktok.com/@{handle}/{kind}/{pid.strip()}"


def csv_row(
    post: dict[str, Any],
    topics: Mapping[str, Label] | None = None,
    *,
    matcher: TopicMatcher | None = None,
    post_overrides: Mapping[str, Label] | None = None,
) -> dict[str, Any]:
    """One post flattened for posts.csv."""
    active_matcher = matcher or TopicMatcher(topics or {})
    found, details = labels_of(post, active_matcher.topics, active_matcher)
    ext_topics, ext_details, topic_source = classify_post_extended(
        post, active_matcher, post_overrides
    )
    merged_details = list(dict.fromkeys([*details, *ext_details]))
    author = post.get("author") or {}
    if not isinstance(author, Mapping):
        author = {}
    stats = post.get("stats") or {}
    if not isinstance(stats, Mapping):
        stats = {}
    music = post.get("music") or {}
    if not isinstance(music, Mapping):
        music = {}
    poi = post.get("poi") or {}
    if not isinstance(poi, Mapping):
        poi = {}

    created_dt = _parse_unix_timestamp(post.get("createTime"))
    activity_ts = _activity_timestamp(post)
    liked_dt = _parse_iso_datetime(activity_ts)
    age_days: float | None = None
    if created_dt and liked_dt:
        delta = (liked_dt - created_dt).total_seconds() / 86400.0
        if delta >= 0:
            age_days = round(delta, 2)

    plays = _safe_int(stats.get("playCount"))
    likes = _safe_int(stats.get("diggCount"))
    comments = _safe_int(stats.get("commentCount"))
    shares = _safe_int(stats.get("shareCount"))
    saves = _safe_int(stats.get("collectCount"))
    eng_rate: float | None = None
    if plays and plays > 0:
        interactions = sum(v for v in (likes, comments, shares, saves) if v is not None and v >= 0)
        eng_rate = round(interactions / plays, 4)

    effects = [
        name.strip()
        for eff in _as_list(post.get("effectStickers"))
        if isinstance(eff, Mapping) and (name := _safe_str(eff.get("name"))) and name.strip()
    ]
    stickers = [
        s.strip() for s in _as_list(post.get("stickerText")) if isinstance(s, str) and s.strip()
    ]
    anchors = [
        kw.strip()
        for anc in _as_list(post.get("anchors"))
        if isinstance(anc, Mapping) and (kw := _safe_str(anc.get("keyword"))) and kw.strip()
    ]
    is_photo = bool(_safe_bool(post.get("isPhotoPost"))) or post.get("mediaType") == "photo"
    return {
        "id": _safe_str(post.get("id")),
        "url": _post_url(post),
        "likedAt": _safe_str(post.get("likedAt")) or activity_ts,
        "createTime": created_dt.strftime("%Y-%m-%d %H:%M:%S") if created_dt else None,
        "author": _safe_str(author.get("uniqueId")),
        "verified": _safe_bool(author.get("verified")),
        "followers": _safe_int(author.get("followerCount")),
        "desc": _safe_str(post.get("desc")),
        "hashtags": " ".join(hashtags_of(post)),
        "topics": "|".join(found),
        "details": "|".join(merged_details),
        "sound": _safe_str(music.get("title")),
        "soundAuthor": _safe_str(music.get("authorName")),
        "originalSound": _safe_bool(music.get("original")),
        "language": _safe_str(post.get("textLanguage")),
        "duration": _safe_int((post.get("video") or {}).get("duration"))
        if isinstance(post.get("video"), Mapping)
        else None,
        "plays": plays,
        "likes": likes,
        "comments": comments,
        "shares": shares,
        "saves": saves,
        "reposts": _safe_int(stats.get("repostCount")),
        "location": _safe_str(post.get("locationCreated")),
        "labels": "|".join(
            s for s in _as_list(post.get("diversificationLabels")) if isinstance(s, str) and s
        ),
        "isAd": _safe_bool(post.get("isAd")),
        "isAigc": _safe_bool(post.get("isAigc")),
        "isFavorite": _safe_bool(post.get("isFavorite")),
        "authorNickname": _safe_str(author.get("nickname")),
        "mentions": " ".join(mentions_of(post)),
        "suggestedWords": "|".join(
            s for s in _as_list(post.get("suggestedWords")) if isinstance(s, str) and s
        ),
        "topicsExtended": "|".join(ext_topics),
        "topicSource": topic_source,
        "engagementRate": eng_rate,
        "contentAgeDays": age_days,
        "mediaType": "photo" if is_photo else "video",
        "poiName": _safe_str(poi.get("name")),
        "poiCity": _safe_str(poi.get("city")),
        "effects": "|".join(effects),
        "sources": "|".join(
            val for s in _as_list(post.get("sources")) if (val := _safe_str(s)) and val.strip()
        ),
        "stickerText": "|".join(stickers),
        "slideCount": _safe_int(post.get("slideCount")),
        "poiCategory": _safe_str(poi.get("category")),
        "anchors": "|".join(anchors),
    }


def _escape_excel_value(value: Any) -> Any:
    if isinstance(value, str) and EXCEL_FORMULA_RE.match(value):
        return f"'{value}"
    return value


def write_csv(
    posts: list[dict[str, Any]],
    path: Path,
    topics: Mapping[str, Label],
    *,
    matcher: TopicMatcher | None = None,
    post_overrides: Mapping[str, Label] | None = None,
    excel_safe: bool = False,
) -> None:
    active_matcher = matcher or TopicMatcher(topics)
    rows = [
        csv_row(post, topics, matcher=active_matcher, post_overrides=post_overrides)
        for post in posts
        if isinstance(post, Mapping)
    ]
    if excel_safe:
        rows = [{k: _escape_excel_value(v) for k, v in row.items()} for row in rows]
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=list(CSV_COLUMNS))
    writer.writeheader()
    writer.writerows(rows)
    try:
        # The BOM is what makes Excel read it as UTF-8 instead of mangling every emoji.
        _atomic_write_text(path, buf.getvalue(), encoding="utf-8-sig")
    except PermissionError:
        raise PermissionError(
            f"Couldn't write {path} because another program (such as Excel) has it open."
        ) from None


def write_tables(counts: dict[str, Counter], output_dir: Path) -> None:
    text_dir = output_dir / "output_directory"
    json_dir = output_dir / "json_output_directory"
    text_dir.mkdir(parents=True, exist_ok=True)
    json_dir.mkdir(parents=True, exist_ok=True)
    for key, counter in counts.items():
        ranked = counter.most_common()
        txt_content = "".join(f"{item}: {count}\n" for item, count in ranked)
        _atomic_write_text(text_dir / f"{key}.txt", txt_content, encoding="utf-8")
        _atomic_write_json(json_dir / f"{key}.json", dict(ranked), indent=4)


def write_unlabelled(counter: Counter, path: Path, *, excel_safe: bool = False) -> None:
    """Tags the table doesn't know, most used first, in the same columns as my_topics.csv."""
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["tag", "topic", "detail", "posts"])
    writer.writerows(
        [_escape_excel_value(tag) if excel_safe else tag, "", "", n]
        for tag, n in counter.most_common()
    )
    _atomic_write_text(path, buf.getvalue(), encoding="utf-8-sig")


def _compute_export_analytics(
    activity: Mapping[str, Any],
    matcher: TopicMatcher,
    scraped_creator_counts: Counter | None = None,
    *,
    tz: tzinfo | None = UTC,
) -> dict[str, Any]:
    watches = _as_list(activity.get("watches"))
    searches = _as_list(activity.get("searches"))
    comments = _as_list(activity.get("comments"))
    shares = _as_list(activity.get("shares"))
    following = _as_list(activity.get("following"))
    followers = _as_list(activity.get("followers"))

    watch_months: Counter[str] = Counter()
    watch_hours: Counter[int] = Counter()
    for item in watches:
        dt = _parse_iso_datetime(item.get("date") if isinstance(item, Mapping) else None)
        if dt:
            local_dt = dt.astimezone(tz)
            watch_months[local_dt.strftime("%Y-%m")] += 1
            watch_hours[local_dt.hour] += 1

    search_queries: Counter[str] = Counter()
    search_topics: Counter[str] = Counter()
    for item in searches:
        if not isinstance(item, Mapping):
            continue
        q = str(item.get("query") or "").strip().lower()
        if q:
            search_queries[q] += 1
            for t, _ in matcher.match_phrase_text(q):
                search_topics[t] += 1

    share_methods: Counter[str] = Counter()
    for item in shares:
        if isinstance(item, Mapping):
            method = str(item.get("method") or "Unknown").strip()
            if method:
                share_methods[method] += 1

    comment_months: Counter[str] = Counter()
    comment_lengths: list[int] = []
    for item in comments:
        if not isinstance(item, Mapping):
            continue
        body = str(item.get("comment") or "").strip()
        if body:
            comment_lengths.append(len(body))
        dt = _parse_iso_datetime(item.get("date"))
        if dt:
            local_dt = dt.astimezone(tz)
            comment_months[local_dt.strftime("%Y-%m")] += 1

    following_set = {
        str(it.get("userName") or "").strip().lower()
        for it in following
        if isinstance(it, Mapping) and it.get("userName")
    }
    follower_set = {
        str(it.get("userName") or "").strip().lower()
        for it in followers
        if isinstance(it, Mapping) and it.get("userName")
    }
    mutuals = following_set & follower_set

    unfollowed_favorites: list[dict[str, Any]] = []
    followed_like_share: float | None = None
    if scraped_creator_counts and following_set:
        total_liked = sum(v for k, v in scraped_creator_counts.items() if k != "Unknown")
        from_followed = sum(
            v
            for k, v in scraped_creator_counts.items()
            if k != "Unknown" and k.lower() in following_set
        )
        if total_liked:
            followed_like_share = round(from_followed / total_liked * 100, 1)
        for creator, count in scraped_creator_counts.most_common(100):
            if creator != "Unknown" and count >= 2 and creator.lower() not in following_set:
                unfollowed_favorites.append({"creator": creator, "likes": count})
            if len(unfollowed_favorites) >= 15:
                break

    out: dict[str, Any] = {
        "counts": activity.get("counts") or {},
        "watchByMonth": _fill_month_gaps(watch_months),
        "watchPeakHourUtc": watch_hours.most_common(1)[0][0] if watch_hours else None,
        "topSearches": [{"query": q, "count": n} for q, n in search_queries.most_common(30)],
        "searchTopics": dict(search_topics.most_common(20)),
        "shareMethods": dict(share_methods.most_common(15)),
        "commentByMonth": _fill_month_gaps(comment_months),
        "avgCommentLength": round(statistics.mean(comment_lengths), 1) if comment_lengths else 0.0,
        "social": {
            "following": len(following_set),
            "followers": len(follower_set),
            "mutuals": len(mutuals),
            "followedLikeSharePct": followed_like_share,
            "topUnfollowedLikedCreators": unfollowed_favorites,
        },
    }
    profile = activity.get("profile")
    if isinstance(profile, Mapping) and profile:
        out["profile"] = dict(profile)
    return out


def _resolve_tz(tz_name: str) -> tuple[tzinfo | None, str]:
    """Resolve UTC, 'local', fixed UTC/GMT offsets, or IANA names safely on Windows/Linux.

    Returns (None, 'local') for 'local' so dt.astimezone(None) uses accurate per-date DST.
    """
    cleaned = tz_name.strip()
    upper = cleaned.upper()
    if upper in ("", "UTC", "Z"):
        return UTC, "UTC"
    if upper == "LOCAL":
        return None, "local"
    compact = re.sub(r"\s+", "", upper)
    offset_match = re.fullmatch(r"(?:UTC|GMT)?([+-])(\d{1,2})(?::?(\d{2}))?", compact)
    if offset_match:
        sign = 1 if offset_match.group(1) == "+" else -1
        hours = int(offset_match.group(2))
        mins = int(offset_match.group(3) or 0)
        if hours <= 14 and mins < 60:
            delta = timedelta(hours=hours, minutes=mins) * sign
            return timezone(delta), cleaned
        log.warning(f"Timezone offset {tz_name!r} is out of range (-14..+14); falling back to UTC")
        return UTC, "UTC"
    try:
        return ZoneInfo(cleaned), cleaned
    except (ZoneInfoNotFoundError, ValueError):
        # Case-insensitive IANA lookup (e.g. america/toronto -> America/Toronto).
        try:
            avail = {name.lower(): name for name in available_timezones()}
            canonical = avail.get(cleaned.lower())
            if canonical:
                return ZoneInfo(canonical), canonical
        except Exception:  # noqa: S110
            pass
        log.warning(
            f"Couldn't load timezone {tz_name!r} (install 'tzdata' on Windows for IANA names "
            "or pass a fixed offset like UTC-5); falling back to UTC"
        )
        return UTC, "UTC"


def _fill_month_gaps(monthly: Mapping[str, int]) -> dict[str, int]:
    """Insert 0-count entries for missing calendar months so timeline bars have a true time axis."""
    if not monthly:
        return {}
    keys = sorted(monthly)
    if len(keys) <= 1:
        return {k: monthly[k] for k in keys}
    y0, m0 = (int(p) for p in keys[0].split("-"))
    y1, m1 = (int(p) for p in keys[-1].split("-"))
    # Cap gap filling at 20 years to avoid runaway memory on corrupted dates.
    if (y1 - y0) * 12 + (m1 - m0) > 240:
        return {k: monthly[k] for k in keys}
    out: dict[str, int] = {}
    y, m = y0, m0
    while (y, m) <= (y1, m1):
        mk = f"{y:04d}-{m:02d}"
        out[mk] = monthly.get(mk, 0)
        m += 1
        if m > 12:
            m = 1
            y += 1
    return out


def compute_analytics(
    posts: list[dict[str, Any]],
    counts: dict[str, Counter],
    matcher: TopicMatcher,
    *,
    tz_name: str = "UTC",
    post_overrides: Mapping[str, Label] | None = None,
    unavailable: list[dict[str, Any]] | None = None,
    export_activity: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    """Compute rich analytics_summary.json, creators.csv rows, and topics_summary.csv rows."""
    tz, tz_name = _resolve_tz(tz_name)

    total_posts = len(posts)
    durations: list[int] = []
    plays_list: list[int] = []
    likes_list: list[int] = []
    comments_list: list[int] = []
    shares_list: list[int] = []
    saves_list: list[int] = []
    reposts_list: list[int] = []
    like_rates: list[float] = []
    comment_rates: list[float] = []
    share_rates: list[float] = []
    save_rates: list[float] = []
    play_buckets: Counter[str] = Counter()

    likes_by_month: Counter[str] = Counter()
    likes_by_year: Counter[str] = Counter()
    heatmap = [[0 for _ in range(24)] for _ in range(7)]  # 0=Mon .. 6=Sun
    liked_dts_local: list[datetime] = []
    liked_dts_utc: list[datetime] = []
    age_lag_days: list[float] = []
    age_lag_buckets: Counter[str] = Counter()
    monthly_topics: dict[str, Counter[str]] = defaultdict(Counter)
    topic_pairs: Counter[tuple[str, str]] = Counter()
    hashtag_pairs: Counter[tuple[str, str]] = Counter()
    unmapped_div_labels: Counter[str] = Counter()

    cov: Counter[str] = Counter()
    original_sound_count = 0
    reused_sound_count = 0
    ad_count = 0
    aigc_count = 0
    fav_count = 0
    photo_count = 0
    verified_count = 0

    creator_agg: dict[str, dict[str, Any]] = {}
    topic_agg: dict[str, dict[str, Any]] = {}
    highlights: dict[str, tuple[float, dict[str, Any]]] = {}

    def consider_highlight(
        key: str, score: float, post: Mapping[str, Any], extra: dict[str, Any]
    ) -> None:
        prev = highlights.get(key)
        if prev is None or score > prev[0]:
            author = post.get("author") or {}
            handle = author.get("uniqueId") if isinstance(author, Mapping) else None
            highlights[key] = (
                score,
                {
                    "id": str(post.get("id") or ""),
                    "url": _post_url(post),
                    "author": handle or "Unknown",
                    "desc": str(post.get("desc") or "")[:180],
                    **extra,
                },
            )

    for post in posts:
        if not isinstance(post, dict):
            continue
        author = post.get("author") or {}
        if not isinstance(author, Mapping):
            author = {}
        stats = post.get("stats") or {}
        if not isinstance(stats, Mapping):
            stats = {}
        music = post.get("music") or {}
        if not isinstance(music, Mapping):
            music = {}

        handle = (_safe_str(author.get("uniqueId")) or "").strip() or "Unknown"
        is_verified = bool(_safe_bool(author.get("verified")))
        if is_verified:
            verified_count += 1
        if _safe_bool(post.get("isAd")):
            ad_count += 1
        if _safe_bool(post.get("isAigc")):
            aigc_count += 1
        if _safe_bool(post.get("isFavorite")):
            fav_count += 1
        is_photo = bool(_safe_bool(post.get("isPhotoPost"))) or post.get("mediaType") == "photo"
        if is_photo:
            photo_count += 1

        orig_sound = _safe_bool(music.get("original"))
        if orig_sound is True:
            original_sound_count += 1
        elif orig_sound is False:
            reused_sound_count += 1

        raw_video = post.get("video")
        dur = _safe_int(raw_video.get("duration")) if isinstance(raw_video, Mapping) else None
        if dur is not None and dur > 0:
            durations.append(dur)
            consider_highlight("longest", float(dur), post, {"duration": dur})

        plays = _safe_int(stats.get("playCount"))
        likes = _safe_int(stats.get("diggCount"))
        comments = _safe_int(stats.get("commentCount"))
        shares = _safe_int(stats.get("shareCount"))
        saves = _safe_int(stats.get("collectCount"))
        reposts = _safe_int(stats.get("repostCount"))
        if plays is not None and plays >= 0:
            plays_list.append(plays)
            play_buckets[_play_bucket(plays)] += 1
            if plays > 0:
                consider_highlight(
                    "mostViral", float(plays), post, {"plays": plays, "likes": likes}
                )
            if plays >= 50:
                # Hidden gem: smallest play count (negated score for max-tracker).
                consider_highlight(
                    "hiddenGem", -float(plays), post, {"plays": plays, "likes": likes}
                )
        if likes is not None and likes >= 0:
            likes_list.append(likes)
        if comments is not None and comments >= 0:
            comments_list.append(comments)
            if comments > 0:
                consider_highlight("mostCommented", float(comments), post, {"comments": comments})
        if shares is not None and shares >= 0:
            shares_list.append(shares)
        if saves is not None and saves >= 0:
            saves_list.append(saves)
            if saves > 0:
                consider_highlight(
                    "mostSaved", float(saves), post, {"saves": saves, "likes": likes}
                )
        if reposts is not None and reposts >= 0:
            reposts_list.append(reposts)

        eng_rate: float | None = None
        if plays and plays > 0:
            if likes is not None and likes >= 0:
                like_rates.append(likes / plays)
            if comments is not None and comments >= 0:
                comment_rates.append(comments / plays)
            if shares is not None and shares >= 0:
                share_rates.append(shares / plays)
            if saves is not None and saves >= 0:
                save_rates.append(saves / plays)
            interactions = sum(
                v for v in (likes, comments, shares, saves) if v is not None and v >= 0
            )
            eng_rate = interactions / plays

        if saves is not None and saves >= 0 and likes is not None and likes >= 100:
            ratio = saves / likes
            consider_highlight(
                "highestSaveRate",
                ratio,
                post,
                {"saveToLikeRatio": round(ratio, 3), "saves": saves, "likes": likes},
            )

        for dl in _as_list(post.get("diversificationLabels")):
            if (
                isinstance(dl, str)
                and dl.strip()
                and not map_diversification_label(dl, matcher.allowed_topics or None)
            ):
                unmapped_div_labels[dl.strip()] += 1

        tags = hashtags_of(post)
        if not tags:
            cov["zeroHashtagPosts"] += 1
        elif all((matcher.label(t) or ("", ""))[0] == FILLER for t in tags):
            cov["fillerOnlyPosts"] += 1

        ext_topics, ext_details, source = classify_post_extended(post, matcher, post_overrides)
        cov[f"source_{source}"] += 1

        # Track per-topic details and hashtags so Golden Retriever stays under Dogs only,
        # and propagate Tier 3/4/5 details for non-hashtag classifications.
        topic_details_map: dict[str, set[str]] = defaultdict(set)
        topic_tags_map: dict[str, set[str]] = defaultdict(set)
        for tag in tags:
            lbl = matcher.label(tag)
            if lbl and lbl[0] not in (FILLER, "People and Personal Accounts"):
                topic_tags_map[lbl[0]].add(tag)
                if lbl[1]:
                    topic_details_map[lbl[0]].add(lbl[1])
        if source != "hashtag" and ext_details:
            for t in ext_topics:
                if not t.startswith("#") and t != "People and Personal Accounts":
                    topic_details_map[t].update(ext_details)

        # Co-occurrence pairs
        clean_topics = sorted(
            t for t in ext_topics if not t.startswith("#") and t != "People and Personal Accounts"
        )
        for i in range(len(clean_topics)):
            for j in range(i + 1, len(clean_topics)):
                topic_pairs[(clean_topics[i], clean_topics[j])] += 1

        real_tags = sorted(t for t in tags if (matcher.label(t) or ("", ""))[0] != FILLER)[:12]
        for i in range(len(real_tags)):
            for j in range(i + 1, len(real_tags)):
                hashtag_pairs[(real_tags[i], real_tags[j])] += 1

        activity_ts = _activity_timestamp(post)
        liked_dt_utc = _parse_iso_datetime(activity_ts)
        created_dt_utc = _parse_unix_timestamp(post.get("createTime"))
        month_key = ""
        if liked_dt_utc:
            liked_dts_utc.append(liked_dt_utc)
            local_dt = liked_dt_utc.astimezone(tz)
            liked_dts_local.append(local_dt)
            month_key = local_dt.strftime("%Y-%m")
            likes_by_month[month_key] += 1
            likes_by_year[local_dt.strftime("%Y")] += 1
            heatmap[local_dt.weekday()][local_dt.hour] += 1
            for topic in clean_topics:
                monthly_topics[month_key][topic] += 1
        if created_dt_utc:
            consider_highlight(
                "oldest",
                -created_dt_utc.timestamp(),
                post,
                {"createTime": created_dt_utc.strftime("%Y-%m-%d")},
            )
        if liked_dt_utc and created_dt_utc:
            days = (liked_dt_utc - created_dt_utc).total_seconds() / 86400.0
            if days >= 0:
                age_lag_days.append(days)
                if days < 1 / 24:
                    age_lag_buckets["<1h"] += 1
                elif days < 1:
                    age_lag_buckets["1-24h"] += 1
                elif days < 7:
                    age_lag_buckets["1-7d"] += 1
                elif days < 30:
                    age_lag_buckets["7-30d"] += 1
                elif days < 365:
                    age_lag_buckets["1-12m"] += 1
                else:
                    age_lag_buckets["1y+"] += 1

        # Per-creator rollup
        if handle != "Unknown":
            cur_followers = _safe_int(author.get("followerCount"))
            cur_nickname = (_safe_str(author.get("nickname")) or "").strip()
            entry = creator_agg.setdefault(
                handle,
                {
                    "uniqueId": handle,
                    "nickname": cur_nickname,
                    "verified": is_verified,
                    "followers": cur_followers,
                    "likedPosts": 0,
                    "favoritePosts": 0,
                    "plays": [],
                    "engRates": [],
                    "topics": Counter(),
                    "firstLikedAt": "",
                    "lastLikedAt": "",
                },
            )
            if cur_nickname and not entry["nickname"]:
                entry["nickname"] = cur_nickname
            if is_verified:
                entry["verified"] = True
            if cur_followers is not None and (
                entry["followers"] is None or cur_followers > entry["followers"]
            ):
                entry["followers"] = cur_followers
            entry["likedPosts"] += 1
            if _safe_bool(post.get("isFavorite")):
                entry["favoritePosts"] += 1
            if plays is not None and plays >= 0:
                entry["plays"].append(plays)
            if eng_rate is not None:
                entry["engRates"].append(eng_rate)
            entry["topics"].update(clean_topics)
            liked_str = activity_ts or ""
            if liked_str:
                if not entry["firstLikedAt"] or liked_str < entry["firstLikedAt"]:
                    entry["firstLikedAt"] = liked_str
                if not entry["lastLikedAt"] or liked_str > entry["lastLikedAt"]:
                    entry["lastLikedAt"] = liked_str

        # Per-topic rollup
        for topic in clean_topics:
            t_entry = topic_agg.setdefault(
                topic,
                {
                    "topic": topic,
                    "postCount": 0,
                    "creators": set(),
                    "favoriteCount": 0,
                    "engRates": [],
                    "details": Counter(),
                    "hashtags": Counter(),
                    "firstMonth": "",
                    "lastMonth": "",
                },
            )
            t_entry["postCount"] += 1
            if handle != "Unknown":
                t_entry["creators"].add(handle)
            if post.get("isFavorite"):
                t_entry["favoriteCount"] += 1
            if eng_rate is not None:
                t_entry["engRates"].append(eng_rate)
            t_entry["details"].update(topic_details_map.get(topic, ()))
            t_entry["hashtags"].update(topic_tags_map.get(topic, ()))
            if month_key:
                if not t_entry["firstMonth"] or month_key < t_entry["firstMonth"]:
                    t_entry["firstMonth"] = month_key
                if not t_entry["lastMonth"] or month_key > t_entry["lastMonth"]:
                    t_entry["lastMonth"] = month_key

    # Binge session gaps computed in UTC so DST transitions never merge a 70-minute gap.
    liked_dts_utc.sort()
    liked_dts_local.sort()
    sessions: list[int] = []
    if liked_dts_utc:
        cur_len = 1
        for prev_dt, cur_dt in itertools.pairwise(liked_dts_utc):
            if (cur_dt - prev_dt) <= timedelta(minutes=30):
                cur_len += 1
            else:
                sessions.append(cur_len)
                cur_len = 1
        sessions.append(cur_len)

    active_days = sorted({dt.date() for dt in liked_dts_local})
    longest_streak = 0
    if active_days:
        run_len = 1
        longest_streak = 1
        for prev_d, cur_d in itertools.pairwise(active_days):
            if (cur_d - prev_d).days == 1:
                run_len += 1
                longest_streak = max(longest_streak, run_len)
            else:
                run_len = 1
    late_night = sum(1 for dt in liked_dts_local if 0 <= dt.hour < 5)
    late_night_pct = round(late_night / len(liked_dts_local) * 100, 1) if liked_dts_local else 0.0

    # Monthly topic evolution: filter out raw #unlabelled/personal before slicing top 8,
    # and fill calendar month gaps with 0.
    filled_months = _fill_month_gaps(likes_by_month)
    top_evol_topics = [
        t
        for t, _ in counts["topicExtended"].most_common()
        if not t.startswith("#") and t != "People and Personal Accounts"
    ][:8]
    ordered_months = list(filled_months)
    topic_evolution = {
        "months": ordered_months,
        "series": {
            t: [monthly_topics[m].get(t, 0) for m in ordered_months] for t in top_evol_topics
        },
    }

    # Drop hiddenGem on tiny datasets where a lone post would be both Most Viral and Hidden Gem.
    if len(plays_list) < 10:
        highlights.pop("hiddenGem", None)

    if unmapped_div_labels:
        top_unmapped = ", ".join(f"{k} ({v})" for k, v in unmapped_div_labels.most_common(5))
        log.debug(f"Unmapped TikTok diversificationLabels: {top_unmapped}")

    following_set: set[str] = set()
    if export_activity:
        following_set = {
            str(it.get("userName") or "").strip().lower()
            for it in (export_activity.get("following") or ())
            if isinstance(it, Mapping) and it.get("userName")
        }

    creators_rows: list[dict[str, Any]] = []
    for item in sorted(
        creator_agg.values(), key=lambda x: (-x["likedPosts"], x["uniqueId"].casefold())
    ):
        liked_n = item["likedPosts"]
        creators_rows.append(
            {
                "uniqueId": item["uniqueId"],
                "nickname": item["nickname"],
                "verified": item["verified"],
                "followers": item["followers"],
                "followerTier": _follower_tier(item["followers"]),
                "likedPosts": liked_n,
                "favoritePosts": item["favoritePosts"],
                "favoriteRate": round(item["favoritePosts"] / liked_n, 3) if liked_n else 0.0,
                "shareOfLikesPct": round(liked_n / total_posts * 100, 2) if total_posts else 0.0,
                "medianPlays": int(statistics.median(item["plays"])) if item["plays"] else None,
                "avgEngagementRate": round(statistics.mean(item["engRates"]), 4)
                if item["engRates"]
                else None,
                "topTopics": "|".join(t for t, _ in item["topics"].most_common(5)),
                "firstLikedAt": item["firstLikedAt"],
                "lastLikedAt": item["lastLikedAt"],
                "isFollowed": (
                    (item["uniqueId"].lower() in following_set) if following_set else None
                ),
            }
        )

    topics_rows: list[dict[str, Any]] = []
    for item in sorted(
        topic_agg.values(), key=lambda x: (-x["postCount"], x["topic"].casefold())
    ):
        cnt = item["postCount"]
        topics_rows.append(
            {
                "topic": item["topic"],
                "postCount": cnt,
                "postSharePct": round(cnt / total_posts * 100, 2) if total_posts else 0.0,
                "uniqueCreators": len(item["creators"]),
                "favoriteCount": item["favoriteCount"],
                "avgEngagementRate": round(statistics.mean(item["engRates"]), 4)
                if item["engRates"]
                else None,
                "topDetails": "|".join(d for d, _ in item["details"].most_common(5)),
                "topHashtags": " ".join(h for h, _ in item["hashtags"].most_common(8)),
                "firstSeenMonth": item["firstMonth"],
                "lastSeenMonth": item["lastMonth"],
            }
        )

    total_non_filler_uses = sum(counts["hashtagName"].values())
    unlabelled_uses = sum(counts["unlabelled"].values())
    tag_coverage_pct: float | None = (
        round((total_non_filler_uses - unlabelled_uses) / total_non_filler_uses * 100, 1)
        if total_non_filler_uses
        else None
    )

    unavail_count = len(unavailable or [])
    link_rot_pct = (
        round(unavail_count / (total_posts + unavail_count) * 100, 1)
        if (total_posts + unavail_count)
        else 0.0
    )
    sound_total = original_sound_count + reused_sound_count
    repeat_creators = sum(1 for c in creators_rows if c["likedPosts"] >= 2)

    summary: dict[str, Any] = {
        "timezone": tz_name,
        "overview": {
            "totalPosts": total_posts,
            "uniqueCreators": len(creator_agg),
            "repeatCreators": repeat_creators,
            "verifiedPct": round(verified_count / total_posts * 100, 1) if total_posts else 0.0,
            "favoritePct": round(fav_count / total_posts * 100, 1) if total_posts else 0.0,
            "adPct": round(ad_count / total_posts * 100, 2) if total_posts else 0.0,
            "aigcPct": round(aigc_count / total_posts * 100, 2) if total_posts else 0.0,
            "photoPct": round(photo_count / total_posts * 100, 1) if total_posts else 0.0,
            "totalDurationSeconds": sum(durations),
            "medianDurationSeconds": int(statistics.median(durations)) if durations else None,
            "medianPlays": int(statistics.median(plays_list)) if plays_list else None,
            "medianLikes": int(statistics.median(likes_list)) if likes_list else None,
            "dateMin": liked_dts_local[0].strftime("%Y-%m-%d") if liked_dts_local else None,
            "dateMax": liked_dts_local[-1].strftime("%Y-%m-%d") if liked_dts_local else None,
            "unavailableCount": unavail_count,
            "linkRotPct": link_rot_pct,
        },
        "classificationCoverage": {
            "totalPosts": total_posts,
            "zeroHashtagPosts": cov["zeroHashtagPosts"],
            "fillerOnlyPosts": cov["fillerOnlyPosts"],
            "byHashtag": cov["source_hashtag"],
            "byDiversification": cov["source_diversification"],
            "byEntity": cov["source_entity"],
            "byCaption": cov["source_caption"],
            "byLlm": cov["source_llm"],
            "unlabelledHashtagOnly": cov["source_unlabelled"],
            "unclassified": cov["source_none"],
            "tagCoveragePct": tag_coverage_pct,
            "uniqueUnlabelledTags": len(counts["unlabelled"]),
            "topUnlabelledTags": [
                {"tag": t, "count": n} for t, n in counts["unlabelled"].most_common(10)
            ],
        },
        "temporal": {
            "likesByMonth": filled_months,
            "likesByYear": dict(sorted(likes_by_year.items())),
            "activityHeatmap": heatmap,
            "topicEvolution": topic_evolution,
            "contentAgeLag": {
                "buckets": dict(age_lag_buckets),
                "medianDays": round(statistics.median(age_lag_days), 1) if age_lag_days else None,
            },
            "bingeSessions": {
                "totalSessions": len(sessions),
                "avgLikesPerSession": round(statistics.mean(sessions), 1) if sessions else 0.0,
                "maxLikesInSession": max(sessions, default=0),
                "longestDailyStreak": longest_streak,
                "lateNightPct": late_night_pct,
            },
        },
        "audio": {
            "originalSoundCount": original_sound_count,
            "reusedSoundCount": reused_sound_count,
            "originalSoundPct": round(original_sound_count / sound_total * 100, 1)
            if sound_total
            else 0.0,
            "topSounds": dict(counts["sound"].most_common(30)),
            "topSoundAuthors": dict(counts["soundAuthor"].most_common(30)),
        },
        "engagement": {
            "playBuckets": dict(play_buckets),
            "avgLikeRatePct": round(statistics.mean(like_rates) * 100, 2) if like_rates else None,
            "avgCommentRatePct": round(statistics.mean(comment_rates) * 100, 2)
            if comment_rates
            else None,
            "avgShareRatePct": round(statistics.mean(share_rates) * 100, 2)
            if share_rates
            else None,
            "avgSaveRatePct": round(statistics.mean(save_rates) * 100, 2) if save_rates else None,
        },
        "cooccurrence": {
                "topTopicPairs": [
                    {"a": a, "b": b, "count": n} for (a, b), n in topic_pairs.most_common(25)
                ],
                "topHashtagPairs": [
                    {"a": a, "b": b, "count": n} for (a, b), n in hashtag_pairs.most_common(25)
                ],
            },
        "topCreatorsTable": creators_rows[:50],
        "highlights": {k: v for k, (_, v) in highlights.items()},
    }

    if export_activity:
        summary["exportActivity"] = _compute_export_analytics(
            export_activity, matcher, counts["uniqueId"] if total_posts else None, tz=tz
        )

    return summary, creators_rows, topics_rows


def _write_dict_csv(
    rows: list[dict[str, Any]],
    fieldnames: list[str],
    path: Path,
    *,
    excel_safe: bool = False,
) -> None:
    out_rows = (
        [{k: _escape_excel_value(v) for k, v in row.items()} for row in rows]
        if excel_safe
        else rows
    )
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=fieldnames)
    writer.writeheader()
    writer.writerows(out_rows)
    try:
        _atomic_write_text(path, buf.getvalue(), encoding="utf-8-sig")
    except PermissionError:
        log.warning(f"Couldn't update {path} because another program has it open")


def write_sqlite(
    posts: list[dict[str, Any]],
    creators_rows: list[dict[str, Any]],
    matcher: TopicMatcher,
    path: Path,
    *,
    post_overrides: Mapping[str, Label] | None = None,
    export_activity: Mapping[str, Any] | None = None,
) -> None:
    """Write normalized SQLite database with indexes and optional FTS5 full-text search."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.unlink(missing_ok=True)
    try:
        conn = sqlite3.connect(tmp)
        try:
            cur = conn.cursor()
            cur.executescript(
                """
                CREATE TABLE posts (
                    id TEXT PRIMARY KEY,
                    url TEXT,
                    liked_at TEXT,
                    create_time TEXT,
                    content_age_days REAL,
                    author_unique_id TEXT,
                    author_nickname TEXT,
                    author_verified INTEGER,
                    author_followers INTEGER,
                    desc TEXT,
                    sound_title TEXT,
                    sound_author TEXT,
                    original_sound INTEGER,
                    language TEXT,
                    duration INTEGER,
                    plays INTEGER,
                    likes INTEGER,
                    comments INTEGER,
                    shares INTEGER,
                    saves INTEGER,
                    reposts INTEGER,
                    engagement_rate REAL,
                    location_created TEXT,
                    is_ad INTEGER,
                    is_aigc INTEGER,
                    is_favorite INTEGER,
                    media_type TEXT,
                    topic_source TEXT,
                    poi_name TEXT,
                    poi_city TEXT,
                    sticker_text TEXT,
                    effects TEXT,
                    mentions TEXT,
                    sources TEXT
                );
                CREATE TABLE post_hashtags (
                    post_id TEXT,
                    hashtag TEXT,
                    is_filler INTEGER,
                    PRIMARY KEY (post_id, hashtag)
                );
                CREATE TABLE post_topics (
                    post_id TEXT,
                    topic TEXT,
                    detail TEXT,
                    source TEXT,
                    PRIMARY KEY (post_id, topic)
                );
                CREATE TABLE creators (
                    unique_id TEXT PRIMARY KEY,
                    nickname TEXT,
                    verified INTEGER,
                    followers INTEGER,
                    liked_posts INTEGER,
                    favorite_posts INTEGER,
                    is_followed INTEGER,
                    first_liked_at TEXT,
                    last_liked_at TEXT
                );
                """
            )
            fts_enabled = False
            try:
                cur.execute(
                    "CREATE VIRTUAL TABLE posts_fts USING fts5("
                    "id UNINDEXED, desc, author_unique_id, sound_title, hashtags, "
                    "sticker_text, poi_name, suggested_words)"
                )
                fts_enabled = True
            except sqlite3.OperationalError:
                fts_enabled = False

            for post in posts:
                if not isinstance(post, Mapping):
                    continue
                row = csv_row(post, matcher.topics, matcher=matcher, post_overrides=post_overrides)
                pid = str(row["id"] or "")
                if not pid:
                    continue
                cur.execute(
                    "INSERT OR REPLACE INTO posts VALUES "
                    "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        pid,
                        row["url"],
                        row["likedAt"],
                        row["createTime"],
                        row["contentAgeDays"],
                        row["author"],
                        row["authorNickname"],
                        int(bool(row["verified"])) if row["verified"] is not None else None,
                        row["followers"],
                        row["desc"],
                        row["sound"],
                        row["soundAuthor"],
                        int(bool(row["originalSound"]))
                        if row["originalSound"] is not None
                        else None,
                        row["language"],
                        row["duration"],
                        row["plays"],
                        row["likes"],
                        row["comments"],
                        row["shares"],
                        row["saves"],
                        row["reposts"],
                        row["engagementRate"],
                        row["location"],
                        int(bool(row["isAd"])) if row["isAd"] is not None else None,
                        int(bool(row["isAigc"])) if row["isAigc"] is not None else None,
                        int(bool(row["isFavorite"])) if row["isFavorite"] is not None else None,
                        row["mediaType"],
                        row["topicSource"],
                        row["poiName"],
                        row["poiCity"],
                        row["stickerText"],
                        row["effects"],
                        row["mentions"],
                        row["sources"],
                    ),
                )
                for tag in hashtags_of(post):
                    lbl = matcher.label(tag)
                    is_filler = int(lbl is not None and lbl[0] == FILLER)
                    cur.execute(
                        "INSERT OR IGNORE INTO post_hashtags VALUES (?,?,?)",
                        (pid, tag, is_filler),
                    )
                ext_topics, ext_details, src = classify_post_extended(post, matcher, post_overrides)
                per_topic_details: dict[str, list[str]] = defaultdict(list)
                for tag in hashtags_of(post):
                    lbl = matcher.label(tag)
                    if (
                        lbl
                        and lbl[1]
                        and lbl[0] not in (FILLER, "People and Personal Accounts")
                        and lbl[1] not in per_topic_details[lbl[0]]
                    ):
                        per_topic_details[lbl[0]].append(lbl[1])
                for topic in ext_topics:
                    t_details = per_topic_details.get(topic)
                    if not t_details and len(ext_topics) == 1:
                        t_details = ext_details
                    cur.execute(
                        "INSERT OR IGNORE INTO post_topics VALUES (?,?,?,?)",
                        (pid, topic, "|".join(t_details or ()), src),
                    )
                if fts_enabled:
                    cur.execute(
                        "INSERT INTO posts_fts VALUES (?,?,?,?,?,?,?,?)",
                        (
                            pid,
                            row["desc"] or "",
                            row["author"] or "",
                            row["sound"] or "",
                            row["hashtags"],
                            row["stickerText"] or "",
                            row["poiName"] or "",
                            row["suggestedWords"] or "",
                        ),
                    )

            for c in creators_rows:
                cur.execute(
                    "INSERT OR REPLACE INTO creators VALUES (?,?,?,?,?,?,?,?,?)",
                    (
                        c["uniqueId"],
                        c["nickname"],
                        int(bool(c["verified"])),
                        c["followers"],
                        c["likedPosts"],
                        c["favoritePosts"],
                        int(bool(c["isFollowed"])) if c["isFollowed"] is not None else None,
                        c["firstLikedAt"],
                        c["lastLikedAt"],
                    ),
                )

            if export_activity:
                cur.executescript(
                    """
                    CREATE TABLE export_watches (watched_at TEXT, video_id TEXT, link TEXT);
                    CREATE TABLE export_searches (searched_at TEXT, query TEXT);
                    CREATE TABLE export_comments (commented_at TEXT, comment TEXT);
                    CREATE TABLE export_shares (
                        shared_at TEXT, method TEXT, shared_content TEXT, video_id TEXT, link TEXT
                    );
                    CREATE TABLE export_following (followed_at TEXT, user_name TEXT);
                    CREATE TABLE export_followers (followed_at TEXT, user_name TEXT);
                    """
                )
                cur.executemany(
                    "INSERT INTO export_watches VALUES (?,?,?)",
                    [
                        (
                            _safe_str(w.get("date")),
                            _safe_str(w.get("videoId")),
                            _safe_str(w.get("link")),
                        )
                        for w in _as_list(export_activity.get("watches"))
                        if isinstance(w, Mapping)
                    ],
                )
                cur.executemany(
                    "INSERT INTO export_searches VALUES (?,?)",
                    [
                        (_safe_str(s.get("date")), _safe_str(s.get("query")))
                        for s in _as_list(export_activity.get("searches"))
                        if isinstance(s, Mapping)
                    ],
                )
                cur.executemany(
                    "INSERT INTO export_comments VALUES (?,?)",
                    [
                        (_safe_str(c.get("date")), _safe_str(c.get("comment")))
                        for c in _as_list(export_activity.get("comments"))
                        if isinstance(c, Mapping)
                    ],
                )
                cur.executemany(
                    "INSERT INTO export_shares VALUES (?,?,?,?,?)",
                    [
                        (
                            _safe_str(s.get("date")),
                            _safe_str(s.get("method")),
                            _safe_str(s.get("sharedContent")),
                            _safe_str(s.get("videoId")),
                            _safe_str(s.get("link")),
                        )
                        for s in _as_list(export_activity.get("shares"))
                        if isinstance(s, Mapping)
                    ],
                )
                cur.executemany(
                    "INSERT INTO export_following VALUES (?,?)",
                    [
                        (_safe_str(f.get("date")), _safe_str(f.get("userName")))
                        for f in _as_list(export_activity.get("following"))
                        if isinstance(f, Mapping)
                    ],
                )
                cur.executemany(
                    "INSERT INTO export_followers VALUES (?,?)",
                    [
                        (_safe_str(f.get("date")), _safe_str(f.get("userName")))
                        for f in _as_list(export_activity.get("followers"))
                        if isinstance(f, Mapping)
                    ],
                )

            cur.executescript(
                """
                CREATE INDEX idx_posts_liked_at ON posts(liked_at);
                CREATE INDEX idx_posts_author ON posts(author_unique_id);
                CREATE INDEX idx_post_topics_post_id ON post_topics(post_id);
                CREATE INDEX idx_post_topics_topic ON post_topics(topic);
                CREATE INDEX idx_post_hashtags_tag ON post_hashtags(hashtag);
                """
            )
            conn.commit()
        finally:
            conn.close()
        for attempt in range(5):
            try:
                tmp.replace(path)
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.1 * (2**attempt))
        log.info(f"Wrote SQLite database to {path}")
    except PermissionError:
        tmp.unlink(missing_ok=True)
        log.warning(f"Couldn't update {path} because another program has it open")
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def neighbours(
    posts: list[dict[str, Any]],
    tags: set[str],
    topics: Mapping[str, Label],
    matcher: TopicMatcher | None = None,
) -> dict[str, list[str]]:
    """For each tag, the other tags most often on the same posts, leaving out filler."""
    active_matcher = matcher or TopicMatcher(topics)
    near: dict[str, Counter[str]] = defaultdict(Counter)
    for post in posts:
        if not isinstance(post, Mapping):
            continue
        on = hashtags_of(post)
        for tag in set(on) & tags:
            near[tag].update(
                t
                for t in on
                if t != tag and (active_matcher.label(t) or ("", ""))[0] != FILLER
            )
    return {tag: [t for t, _ in counter.most_common(8)] for tag, counter in near.items()}


def _neighbour_diversification(
    posts: list[dict[str, Any]], tags: set[str]
) -> dict[str, list[str]]:
    """Most common TikTok diversificationLabels seen on posts carrying each unknown tag."""
    div_near: dict[str, Counter[str]] = defaultdict(Counter)
    for post in posts:
        if not isinstance(post, Mapping):
            continue
        on = set(hashtags_of(post)) & tags
        if not on:
            continue
        labels = [
            s.strip()
            for s in _as_list(post.get("diversificationLabels"))
            if isinstance(s, str) and s.strip()
        ]
        for tag in on:
            div_near[tag].update(labels)
    return {tag: [lbl for lbl, _ in counter.most_common(3)] for tag, counter in div_near.items()}


def parse_labels(text: str, batch: list[str], allowed: set[str]) -> dict[str, Label]:
    """Read tag<TAB>topic<TAB>detail lines, keeping only asked-for tags with a known topic."""
    if not isinstance(text, str):
        return {}
    cleaned = THINK_BLOCK_RE.sub("", text)
    cleaned = UNCLOSED_THINK_RE.sub("", cleaned)
    batch_map = {tag.casefold(): tag for tag in batch}
    allowed_map = {topic.casefold(): topic for topic in allowed}
    allowed_map[FILLER.casefold()] = FILLER

    found: dict[str, Label] = {}
    for raw_line in cleaned.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("```"):
            continue
        if "\t" in line:
            parts = line.split("\t", 2)
        elif "|" in line:
            parts = [p.strip() for p in line.strip("|").split("|")][:3]
        else:
            continue
        if len(parts) < 2:
            continue
        raw_tag = parts[0].strip().lstrip("-*• ").lstrip("#").strip().casefold()
        canonical_tag = batch_map.get(raw_tag)
        if not canonical_tag:
            continue
        raw_topic = parts[1].strip().casefold()
        canonical_topic = allowed_map.get(raw_topic)
        if not canonical_topic:
            continue
        detail = parts[2].strip() if len(parts) >= 3 else ""
        found[canonical_tag] = (canonical_topic, "" if canonical_topic == FILLER else detail)
    return found


def _validate_topics_file_for_append(path: Path) -> tuple[list[str], str]:
    """Validate an existing topics CSV before appending, returning (header_cols, delimiter)."""
    raw = path.read_bytes()
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        raise ValueError(
            f"{path} is UTF-16 encoded. Save it as UTF-8 CSV before running --label."
        )
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ValueError(
            f"{path} is not valid UTF-8 (it may be saved as Windows ANSI/cp1252). "
            "Re-save it as UTF-8 CSV before running --label."
        ) from None
    first_line = text.splitlines()[0] if text.splitlines() else ""
    delimiter = _detect_delimiter(text)
    header = next(csv.reader([first_line], delimiter=delimiter), [])
    norm = [col.strip().lower() for col in header]
    if not {"tag", "topic"} <= set(norm):
        raise ValueError(
            f"{path} is missing a 'tag,topic,detail' header row. Fix it before running --label."
        )
    return header, delimiter


def append_topics(path: Path, labels: Mapping[str, Label]) -> None:
    """Safely append rows to a tag,topic,detail file preserving column order and delimiter."""
    if not labels:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    is_new = not path.exists() or path.stat().st_size == 0
    header = ["tag", "topic", "detail"]
    delimiter = ","
    needs_newline = False
    if not is_new:
        header, delimiter = _validate_topics_file_for_append(path)
        raw_bytes = path.read_bytes()
        needs_newline = bool(raw_bytes) and not raw_bytes.endswith(b"\n")

    col_by_norm = {col.strip().lower(): col for col in header}
    tag_col = col_by_norm["tag"]
    topic_col = col_by_norm["topic"]
    detail_col = col_by_norm.get("detail")

    for attempt in range(5):
        try:
            with path.open("a", encoding="utf-8-sig" if is_new else "utf-8", newline="") as file:
                if needs_newline:
                    file.write("\n")
                writer = csv.DictWriter(file, fieldnames=header, delimiter=delimiter)
                if is_new:
                    writer.writeheader()
                for tag, (topic, detail) in labels.items():
                    row = dict.fromkeys(header, "")
                    row[tag_col] = _norm_tag(tag)
                    row[topic_col] = topic
                    if detail_col is not None:
                        row[detail_col] = "" if topic == FILLER else detail
                    writer.writerow(row)
                file.flush()
                os.fsync(file.fileno())
            return
        except PermissionError:
            if attempt == 4:
                raise PermissionError(
                    f"Couldn't append to {path} because another program (such as Excel) "
                    "has it open."
                ) from None
            time.sleep(0.1 * (2**attempt))


def _parse_llm_retry_after(header_value: str | None) -> float | None:
    if not header_value:
        return None
    text = header_value.strip()
    try:
        return max(0.0, min(float(text), 120.0))
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return max(0.0, min((dt - datetime.now(UTC)).total_seconds(), 120.0))
    except (TypeError, ValueError, OverflowError):
        return None


def _llm_retry_wait(retry_state: RetryCallState) -> float:
    base = float(wait_exponential_jitter(initial=1, max=20)(retry_state))
    exc = retry_state.outcome.exception() if retry_state.outcome else None
    retry_after = exc.retry_after if isinstance(exc, _RetryableLLMError) else None
    return max(base, retry_after) if retry_after is not None else base


def _resolve_api_key(base_url: str) -> str | None:
    """Resolve LABEL_API_KEY, falling back to vendor env var ONLY on exact official HTTPS hosts."""
    if os.environ.get("LABEL_API_KEY"):
        return os.environ["LABEL_API_KEY"]
    parsed = urlparse(base_url)
    if parsed.scheme.lower() != "https":
        return None
    host = (parsed.hostname or "").lower()
    if host == "api.anthropic.com":
        return os.environ.get("ANTHROPIC_API_KEY")
    if host == "api.openai.com":
        return os.environ.get("OPENAI_API_KEY")
    return None


def ask_model(
    client: httpx.Client | None = None,
    *,
    retries: int = 1,
    usage_totals: dict[str, int] | None = None,
) -> Ask:
    """A function that sends one batch to a chat completions server and returns its text.

    It returns None when the server fails, so labelling stops and keeps what it has.
    """
    base = (os.environ.get("LABEL_BASE_URL") or DEFAULT_LABEL_BASE_URL).rstrip("/")
    model = os.environ.get("LABEL_MODEL") or DEFAULT_LABEL_MODEL
    key = _resolve_api_key(base)
    parsed_base = urlparse(base)
    scheme = parsed_base.scheme.lower()
    host = (parsed_base.hostname or "").lower()
    is_local = host in ("localhost", "127.0.0.1", "::1", "")
    if key and (not key.isascii() or any(ord(c) < 0x20 or ord(c) == 0x7F for c in key)):
        log.error(
            "The labelling API key contains non-ASCII or control characters; refusing to send it."
        )
        return lambda _system, _text: None
    if key and scheme == "http" and not is_local:
        log.error(
            f"Refusing to send LABEL_API_KEY over unencrypted http:// to {host}. Use https://."
        )
        return lambda _system, _text: None
    if not key and not is_local:
        log.warning(
            f"LABEL_API_KEY is not set for {base}; if the server requires auth, set LABEL_API_KEY."
        )
    # Local servers like Ollama take no key, so none is sent unless one is set.
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    # A small model on a laptop can take minutes over one batch.
    http = client or httpx.Client(timeout=600)
    log.info(f"Labelling with {model} at {base}")
    # Remember max_tokens fallback across batches so we don't pay a 400 on every batch.
    limit_param = "max_completion_tokens"

    def _send(system: str, text: str, param: str) -> httpx.Response:
        return http.post(
            f"{base}/chat/completions",
            headers=headers,
            json={
                "model": model,
                param: 8192,
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": text},
                ],
            },
        )

    def ask(system: str, text: str) -> str | None:
        nonlocal limit_param
        try:
            for attempt in Retrying(
                stop=stop_after_attempt(max(1, retries)),
                wait=_llm_retry_wait,
                retry=retry_if_exception_type((httpx.TransportError, _RetryableLLMError)),
                reraise=True,
            ):
                with attempt:
                    response = _send(system, text, limit_param)
                    body_low = response.text.lower()
                    if (
                        response.status_code in (400, 422)
                        and limit_param == "max_completion_tokens"
                        and (
                            "max_completion_tokens" in body_low
                            or "extra inputs" in body_low
                            or "unknown parameter" in body_low
                        )
                    ):
                        limit_param = "max_tokens"
                        response = _send(system, text, limit_param)
                    if (
                        response.status_code in RETRYABLE_LLM_STATUSES
                        or response.status_code >= 500
                    ):
                        retry_after = _parse_llm_retry_after(response.headers.get("Retry-After"))
                        raise _RetryableLLMError(
                            f"HTTP {response.status_code}: {response.text[:200]}",
                            retry_after=retry_after,
                        )
                    response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, Mapping):
                raise TypeError(f"Expected JSON object, got {type(payload).__name__}")
            if usage_totals is not None and isinstance(payload.get("usage"), Mapping):
                usage = payload["usage"]
                usage_totals["prompt_tokens"] = usage_totals.get("prompt_tokens", 0) + int(
                    usage.get("prompt_tokens") or 0
                )
                usage_totals["completion_tokens"] = usage_totals.get("completion_tokens", 0) + int(
                    usage.get("completion_tokens") or 0
                )
            content = payload["choices"][0]["message"]["content"]
            if content is None:
                return ""
            if isinstance(content, list):
                return "".join(
                    part.get("text", "")
                    for part in content
                    if isinstance(part, Mapping) and isinstance(part.get("text"), str)
                )
            if not isinstance(content, str):
                raise TypeError(f"Expected string message content, got {type(content).__name__}")
            return content
        except httpx.HTTPStatusError as error:
            status, body = error.response.status_code, error.response.text[:300]
            log.error(f"{base} answered {status} ({body}), so labelling stopped")
        except (_RetryableLLMError, httpx.HTTPError) as error:
            log.error(f"Couldn't reach {base} ({type(error).__name__}), so labelling stopped")
        except (ValueError, LookupError, TypeError) as error:
            log.error(
                f"{base} didn't answer like a chat completions server ({type(error).__name__})"
            )
        return None

    return ask


def label_unknown(
    unknown: Counter,
    posts: list[dict[str, Any]],
    topics: Mapping[str, Label],
    path: Path,
    ask: Ask,
    *,
    min_posts: int = 1,
    max_tags: int | None = None,
    batch_size: int = LABEL_BATCH,
    dry_run: bool = False,
) -> dict[str, Label]:
    """Have the model label the unknown tags, most used first, saving each batch to path."""
    allowed = {topic for topic, _ in topics.values()} - {FILLER}
    if not allowed:
        log.warning("No non-FILLER topics in table; skipping --label")
        return {}
    if path.exists() and path.stat().st_size > 0 and not dry_run:
        _validate_topics_file_for_append(path)
    tags = [tag for tag, n in unknown.most_common() if n >= min_posts]
    if max_tags is not None:
        tags = tags[:max_tags]
    if not tags:
        log.info("No unknown tags match the labelling filters")
        return {}

    system = LABEL_PROMPT + "\n".join(sorted(allowed))
    batches = (len(tags) + batch_size - 1) // batch_size
    if dry_run:
        est_input = batches * (len(system) // 4 + batch_size * 18)
        est_output = len(tags) * 14
        log.info(
            f"[dry-run] Would label {len(tags)} tags in {batches} batch(es) "
            f"(~{est_input:,} input tokens, ~{est_output:,} output tokens)."
        )
        return {}

    matcher = TopicMatcher(topics)
    near = neighbours(posts, set(tags), topics, matcher=matcher)
    div_near = _neighbour_diversification(posts, set(tags))
    log.info(f"Asking about {len(tags)} tags the topic table doesn't know ({batches} batch(es))")

    found: dict[str, Label] = {}
    dropped_total = 0
    empty_streak = 0
    with tqdm(total=len(tags), desc="Labelling", unit="tag") as bar:
        for start in range(0, len(tags), batch_size):
            batch = tags[start : start + batch_size]
            line_by_tag: dict[str, str] = {}
            for tag in batch:
                co = near.get(tag, [])
                cats = div_near.get(tag, [])
                if co:
                    ctx = " ".join(co)
                elif cats:
                    ctx = f"(categories: {', '.join(cats)})"
                else:
                    ctx = "nothing"
                line_by_tag[tag] = f"{tag}\tseen with: {ctx}"
            text = ask(system, "\n".join(line_by_tag[t] for t in batch))
            if text is None:
                break
            labels = parse_labels(text, batch, allowed)
            if not labels:
                empty_streak += 1
                if empty_streak >= 2:
                    log.error(
                        "Two consecutive labelling batches returned no usable labels; stopping."
                    )
                    break
            else:
                empty_streak = 0
            missing = [t for t in batch if t not in labels]
            if missing and len(missing) <= 20 and len(labels) > 0:
                retry_text = ask(system, "\n".join(line_by_tag[t] for t in missing))
                if retry_text is not None:
                    labels.update(parse_labels(retry_text, missing, allowed))
            dropped_total += len(batch) - len(labels)
            if labels:
                append_topics(path, labels)
                found.update(labels)
            bar.update(len(batch))
            bar.set_postfix(labelled=len(found), dropped=dropped_total, refresh=False)

    log.info(
        f"Labelled {len(found)} of {len(tags)} tags ({dropped_total} dropped); saved to {path}"
    )
    return found


def load_post_overrides(path: Path) -> dict[str, Label]:
    """Load cached LLM post-level topic overrides from my_post_topics.json."""
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        log.warning(f"Ignoring unreadable post topic cache {path} ({exc})")
        return {}
    if not isinstance(data, Mapping):
        return {}
    out: dict[str, Label] = {}
    for pid, val in data.items():
        if isinstance(val, list) and len(val) >= 1 and isinstance(val[0], str):
            detail = str(val[1]) if len(val) >= 2 and val[1] else ""
            out[str(pid)] = (val[0], "" if val[0] == FILLER else detail)
    return out


def label_unclassified_posts(
    posts: list[dict[str, Any]],
    matcher: TopicMatcher,
    cache_path: Path,
    ask: Ask,
    *,
    max_posts: int | None = None,
    dry_run: bool = False,
) -> dict[str, Label]:
    """Opt-in LLM classification for posts with no hashtag/diversification/caption topic."""
    # If an existing cache is corrupt or non-object JSON, preserve it as .bak before overwriting.
    if cache_path.exists():
        needs_backup = False
        try:
            loaded_existing = json.loads(cache_path.read_text(encoding="utf-8-sig"))
            if not isinstance(loaded_existing, Mapping):
                needs_backup = True
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            needs_backup = True
        if needs_backup:
            backup = cache_path.with_suffix(cache_path.suffix + ".bak")
            try:
                cache_path.replace(backup)
                log.warning(f"Backed up corrupt post cache to {backup}")
            except OSError:
                pass

    overrides = load_post_overrides(cache_path)
    targets: list[dict[str, Any]] = []
    for post in posts:
        if not isinstance(post, Mapping):
            continue
        pid = str(post.get("id") or "")
        if not pid or pid in overrides:
            continue
        _, _, source = classify_post_extended(post, matcher, overrides)
        if source in ("none", "unlabelled"):
            targets.append(post)
    if max_posts is not None:
        targets = targets[:max_posts]
    if not targets:
        return overrides

    log.info(
        f"--label-posts sends captions, sound titles, and suggested words for {len(targets)} "
        "unclassified post(s) to the configured chat completions server."
    )
    if dry_run:
        log.info(f"[dry-run] Would classify {len(targets)} unclassified post(s).")
        return overrides

    allowed = matcher.allowed_topics
    system = POST_LABEL_PROMPT + "\n".join(sorted(allowed))
    added = 0
    empty_streak = 0
    with tqdm(total=len(targets), desc="Labelling posts", unit="post") as bar:
        for start in range(0, len(targets), POST_LABEL_BATCH):
            batch = targets[start : start + POST_LABEL_BATCH]
            ids = [str(p["id"]) for p in batch]
            line_by_id: dict[str, str] = {}
            for p in batch:
                desc = (_safe_str(p.get("desc")) or "").replace("\t", " ").replace("\n", " ")[:180]
                music = p.get("music")
                sound = (
                    (_safe_str(music.get("title")) or "").replace("\t", " ")[:60]
                    if isinstance(music, Mapping)
                    else ""
                )
                sugg = ", ".join(
                    s for s in _as_list(p.get("suggestedWords"))[:5] if isinstance(s, str)
                )
                line_by_id[str(p["id"])] = (
                    f"{p['id']}\tdesc: {desc} | sound: {sound} | words: {sugg}"
                )
            text = ask(system, "\n".join(line_by_id[pid] for pid in ids))
            if text is None:
                break
            parsed = parse_labels(text, ids, allowed)
            if not parsed:
                empty_streak += 1
                if empty_streak >= 2:
                    log.error(
                        "Two consecutive post-labelling batches returned no usable labels; "
                        "stopping."
                    )
                    break
            else:
                empty_streak = 0
            missing = [pid for pid in ids if pid not in parsed]
            if missing and len(missing) <= 10 and parsed:
                retry_text = ask(system, "\n".join(line_by_id[pid] for pid in missing))
                if retry_text is not None:
                    parsed.update(parse_labels(retry_text, missing, allowed))
            if parsed:
                overrides.update(parsed)
                added += len(parsed)
                _atomic_write_json(
                    cache_path, {k: [v[0], v[1]] for k, v in overrides.items()}, indent=2
                )
            bar.update(len(batch))
            bar.set_postfix(labelled=added, refresh=False)
    if added:
        log.info(f"Classified {added} hashtag-less post(s) and saved cache to {cache_path}")
    return overrides


def _load_export_activity_file(path: Path) -> dict[str, Any]:
    """Read zero-network activity from user_data_tiktok.json or TikTok_Data_*.zip."""
    from tiktok_post_scraper import _read_export_json, extract_export_activity

    data = _read_export_json(path)
    return extract_export_activity(data)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--input", default=str(DEFAULT_INPUT), help="the scraped post_data.json")
    parser.add_argument(
        "--output-dir", default=str(DEFAULT_OUTPUT_DIR), help="where the count tables go"
    )
    parser.add_argument(
        "--export",
        help="optional TikTok data export (JSON or ZIP) for watch/search/comment/social analytics",
    )
    parser.add_argument(
        "--export-only",
        action="store_true",
        help="analyze only --export without requiring post_data.json",
    )
    parser.add_argument(
        "--topics",
        nargs="+",
        help="tag,topic,detail tables, later ones winning "
        f"(default: {TOPICS_FILE.name}, then {MY_TOPICS_FILE.name} if it exists)",
    )
    parser.add_argument(
        "--label",
        action="store_true",
        help=f"have a model label the tags the table doesn't know, saving them to "
        f"{MY_TOPICS_FILE.name}. LABEL_BASE_URL and LABEL_MODEL pick any chat completions "
        f"server and model (default {DEFAULT_LABEL_MODEL}), and LABEL_API_KEY is its key",
    )
    parser.add_argument(
        "--label-posts",
        action="store_true",
        help="also send captions of still-unclassified posts to the labelling model (opt-in)",
    )
    parser.add_argument(
        "--label-output",
        help=f"where --label writes newly labelled tags (default: {MY_TOPICS_FILE.name})",
    )
    parser.add_argument(
        "--min-posts",
        type=_positive_int,
        default=1,
        help="only label unknown tags appearing on at least N posts (default %(default)s)",
    )
    parser.add_argument(
        "--max-tags",
        type=_positive_int,
        default=None,
        help="maximum number of unknown tags to send to --label",
    )
    parser.add_argument(
        "--max-posts",
        type=_positive_int,
        default=None,
        help="maximum number of unclassified posts to send to --label-posts",
    )
    parser.add_argument(
        "--batch-size",
        type=_positive_int,
        default=LABEL_BATCH,
        help="tags per --label API request (default %(default)s)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="show estimated --label batches and token counts without calling the API",
    )
    parser.add_argument(
        "--tz",
        default="UTC",
        help="timezone for charts: IANA name (America/Toronto), 'local', or offset (UTC-5)",
    )
    parser.add_argument(
        "--excel-safe",
        action="store_true",
        help="prefix leading =,+,-,@,\\t,\\r,\\n values in generated CSVs with an apostrophe",
    )
    parser.add_argument(
        "--sqlite",
        action="store_true",
        help="also write a normalized SQLite database (activity.db) with full-text search",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    if args.topics:
        paths = [Path(p) for p in args.topics]
    else:
        paths = [TOPICS_FILE] + ([MY_TOPICS_FILE] if MY_TOPICS_FILE.exists() else [])
    if args.label_output:
        label_out_path = Path(args.label_output)
        if label_out_path.exists() and label_out_path not in paths:
            paths.append(label_out_path)
    try:
        topics = load_topics(*paths)
    except FileNotFoundError as error:
        log.error(f"Couldn't find the topic table at {error.filename}.")
        sys.exit(1)
    except (OSError, UnicodeDecodeError) as error:
        log.error(f"Couldn't read topic table ({error}).")
        sys.exit(1)

    export_activity: dict[str, Any] | None = None
    if args.export:
        try:
            export_activity = _load_export_activity_file(Path(args.export))
        except Exception as error:
            log.error(str(error))
            sys.exit(1)

    posts: list[dict[str, Any]] = []
    unavailable: list[dict[str, Any]] = []
    if args.export_only:
        if export_activity is None:
            log.error("--export-only requires --export PATH (user_data_tiktok.json or .zip).")
            sys.exit(1)
    else:
        input_path = Path(args.input)
        try:
            raw_posts = json.loads(input_path.read_text(encoding="utf-8-sig"))
        except FileNotFoundError:
            log.error(f"Couldn't find {args.input}. Run tiktok_post_scraper.py first.")
            sys.exit(1)
        except (json.JSONDecodeError, UnicodeDecodeError, OSError) as error:
            log.error(f"Couldn't read {args.input} ({error}).")
            sys.exit(1)
        if not isinstance(raw_posts, list):
            if isinstance(raw_posts, dict) and any(
                k in raw_posts for k in ("Activity", "Your Activity", "Likes and Favorites")
            ):
                log.error(
                    f"{args.input} looks like a raw TikTok data export, not post_data.json. "
                    "Pass it with --export --export-only, or run tiktok_post_scraper.py first."
                )
            else:
                log.error(f"Expected a JSON list of posts in {args.input}.")
            sys.exit(1)
        posts = _dedupe_posts(raw_posts)
        if not posts:
            log.warning(f"{args.input} has 0 posts.")

        unavail_path = input_path.with_name("unavailable.json")
        if unavail_path.exists():
            try:
                loaded_unavail = json.loads(unavail_path.read_text(encoding="utf-8-sig"))
                if isinstance(loaded_unavail, list):
                    unavailable = [x for x in loaded_unavail if isinstance(x, dict)]
            except (json.JSONDecodeError, UnicodeDecodeError, OSError):
                pass

    matcher = TopicMatcher(topics)
    post_overrides = load_post_overrides(MY_POST_TOPICS_FILE) if posts else {}
    counts = count_frequencies(posts, topics, matcher=matcher, post_overrides=post_overrides)

    has_unclassified_posts = False
    if args.label_posts and posts:
        for p in posts:
            pid = str(p.get("id") or "")
            if pid and pid not in post_overrides:
                _, _, src = classify_post_extended(p, matcher, post_overrides)
                if src in ("none", "unlabelled"):
                    has_unclassified_posts = True
                    break

    need_tag_label = bool(args.label and counts["unlabelled"])
    try:
        if need_tag_label or has_unclassified_posts:
            usage_totals: dict[str, int] = {}
            label_dest = Path(args.label_output) if args.label_output else MY_TOPICS_FILE
            with httpx.Client(timeout=600) as http_client:
                ask = (
                    (lambda _s, _t: None)
                    if args.dry_run
                    else ask_model(http_client, retries=3, usage_totals=usage_totals)
                )
                if need_tag_label:
                    found = label_unknown(
                        counts["unlabelled"],
                        posts,
                        topics,
                        label_dest,
                        ask,
                        min_posts=max(1, args.min_posts),
                        max_tags=args.max_tags,
                        batch_size=max(1, args.batch_size),
                        dry_run=args.dry_run,
                    )
                    if found:
                        topics.update(found)
                        matcher = TopicMatcher(topics)
                        counts = count_frequencies(
                            posts, topics, matcher=matcher, post_overrides=post_overrides
                        )
                if has_unclassified_posts:
                    post_overrides = label_unclassified_posts(
                        posts,
                        matcher,
                        MY_POST_TOPICS_FILE,
                        ask,
                        max_posts=args.max_posts,
                        dry_run=args.dry_run,
                    )
                    counts = count_frequencies(
                        posts, topics, matcher=matcher, post_overrides=post_overrides
                    )
            if usage_totals:
                log.info(
                    f"Labelling token usage: {usage_totals.get('prompt_tokens', 0):,} prompt, "
                    f"{usage_totals.get('completion_tokens', 0):,} completion"
                )
    except (ValueError, PermissionError) as error:
        log.error(str(error))
        sys.exit(1)
    except KeyboardInterrupt:
        log.warning("Labelling interrupted; keeping any batches already saved.")
        sys.exit(130)

    output_dir = Path(args.output_dir)
    if args.export_only:
        # Remove stale scraped outputs from an earlier run in the same directory.
        stale_csvs = ("posts.csv", "creators.csv", "topics_summary.csv", "unlabelled_tags.csv")
        for stale_name in stale_csvs:
            stale = output_dir / stale_name
            if stale.exists():
                with contextlib.suppress(OSError):
                    stale.unlink(missing_ok=True)
        for stale_dir, pattern in (
            (output_dir / "json_output_directory", "*.json"),
            (output_dir / "output_directory", "*.txt"),
        ):
            if stale_dir.is_dir():
                for stale_file in stale_dir.glob(pattern):
                    with contextlib.suppress(OSError):
                        stale_file.unlink(missing_ok=True)
    if posts:
        write_tables(counts, output_dir)
        try:
            write_csv(
                posts,
                output_dir / "posts.csv",
                topics,
                matcher=matcher,
                post_overrides=post_overrides,
                excel_safe=args.excel_safe,
            )
        except PermissionError as error:
            log.error(str(error))
            sys.exit(1)
        write_unlabelled(
            counts["unlabelled"], output_dir / "unlabelled_tags.csv", excel_safe=args.excel_safe
        )

    summary, creators_rows, topics_rows = compute_analytics(
        posts,
        counts,
        matcher,
        tz_name=args.tz,
        post_overrides=post_overrides,
        unavailable=unavailable,
        export_activity=export_activity,
    )
    _atomic_write_json(output_dir / "analytics_summary.json", summary, indent=2)
    if creators_rows:
        _write_dict_csv(
            creators_rows,
            list(creators_rows[0]),
            output_dir / "creators.csv",
            excel_safe=args.excel_safe,
        )
    if topics_rows:
        _write_dict_csv(
            topics_rows,
            list(topics_rows[0]),
            output_dir / "topics_summary.csv",
            excel_safe=args.excel_safe,
        )
    if args.sqlite:
        write_sqlite(
            posts,
            creators_rows,
            matcher,
            output_dir / "activity.db",
            post_overrides=post_overrides,
            export_activity=export_activity,
        )

    if posts:
        log.info(f"Counted {len(posts)} posts into {output_dir}, with one row each in posts.csv")
    else:
        log.info(f"Wrote export-only analytics into {output_dir}")


if __name__ == "__main__":
    for _stream in (sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            _stream.reconfigure(encoding="utf-8", errors="replace")
    main()

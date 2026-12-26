"""Scrape the post data behind every video you liked on TikTok.

Your data export only lists liked videos as links, so this fetches each post page
and pulls out the JSON that TikTok embeds in it. Everything goes into
scraper_data/scraper_output/post_data.json, with the deleted and private posts in
unavailable.json next to it, and a second run skips the posts in either.

    python tiktok_post_scraper.py --cookies cookies.txt
    python tiktok_post_scraper.py --cookies cookies.txt --limit 200
    python tiktok_post_scraper.py --input TikTok_Data.zip --source likes,favorites
    python tiktok_post_scraper.py --url "https://www.tiktok.com/@user/video/123"
    python tiktok_post_scraper.py --parse-html saved_page.html
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import math
import os
import random
import re
import sys
import time
import urllib.parse
import zipfile
import zlib
from collections import Counter, deque
from collections.abc import Container, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from http.cookiejar import Cookie, CookieJar
from pathlib import Path
from typing import Any

import httpx
from loguru import logger as log
from parsel import Selector
from tenacity import (
    AsyncRetrying,
    RetryCallState,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential_jitter,
)
from tqdm import tqdm

DEFAULT_INPUT = "user_data_tiktok.json"
DEFAULT_OUTPUT_DIR = Path("scraper_data/scraper_output")
UNAVAILABLE_NAME = "unavailable.json"
FAILED_NAME = "failed.json"
# TikTok finds a post by its ID alone and redirects to the real @username (works for photos too).
POST_URL = "https://www.tiktok.com/@i/video/{video_id}"
# Measured in November 2026 with cookies. One post a second in a row went through
# 100 times without a challenge, two at once got about 130 posts in before a block,
# and 5 at once got blocked after about 20.
DEFAULT_BATCH_SIZE = 1
DEFAULT_BATCH_DELAY = 1.0
DEFAULT_JITTER = 0.25
DEFAULT_TIMEOUT = 25.0
# The blocks lifted by themselves after 35 to 100 seconds, and got longer each time.
COOLDOWN = 60.0
MAX_COOLDOWN = 480.0
MAX_CHALLENGES_PER_URL = 3
MAX_CONSECUTIVE_FAILED_BATCHES = 5
DEFAULT_RETRIES = 3
# Rewriting the whole file after every batch gets slow once it holds a few thousand posts.
CHECKPOINT_EVERY = 10
RETRY_WAIT = wait_exponential_jitter(initial=1, max=30)
RETRYABLE_STATUSES = frozenset({403, 429, 500, 502, 503, 504})
MAX_EXPORT_JSON_BYTES = 1024 * 1024 * 1024  # 1 GiB safety cap

# A browser version from years ago is probably one more reason for the WAF to
# challenge a request, so this should stay somewhere near current Chrome.
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/153.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Upgrade-Insecure-Requests": "1",
}

# Markers from TikTok's "Please wait..." WAF and captcha pages. They come back as
# 200 with no post in them, which would otherwise look just like a markup change.
CHALLENGE_MARKERS = (
    "_wafchallengeid",
    "SlardarWAF",
    "waf-aiso",
    "secsdk-captcha",
    "captcha-verify",
    "verifycenter",
    "verify_bar",
)

TIKTOK_COOKIE_DOMAINS = ("tiktok.com", "tiktokv.com", "tiktokcdn.com")
# Cookies that prove a logged-in session vs passive guest cookies (ttwid, msToken).
LOGIN_COOKIE_NAMES = frozenset({"sessionid", "sid_tt", "sessionid_ss"})
AUTH_COOKIE_NAMES = LOGIN_COOKIE_NAMES | frozenset({"ttwid", "msToken"})

_POST_ID_RE = re.compile(r"(?:/(?:video|photo)/|/v/|/embed/v[23]/)(\d+)(?=\.html|[/?#]|$)")
_ISO_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_URL_CREDS_RE = re.compile(r"(https?://)[^/\s@]+@")
_VALID_SOURCES = ("likes", "favorites", "watch", "shares", "reposts")


class InputError(Exception):
    """Something wrong with the export or cookies the user passed in, worded for them."""


class RateLimitedError(Exception):
    """TikTok answered with a throttle or transient server error worth retrying."""

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class UnavailableError(ValueError):
    """The page loaded but has a status code where the post would be, as when it's deleted."""

    def __init__(self, status: object) -> None:
        super().__init__(f"The page has no post in it (statusCode {status})")
        self.status = status


@dataclass
class ExportTarget:
    """One video ID collected from one or more sections of a TikTok data export."""

    video_id: str
    sources: list[str] = field(default_factory=list)
    timestamps: dict[str, str] = field(default_factory=dict)

    @property
    def sort_date(self) -> str:
        return max(self.timestamps.values(), default="")


@dataclass
class ExportBundle:
    """All post targets and zero-network activity extracted from a TikTok export."""

    targets: dict[str, ExportTarget]
    likes: dict[str, str]
    favorites: set[str] | None
    activity: dict[str, Any]


@dataclass
class CookieReport:
    """Non-secret diagnostic summary of loaded cookies for warnings and --doctor."""

    total: int
    source_kind: str
    auth_present: list[str]
    login_present: list[str]
    auth_expired: list[str]
    skipped_other_domains: int


def is_challenge_page(html: str) -> bool:
    """Return True when html is a TikTok WAF/captcha interstitial rather than a post page."""
    if "__UNIVERSAL_DATA_FOR_REHYDRATION__" in html and (
        "webapp.video-detail" in html or "webapp.reflow.video.detail" in html
    ):
        return False
    return any(marker in html for marker in CHALLENGE_MARKERS)


def video_id_from_url(url: object) -> str:
    """Extract the numeric TikTok post ID from a video, photo, mobile, or embed URL."""
    if not isinstance(url, str):
        return ""
    match = _POST_ID_RE.search(url.strip())
    return match.group(1) if match else ""


def _is_tiktok_domain(domain: str) -> bool:
    clean = domain.strip().lower().lstrip(".")
    return any(clean == base or clean.endswith(f".{base}") for base in TIKTOK_COOKIE_DOMAINS)


def _has_control_chars(text: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in text)


def parse_cookie_header(header: str) -> dict[str, str]:
    """Split a ``name=value; name2=value2`` Cookie header, with or without ``Cookie:`` in front."""
    if not isinstance(header, str):
        raise InputError("Expected a string Cookie header.")
    cleaned = header.lstrip("\ufeff").strip()
    if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in ("'", '"'):
        cleaned = cleaned[1:-1].strip()
    cleaned = re.sub(r"^\s*cookie:\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = cleaned.replace("\r", "").replace("\n", "")
    cookies: dict[str, str] = {}
    for part in cleaned.split(";"):
        name, sep, value = part.partition("=")
        name = name.strip()
        val = value.strip()
        if sep and name:
            if _has_control_chars(name) or _has_control_chars(val):
                raise InputError(
                    "The Cookie header contains invalid control characters. Copy it cleanly."
                )
            cookies[name] = val
    return cookies


def _looks_like_netscape_cookies(text: str) -> bool:
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith(("# Netscape", "# HTTP Cookie File")):
            return True
        if line.startswith("#") and not line.lower().startswith("#httponly_"):
            continue
        return len(line.split("\t")) >= 7
    return False


def _parse_netscape_cookies(text: str) -> tuple[httpx.Cookies, CookieReport]:
    """Parse a Netscape cookies.txt resiliently (BOM, #HttpOnly_ casing, lax domain dot)."""
    jar = CookieJar()
    now = time.time()
    auth_present: set[str] = set()
    login_present: set[str] = set()
    auth_expired: set[str] = set()
    skipped_other = 0
    total = 0

    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.lower().startswith("#httponly_"):
            line = line[10:]
        elif line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) < 7:
            continue
        domain, flag, path, secure_str, expires_str, name, value = parts[:7]
        domain = domain.strip()
        name = name.strip()
        value = value.replace("\r", "").replace("\n", "")
        if not domain or not name:
            continue
        if not _is_tiktok_domain(domain):
            skipped_other += 1
            continue
        if not (name.isascii() and value.isascii()):
            raise InputError(
                f"Cookie {name!r} has non-ASCII characters (the file may be truncated or corrupt)."
            )
        if _has_control_chars(name) or _has_control_chars(value):
            raise InputError(
                f"Cookie {name!r} contains invalid control characters (the file may be corrupt)."
            )

        expires: int | None = None
        if expires_str.strip():
            try:
                exp_float = float(expires_str.strip())
                if math.isfinite(exp_float):
                    exp_val = int(exp_float)
                    # In Netscape format, 0 means a session cookie, not an expired one.
                    if exp_val > 0:
                        expires = exp_val
            except (ValueError, OverflowError):
                expires = None

        if name in AUTH_COOKIE_NAMES:
            auth_present.add(name)
            if name in LOGIN_COOKIE_NAMES:
                login_present.add(name)
            if expires is not None and expires < now:
                auth_expired.add(name)

        dot_domain = domain if domain.startswith(".") else f".{domain}"
        domain_specified = flag.strip().upper() == "TRUE" or domain.startswith(".")
        cookie = Cookie(
            version=0,
            name=name,
            value=value,
            port=None,
            port_specified=False,
            domain=dot_domain if domain_specified else domain,
            domain_specified=domain_specified,
            domain_initial_dot=domain_specified,
            path=path or "/",
            path_specified=True,
            secure=secure_str.strip().upper() == "TRUE",
            expires=expires,
            discard=expires is None,
            comment=None,
            comment_url=None,
            rest={},
        )
        jar.set_cookie(cookie)
        total += 1

    report = CookieReport(
        total=total,
        source_kind="netscape",
        auth_present=sorted(auth_present),
        login_present=sorted(login_present),
        auth_expired=sorted(auth_expired),
        skipped_other_domains=skipped_other,
    )
    return httpx.Cookies(jar), report


def _looks_like_missing_file_path(value: str) -> bool:
    stripped = value.strip()
    if not stripped or ";" in stripped or "=" in stripped:
        return False
    lower = stripped.lower()
    if lower.endswith((".txt", ".cookies", ".json", ".jar")):
        return True
    return "/" in stripped or "\\" in stripped


def _decode_text_bytes(raw: bytes, label: str) -> str:
    try:
        if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
            return raw.decode("utf-16")
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise InputError(f"Couldn't read {label} as UTF-8/UTF-16 text ({exc}).") from None


def _read_text_auto(path: Path) -> str:
    return _decode_text_bytes(path.read_bytes(), str(path))


def load_cookies_with_report(
    source: str | None,
) -> tuple[httpx.Cookies | None, CookieReport | None]:
    """Load cookies and return a non-secret diagnostic report alongside them."""
    if source is not None and not isinstance(source, str):
        raise InputError("Expected a cookie file path or Cookie header string.")
    where = "--cookies" if source else "TIKTOK_COOKIE"
    source = source or os.environ.get("TIKTOK_COOKIE")
    if not source:
        return None, None

    expanded = os.path.expanduser(source)  # noqa: PTH111, as source may be a 3 KB header
    # Path.exists raises "File name too long" for a real 3 KB header on Linux with
    # Python 3.12, where os.path.isfile just says no.
    if os.path.isfile(expanded):  # noqa: PTH113
        text = _read_text_auto(Path(expanded))
        stripped = text.lstrip()
        if stripped.startswith(("{", "[")):
            raise InputError(
                f"{source} looks like JSON, not a Cookie header or Netscape cookies.txt."
            )
        if _looks_like_netscape_cookies(text):
            cookies, report = _parse_netscape_cookies(text)
            if report.total == 0:
                raise InputError(
                    f"Couldn't find any TikTok cookies in {source}. "
                    "Make sure you exported cookies while logged into tiktok.com."
                )
            log.info(f"Loaded {report.total} cookies from {source}")
            if report.auth_expired:
                log.warning(
                    f"Expired TikTok cookies in {source}: {', '.join(report.auth_expired)}. "
                    "Export fresh cookies if TikTok challenges requests."
                )
            return cookies, report
        header = text
        source_kind = "header_file"
    else:
        if os.path.isdir(expanded):  # noqa: PTH112
            raise InputError(f"{source} is a folder, not a cookie file.")
        if _looks_like_missing_file_path(source):
            # Never echo source here in case it is a fragment of a session token.
            raise InputError(
                f"What's in {where} isn't an existing file and doesn't look like a Cookie header "
                "either. Pass an existing file, a cookies.txt, or a Cookie header."
            )
        header = source
        source_kind = "header"

    stripped_hdr = header.lstrip("\ufeff").strip()
    if stripped_hdr.startswith(("{", "[")):
        raise InputError(
            f"What's in {where} looks like JSON, not a Cookie header or Netscape cookies.txt."
        )
    if not stripped_hdr.isascii():
        raise InputError(
            f"The Cookie header in {where} contains non-ASCII characters (it looks truncated, "
            "for example with an ellipsis). Copy the full Cookie header value."
        )

    parsed = parse_cookie_header(stripped_hdr)
    jar = CookieJar()
    for name, value in parsed.items():
        # Scoped to HTTPS TikTok hosts so plain HTTP or redirects cannot leak session cookies.
        jar.set_cookie(
            Cookie(
                version=0,
                name=name,
                value=value,
                port=None,
                port_specified=False,
                domain=".tiktok.com",
                domain_specified=True,
                domain_initial_dot=True,
                path="/",
                path_specified=True,
                secure=True,
                expires=None,
                discard=True,
                comment=None,
                comment_url=None,
                rest={},
            )
        )
    cookies = httpx.Cookies(jar)
    if not parsed:
        # Not echoed back, since it could be half a session token.
        raise InputError(
            f"What's in {where} isn't a file and doesn't look like a Cookie header either. "
            "Pass the header itself, a file with it in, or a cookies.txt."
        )
    report = CookieReport(
        total=len(parsed),
        source_kind=source_kind,
        auth_present=sorted(set(parsed) & AUTH_COOKIE_NAMES),
        login_present=sorted(set(parsed) & LOGIN_COOKIE_NAMES),
        auth_expired=[],
        skipped_other_domains=0,
    )
    log.info(f"Loaded {len(cookies.jar)} cookies")
    return cookies, report


def load_cookies(source: str | None) -> httpx.Cookies | None:
    """Load a Cookie header, a file holding one, or a Netscape cookies.txt."""
    cookies, _ = load_cookies_with_report(source)
    return cookies


def validate_proxy_url(proxy: str | None) -> str | None:
    """Validate proxy URL syntax without ever echoing embedded credentials."""
    if proxy is None or proxy == "":
        return None
    if not isinstance(proxy, str):
        raise InputError("Proxy URL must be a string.")
    cleaned = proxy.strip()
    if not cleaned:
        return None
    if not cleaned.lower().startswith(("http://", "https://")):
        raise InputError(
            "Proxy URL must start with http:// or https:// (for example http://host:8080)."
        )
    if _has_control_chars(cleaned):
        raise InputError("Proxy URL contains invalid control characters.")
    try:
        parsed = urllib.parse.urlsplit(cleaned)
        _ = parsed.port  # validates numeric port without exposing credentials
        url_obj = httpx.URL(cleaned)
    except (ValueError, httpx.InvalidURL):
        raise InputError(
            "Invalid proxy URL. Check the host and port, and percent-encode special characters "
            "like '#' ('%23') or '@' ('%40') in credentials."
        ) from None
    if parsed.fragment or not parsed.hostname or not url_obj.host:
        raise InputError(
            "Proxy URL must include a hostname and no '#' fragment "
            "(encode '#' in passwords as '%23')."
        )
    return cleaned


def build_client(
    cookies: httpx.Cookies | None = None,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    proxy: str | None = None,
    max_connections: int = 10,
) -> httpx.AsyncClient:
    # httpx fills in Accept-Encoding with only what it can decode. Asking for br
    # without the brotli package gets back bytes that parse as an empty page.
    limits = httpx.Limits(
        max_connections=max(max_connections, 4),
        max_keepalive_connections=max(max_connections, 4),
    )
    timeout_cfg = httpx.Timeout(connect=min(10.0, timeout), read=timeout, write=10.0, pool=10.0)
    kwargs: dict[str, Any] = {
        "http2": True,
        "headers": dict(HEADERS),
        "cookies": cookies,
        "follow_redirects": True,
        "timeout": timeout_cfg,
        "limits": limits,
    }
    validated_proxy = validate_proxy_url(proxy)
    if validated_proxy:
        kwargs["proxy"] = validated_proxy
    return httpx.AsyncClient(**kwargs)


def _read_export_json(path: Path) -> dict[str, Any]:
    """Read a TikTok data export JSON from either a .json file or a .zip archive."""
    if not path.exists():
        raise InputError(
            f"Couldn't find {path}. Put your TikTok data export there or pass --input."
        )
    if path.is_dir():
        raise InputError(f"{path} is a folder, not a TikTok data export JSON or ZIP file.")

    if zipfile.is_zipfile(path):
        try:
            with zipfile.ZipFile(path) as archive:
                json_infos = [
                    info
                    for info in archive.infolist()
                    if not info.is_dir() and info.filename.lower().endswith(".json")
                ]
                if not json_infos:
                    raise InputError(f"Couldn't find any JSON file inside {path}.")
                preferred = [
                    info
                    for info in json_infos
                    if Path(info.filename).name.lower()
                    in ("user_data_tiktok.json", "user_data.json")
                ]
                chosen = (
                    max(preferred, key=lambda info: info.file_size)
                    if preferred
                    else max(json_infos, key=lambda info: info.file_size)
                )
                if chosen.file_size > MAX_EXPORT_JSON_BYTES:
                    raise InputError(
                        f"{chosen.filename} inside {path} is larger than "
                        f"{MAX_EXPORT_JSON_BYTES // (1024 * 1024)} MB."
                    )
                chunks: list[bytes] = []
                total_read = 0
                with archive.open(chosen) as member:
                    while True:
                        chunk = member.read(1024 * 1024)
                        if not chunk:
                            break
                        total_read += len(chunk)
                        if total_read > MAX_EXPORT_JSON_BYTES:
                            raise InputError(
                                f"{chosen.filename} inside {path} exceeded "
                                f"{MAX_EXPORT_JSON_BYTES // (1024 * 1024)} MB while decompressing."
                            )
                        chunks.append(chunk)
                raw = _decode_text_bytes(b"".join(chunks), f"{chosen.filename} inside {path}")
        except (
            zipfile.BadZipFile,
            zlib.error,
            OSError,
            UnicodeDecodeError,
            RuntimeError,
        ) as exc:
            raise InputError(f"Couldn't read {path} as a TikTok ZIP export ({exc}).") from None
    else:
        try:
            if path.stat().st_size > MAX_EXPORT_JSON_BYTES:
                raise InputError(
                    f"{path} is larger than {MAX_EXPORT_JSON_BYTES // (1024 * 1024)} MB."
                )
            raw = _read_text_auto(path)
        except OSError as exc:
            raise InputError(f"Couldn't read {path} ({exc}).") from None

    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise InputError(f"Couldn't read {path}. It isn't valid JSON ({exc}).") from None
    if not isinstance(data, dict):
        raise InputError(f"Couldn't read {path}. Expected a JSON object at the top level.")
    return data


def _find_section(data: Mapping[str, Any], names: tuple[str, ...]) -> Any:
    """Locate a named section across TikTok's changing top-level containers."""
    containers: list[Mapping[str, Any]] = []
    # Check nested activity/comment/profile containers before top-level wrappers so
    # Comment -> Comments -> CommentsList resolves to the inner Comments dict first.
    for top_key in (
        "Likes and Favorites",
        "Your Activity",
        "Activity",
        "Comment",
        "Comments",
        "Profile",
        "Profile And Settings",
        "Direct Message",
        "Direct Messages",
    ):
        sub = data.get(top_key)
        if isinstance(sub, Mapping):
            containers.append(sub)
    for value in data.values():
        if isinstance(value, Mapping) and value not in containers:
            containers.append(value)
    containers.append(data)
    for container in containers:
        for name in names:
            if name in container and container[name] is not None:
                return container[name]
    return None


def _extract_entries(section: Any, list_keys: tuple[str, ...]) -> list[Any]:
    """Normalize a TikTok export section (dict with inner list, direct list, or null) to a list."""
    if isinstance(section, list):
        return section
    if isinstance(section, Mapping):
        for key in list_keys:
            value = section.get(key)
            if isinstance(value, list):
                return value
        # Check one level deeper (e.g. Comment -> Comments -> CommentsList).
        for value in section.values():
            if isinstance(value, list):
                return value
            if isinstance(value, Mapping):
                for key in list_keys:
                    nested = value.get(key)
                    if isinstance(nested, list):
                        return nested
    return []


def _item_link(item: Any) -> str:
    if isinstance(item, str):
        return item
    if isinstance(item, Mapping):
        for key in (
            "Link",
            "link",
            "Video Link",
            "videoLink",
            "SoundLink",
            "HashtagLink",
            "EffectLink",
        ):
            val = item.get(key)
            if isinstance(val, str) and val.strip():
                return val
    return ""


def _item_date(item: Any) -> str:
    if isinstance(item, Mapping):
        for key in ("Date", "date", "dateTime", "DateTime"):
            val = item.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return ""


def _collect_video_map(entries: list[Any]) -> tuple[dict[str, str], int]:
    """Collect video_id -> newest timestamp preserving order, counting entries without an ID."""
    found: dict[str, str] = {}
    missing = 0
    for item in entries:
        video_id = video_id_from_url(_item_link(item))
        if not video_id:
            missing += 1
            continue
        date = _item_date(item)
        if video_id not in found or (date and (not found[video_id] or date > found[video_id])):
            found[video_id] = date
    return found, missing


def _date_in_range(date_str: str, since: str | None, until: str | None) -> bool:
    if not since and not until:
        return True
    day = date_str[:10] if isinstance(date_str, str) else ""
    if not _ISO_DAY_RE.match(day):
        return False
    if since and day < since:
        return False
    return not (until and day > until)


def extract_export_activity(data: Mapping[str, Any]) -> dict[str, Any]:
    """Extract zero-network activity datasets from a parsed TikTok export JSON."""
    if not isinstance(data, Mapping):
        raise InputError("Expected a JSON object for TikTok export activity.")
    watches_raw = _extract_entries(
        _find_section(data, ("Watch History", "Video Browsing History")),
        ("VideoList", "WatchHistoryList"),
    )
    searches_raw = _extract_entries(
        _find_section(data, ("Search History", "Searches")),
        ("SearchList", "SearchHistoryList"),
    )
    comments_section = _find_section(data, ("Comments",)) or _find_section(data, ("Comment",))
    comments_raw = _extract_entries(comments_section, ("CommentsList", "CommentList"))
    shares_raw = _extract_entries(
        _find_section(data, ("Share History",)),
        ("ShareHistoryList", "ShareList"),
    )
    following_raw = _extract_entries(
        _find_section(data, ("Following", "Following List")),
        ("Following", "FollowingList"),
    )
    followers_raw = _extract_entries(
        _find_section(data, ("Follower", "Follower List", "Followers")),
        ("FansList", "FollowerList", "Followers"),
    )
    fav_sounds_raw = _extract_entries(
        _find_section(data, ("Favorite Sounds",)),
        ("FavoriteSoundList",),
    )
    fav_hashtags_raw = _extract_entries(
        _find_section(data, ("Favorite Hashtags",)),
        ("FavoriteHashtagList",),
    )
    fav_effects_raw = _extract_entries(
        _find_section(data, ("Favorite Effects",)),
        ("FavoriteEffectsList", "FavoriteEffectList"),
    )
    reposts_raw = _extract_entries(
        _find_section(data, ("Reposts", "Repost List")),
        ("RepostList",),
    )

    watches = [
        {
            "date": _item_date(it),
            "videoId": video_id_from_url(_item_link(it)),
            "link": _item_link(it),
        }
        for it in watches_raw
        if isinstance(it, (Mapping, str))
    ]
    searches = [
        {
            "date": _item_date(it),
            "query": str(
                it.get("SearchTerm") or it.get("searchTerm") or it.get("Term") or ""
            ).strip(),
        }
        for it in searches_raw
        if isinstance(it, Mapping)
        and str(it.get("SearchTerm") or it.get("searchTerm") or it.get("Term") or "").strip()
    ]
    comments = [
        {
            "date": _item_date(it),
            "comment": str(it.get("Comment") or it.get("comment") or "").strip(),
        }
        for it in comments_raw
        if isinstance(it, Mapping) and str(it.get("Comment") or it.get("comment") or "").strip()
    ]
    shares = [
        {
            "date": _item_date(it),
            "method": str(it.get("Method") or it.get("method") or "Unknown").strip(),
            "sharedContent": str(it.get("SharedContent") or it.get("sharedContent") or "").strip(),
            "videoId": video_id_from_url(_item_link(it)),
            "link": _item_link(it),
        }
        for it in shares_raw
        if isinstance(it, Mapping)
    ]
    following = [
        {
            "date": _item_date(it),
            "userName": str(it.get("UserName") or it.get("userName") or "").strip(),
        }
        for it in following_raw
        if isinstance(it, Mapping) and str(it.get("UserName") or it.get("userName") or "").strip()
    ]
    followers = [
        {
            "date": _item_date(it),
            "userName": str(it.get("UserName") or it.get("userName") or "").strip(),
        }
        for it in followers_raw
        if isinstance(it, Mapping) and str(it.get("UserName") or it.get("userName") or "").strip()
    ]
    favorite_sounds = [
        {"date": _item_date(it), "link": _item_link(it)}
        for it in fav_sounds_raw
        if isinstance(it, (Mapping, str)) and (_item_link(it) or _item_date(it))
    ]
    favorite_hashtags = [
        {"date": _item_date(it), "link": _item_link(it)}
        for it in fav_hashtags_raw
        if isinstance(it, (Mapping, str)) and (_item_link(it) or _item_date(it))
    ]
    favorite_effects = [
        {"date": _item_date(it), "link": _item_link(it)}
        for it in fav_effects_raw
        if isinstance(it, (Mapping, str)) and (_item_link(it) or _item_date(it))
    ]
    reposts = [
        {
            "date": _item_date(it),
            "videoId": video_id_from_url(_item_link(it)),
            "link": _item_link(it),
        }
        for it in reposts_raw
        if isinstance(it, (Mapping, str)) and (_item_link(it) or _item_date(it))
    ]

    profile_sec = _find_section(data, ("Profile Information", "Profile Info", "ProfileMap"))
    profile_map = (
        profile_sec.get("ProfileMap")
        if isinstance(profile_sec, Mapping) and isinstance(profile_sec.get("ProfileMap"), Mapping)
        else profile_sec
    )
    profile = {}
    if isinstance(profile_map, Mapping):
        for key in (
            "userName",
            "displayName",
            "bioDescription",
            "followerCount",
            "followingCount",
            "likesReceived",
        ):
            if profile_map.get(key) not in (None, ""):
                profile[key] = profile_map[key]

    return {
        "profile": profile,
        "watches": watches,
        "searches": searches,
        "comments": comments,
        "shares": shares,
        "following": following,
        "followers": followers,
        "favoriteSounds": favorite_sounds,
        "favoriteHashtags": favorite_hashtags,
        "favoriteEffects": favorite_effects,
        "reposts": reposts,
        "counts": {
            "watches": len(watches),
            "searches": len(searches),
            "comments": len(comments),
            "shares": len(shares),
            "following": len(following),
            "followers": len(followers),
            "reposts": len(reposts_raw),
            "favoriteSounds": len(fav_sounds_raw),
            "favoriteHashtags": len(fav_hashtags_raw),
            "favoriteEffects": len(fav_effects_raw),
        },
    }


def parse_sources(value: str) -> list[str]:
    """Parse --source value like 'likes', 'likes,favorites', or 'all'."""
    parts = [p.strip().lower() for p in value.split(",") if p.strip()]
    if not parts:
        return ["likes"]
    if "all" in parts:
        return list(_VALID_SOURCES)
    invalid = [p for p in parts if p not in _VALID_SOURCES]
    if invalid:
        raise InputError(
            f"Unknown --source value(s): {', '.join(invalid)}. "
            f"Choose from {', '.join(_VALID_SOURCES)}, or all."
        )
    return list(dict.fromkeys(parts))


def load_export_bundle(
    path: Path,
    *,
    limit: int | None = None,
    sources: list[str] | None = None,
    since: str | None = None,
    until: str | None = None,
) -> ExportBundle:
    """Load post targets across requested sources plus zero-network activity from an export."""
    if limit is not None and limit < 0:
        raise InputError(f"limit must be 0 or greater, got {limit}")
    if since and until and since > until:
        raise InputError(f"--since ({since}) is later than --until ({until}).")

    data = _read_export_json(path)
    chosen_sources = sources or ["likes"]

    like_section = _find_section(data, ("Like List", "Likes"))
    fav_section = _find_section(data, ("Favorite Videos", "Favorites"))
    watch_section = _find_section(data, ("Watch History", "Video Browsing History"))
    share_section = _find_section(data, ("Share History",))
    repost_section = _find_section(data, ("Reposts", "Repost List"))

    if chosen_sources == ["likes"] and like_section is None:
        raise InputError(
            f"Couldn't find a Like List in {path}. Make sure it's the JSON export, not the TXT one."
        )

    source_specs: dict[str, tuple[Any, tuple[str, ...], str]] = {
        "likes": (like_section, ("ItemFavoriteList", "LikeList"), "likedAt"),
        "favorites": (fav_section, ("FavoriteVideoList", "FavoriteList"), "favoritedAt"),
        "watch": (watch_section, ("VideoList", "WatchHistoryList"), "watchedAt"),
        "shares": (share_section, ("ShareHistoryList", "ShareList"), "sharedAt"),
        "reposts": (repost_section, ("RepostList",), "repostedAt"),
    }

    favorites: set[str] | None = None
    if fav_section is not None:
        fav_entries = _extract_entries(fav_section, ("FavoriteVideoList", "FavoriteList"))
        fav_map, _ = _collect_video_map(fav_entries)
        favorites = set(fav_map)

    likes_all: dict[str, str] = {}
    if like_section is not None:
        like_entries = _extract_entries(like_section, ("ItemFavoriteList", "LikeList"))
        likes_all, missing_likes = _collect_video_map(like_entries)
        if missing_likes:
            log.warning(f"Skipped {missing_likes} liked entries that have no video ID in the link")

    targets: dict[str, ExportTarget] = {}
    found_any_source = False
    for source_name in chosen_sources:
        section, list_keys, ts_field = source_specs[source_name]
        if section is None:
            log.warning(f"No {source_name} section found in {path}")
            continue
        found_any_source = True
        if source_name == "likes":
            video_map = likes_all
        else:
            entries = _extract_entries(section, list_keys)
            video_map, missing = _collect_video_map(entries)
            if missing:
                log.warning(
                    f"Skipped {missing} {source_name} entries that have no video ID in the link"
                )
        for video_id, date in video_map.items():
            if not _date_in_range(date, since, until):
                continue
            target = targets.get(video_id)
            if target is None:
                target = ExportTarget(video_id=video_id)
                targets[video_id] = target
            if source_name not in target.sources:
                target.sources.append(source_name)
            if date and ts_field not in target.timestamps:
                target.timestamps[ts_field] = date

    if not found_any_source:
        raise InputError(
            f"None of the requested source(s) ({', '.join(chosen_sources)}) exist in {path}."
        )

    # Always sort newest-first when timestamps exist so --limit picks the newest posts
    # regardless of export ordering.
    if targets and any(t.sort_date for t in targets.values()):
        ordered = sorted(targets.values(), key=lambda t: t.sort_date, reverse=True)
        targets = {t.video_id: t for t in ordered}

    if limit is not None:
        targets = dict(list(targets.items())[:limit])

    likes_filtered = {
        vid: target.timestamps.get("likedAt", likes_all.get(vid, ""))
        for vid, target in targets.items()
        if "likes" in target.sources or vid in likes_all
    }
    activity = extract_export_activity(data)
    return ExportBundle(
        targets=targets,
        likes=likes_filtered,
        favorites=favorites,
        activity=activity,
    )


def load_export(path: Path, limit: int | None = None) -> tuple[dict[str, str], set[str] | None]:
    """Return when each video was liked, keyed by video ID and newest first, and the
    IDs of favourited videos.

    Favourites come back as None when the export has no Favorite Videos list at all.
    """
    bundle = load_export_bundle(path, limit=limit, sources=["likes"])
    return bundle.likes, bundle.favorites


def _to_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if math.isfinite(value) else None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return int(text)
        except ValueError:
            try:
                num = float(text)
                return int(num) if math.isfinite(num) else None
            except ValueError:
                return None
    return None


def _merge_dicts(primary: Any, fallback: Any) -> dict[str, Any]:
    """Merge fallback and primary dicts per-field without letting nulls wipe real values."""
    merged: dict[str, Any] = {}
    if isinstance(fallback, Mapping):
        for key, value in fallback.items():
            if value not in (None, ""):
                merged[key] = value
    if isinstance(primary, Mapping):
        for key, value in primary.items():
            if value not in (None, ""):
                merged[key] = value
    return merged


def _extract_item_struct(html: str) -> dict[str, Any]:
    """Locate itemStruct from __UNIVERSAL_DATA_FOR_REHYDRATION__."""
    if not isinstance(html, str):
        raise ValueError("Expected HTML text.")
    selector = Selector(html)
    data = selector.xpath("//script[@id='__UNIVERSAL_DATA_FOR_REHYDRATION__']/text()").get()
    if data is None:
        raise ValueError("The page has no __UNIVERSAL_DATA_FOR_REHYDRATION__ script")

    try:
        parsed = json.loads(data)
        scope = parsed["__DEFAULT_SCOPE__"]
        detail = scope.get("webapp.video-detail") or scope.get("webapp.reflow.video.detail")
        if not isinstance(detail, Mapping):
            raise KeyError("webapp.video-detail")
        item = (detail.get("itemInfo") or {}).get("itemStruct")
    except (KeyError, TypeError, AttributeError, json.JSONDecodeError) as exc:
        raise ValueError(
            f"The page's JSON isn't laid out the way it used to be ({exc!r})"
        ) from None
    if not isinstance(item, dict):
        status = detail.get("statusCode")
        # statusCode 0, empty, or non-scalar with no itemStruct indicates a markup/schema change.
        if (
            not isinstance(status, (int, str))
            or isinstance(status, bool)
            or str(status).strip() in ("", "0")
        ):
            raise ValueError(
                f"The page's JSON isn't laid out the way it used to be (statusCode {status!r})"
            )
        # Deleted and private posts still load, just with a non-zero status where the post would be.
        raise UnavailableError(status)
    return item


def _extract_hashtags_and_mentions(
    item: Mapping[str, Any],
) -> tuple[list[dict[str, Any]] | None, list[str], list[str], list[dict[str, Any]]]:
    """Preserve contents while capturing top-level textExtra, challenges, and @mentions."""
    raw_contents = item.get("contents")
    contents_out: list[dict[str, Any]] | None = None
    hashtags: dict[str, None] = {}
    mentions: dict[str, None] = {}

    def record_extra(extra: Any) -> None:
        if not isinstance(extra, Mapping):
            return
        tag = extra.get("hashtagName")
        if isinstance(tag, str) and tag.strip():
            hashtags[tag.strip().lower()] = None
        handle = extra.get("userUniqueId")
        if isinstance(handle, str) and handle.strip():
            mentions[handle.strip().lstrip("@").lower()] = None

    if isinstance(raw_contents, list):
        contents_out = []
        for entry in raw_contents:
            if not isinstance(entry, Mapping):
                continue
            raw_extras = entry.get("textExtra")
            extras_out = None
            if isinstance(raw_extras, list):
                extras_out = []
                for extra in raw_extras:
                    if not isinstance(extra, Mapping):
                        continue
                    record_extra(extra)
                    entry_extra: dict[str, Any] = {"hashtagName": extra.get("hashtagName")}
                    if extra.get("userUniqueId"):
                        entry_extra["userUniqueId"] = extra.get("userUniqueId")
                    extras_out.append(entry_extra)
            content_item: dict[str, Any] = {"textExtra": extras_out}
            if entry.get("desc"):
                content_item["desc"] = entry.get("desc")
            contents_out.append(content_item)

    if isinstance(item.get("textExtra"), list):
        for extra in item["textExtra"]:
            record_extra(extra)

    challenges_out: list[dict[str, Any]] = []
    if isinstance(item.get("challenges"), list):
        for ch in item["challenges"]:
            if not isinstance(ch, Mapping):
                continue
            title = ch.get("title")
            if isinstance(title, str) and title.strip():
                hashtags[title.strip().lower()] = None
                entry_ch: dict[str, Any] = {"title": title.strip()}
                if ch.get("id") is not None:
                    entry_ch["id"] = str(ch["id"])
                if ch.get("desc"):
                    entry_ch["desc"] = ch["desc"]
                challenges_out.append(entry_ch)

    return contents_out, list(hashtags), list(mentions), challenges_out


def parse_post(html: str, favorites: Container[str] | None = None) -> dict[str, Any]:
    """Pull the post JSON out of a post page. Raises ValueError saying why when it can't."""
    item = _extract_item_struct(html)
    raw_id = item.get("id")
    post_id = (
        str(raw_id).strip()
        if isinstance(raw_id, (str, int)) and not isinstance(raw_id, bool)
        else ""
    )
    if not post_id:
        raise ValueError("The post has no ID, so it can't be saved or skipped next time")

    # Age-restricted / classified stubs have isContentClassified=True with no media or author.
    if (
        item.get("isContentClassified")
        and not item.get("video")
        and not item.get("imagePost")
        and not item.get("desc")
    ):
        raise UnavailableError("classified")

    raw_video = item.get("video")
    video: dict[str, Any] | None = None
    video_meta: dict[str, Any] = {}
    if isinstance(raw_video, Mapping):
        video = {"duration": _to_int(raw_video.get("duration"))}
        for key in ("width", "height", "bitrate", "size"):
            val = _to_int(raw_video.get(key))
            if val is not None:
                video_meta[key] = val
        for key in ("ratio", "definition", "codecType", "format", "videoQuality", "VQScore"):
            if raw_video.get(key) not in (None, ""):
                video_meta[key] = raw_video[key]
        vol = raw_video.get("volumeInfo")
        if isinstance(vol, Mapping) and (
            vol.get("Loudness") is not None or vol.get("Peak") is not None
        ):
            video_meta["volumeInfo"] = {
                "loudness": vol.get("Loudness"),
                "peak": vol.get("Peak"),
            }
        cla = raw_video.get("claInfo")
        if isinstance(cla, Mapping):
            caption_langs: list[str] = []
            raw_caption_infos = cla.get("captionInfos")
            if isinstance(raw_caption_infos, list):
                for info in raw_caption_infos:
                    if isinstance(info, Mapping):
                        lang = info.get("language") or info.get("languageCodeName")
                        if isinstance(lang, str) and lang and lang not in caption_langs:
                            caption_langs.append(lang)
            video_meta["claInfo"] = {
                "hasOriginalAudio": cla.get("hasOriginalAudio"),
                "enableAutoCaption": cla.get("enableAutoCaption"),
                "originalLanguage": (cla.get("originalLanguageInfo") or {}).get("language")
                if isinstance(cla.get("originalLanguageInfo"), Mapping)
                else None,
                "captionLanguages": caption_langs,
            }
        sub_infos = raw_video.get("subtitleInfos")
        if isinstance(sub_infos, list):
            sub_langs = list(
                dict.fromkeys(
                    str(s.get("LanguageCodeName") or s.get("languageCodeName") or "").strip()
                    for s in sub_infos
                    if isinstance(s, Mapping)
                    and (s.get("LanguageCodeName") or s.get("languageCodeName"))
                )
            )
            if sub_langs:
                video_meta["subtitleLanguages"] = sub_langs

    raw_author = item.get("author")
    author_map = raw_author if isinstance(raw_author, Mapping) else {}
    author_stats = _merge_dicts(item.get("authorStatsV2"), item.get("authorStats"))
    author: dict[str, Any] = {
        "id": str(author_map["id"]) if author_map.get("id") not in (None, "") else None,
        "uniqueId": author_map.get("uniqueId"),
        "nickname": author_map.get("nickname"),
        "verified": author_map.get("verified"),
        "followerCount": _to_int(author_stats.get("followerCount")),
    }
    if author_map.get("signature"):
        author["signature"] = author_map["signature"]
    if author_map.get("secUid"):
        author["secUid"] = author_map["secUid"]
    if author_map.get("privateAccount") is not None:
        author["privateAccount"] = author_map["privateAccount"]
    if author_map.get("ttSeller") is not None:
        author["ttSeller"] = author_map["ttSeller"]
    commerce = author_map.get("commerceUserInfo")
    if isinstance(commerce, Mapping) and commerce.get("commerceUser") is not None:
        author["commerceUser"] = commerce.get("commerceUser")
        if commerce.get("category"):
            author["commerceCategory"] = commerce.get("category")
    for stat_key, fallback_key in (
        ("followingCount", None),
        ("heartCount", "heart"),
        ("videoCount", None),
        ("diggCount", None),
        ("friendCount", None),
    ):
        raw_stat = author_stats.get(stat_key)
        if raw_stat is None and fallback_key:
            raw_stat = author_stats.get(fallback_key)
        val = _to_int(raw_stat)
        if val is not None:
            author[stat_key] = val

    raw_music = item.get("music")
    music: dict[str, Any] | None = None
    if isinstance(raw_music, Mapping):
        music = {
            "id": str(raw_music["id"]) if raw_music.get("id") not in (None, "") else None,
            "title": raw_music.get("title"),
            "authorName": raw_music.get("authorName"),
            "original": raw_music.get("original"),
        }
        music_dur = _to_int(raw_music.get("duration"))
        if music_dur is not None:
            music["duration"] = music_dur
        if raw_music.get("album"):
            music["album"] = raw_music["album"]
        if raw_music.get("isCopyrighted") is not None:
            music["isCopyrighted"] = raw_music["isCopyrighted"]

    merged_stats = _merge_dicts(item.get("statsV2"), item.get("stats"))
    stats: dict[str, Any] | None = None
    if merged_stats:
        stats = {
            "diggCount": _to_int(merged_stats.get("diggCount")),
            "shareCount": _to_int(merged_stats.get("shareCount")),
            "commentCount": _to_int(merged_stats.get("commentCount")),
            "playCount": _to_int(merged_stats.get("playCount")),
            "collectCount": _to_int(merged_stats.get("collectCount")),
            "repostCount": _to_int(merged_stats.get("repostCount")),
        }

    contents, hashtags, mentions, challenges = _extract_hashtags_and_mentions(item)

    # Merge videoSuggestWordsList into suggestedWords if present.
    raw_sugg = item.get("suggestedWords")
    sugg_words: list[str] | None = (
        [w.strip() for w in raw_sugg if isinstance(w, str) and w.strip()]
        if isinstance(raw_sugg, list)
        else None
    )
    raw_vswl = item.get("videoSuggestWordsList")
    if isinstance(raw_vswl, Mapping):
        extra_words: list[str] = []
        raw_struct = raw_vswl.get("video_suggest_words_struct")
        if isinstance(raw_struct, list):
            for entry in raw_struct:
                if isinstance(entry, Mapping):
                    raw_words = entry.get("words")
                    if isinstance(raw_words, list):
                        for word_obj in raw_words:
                            if isinstance(word_obj, Mapping) and isinstance(
                                word_obj.get("word"), str
                            ):
                                word = word_obj["word"].strip()
                                if word:
                                    extra_words.append(word)
        if extra_words:
            base_words = list(sugg_words) if isinstance(sugg_words, list) else []
            sugg_words = list(dict.fromkeys([*base_words, *extra_words]))

    desc_val = item.get("desc")
    if (not isinstance(desc_val, str) or not desc_val.strip()) and contents:
        parts = [
            c["desc"].strip()
            for c in contents
            if isinstance(c.get("desc"), str) and c["desc"].strip()
        ]
        if parts:
            desc_val = " ".join(parts)

    post: dict[str, Any] = {
        "id": post_id,
        "desc": desc_val,
        "createTime": _to_int(item.get("createTime")),
        "video": video,
        "author": author,
        "music": music,
        "stats": stats,
        "textLanguage": item.get("textLanguage"),
        "isAd": item.get("isAd"),
        "isAigc": item.get("IsAigc", item.get("isAigc")),
        "locationCreated": item.get("locationCreated"),
        "diversificationLabels": item.get("diversificationLabels"),
        "suggestedWords": sugg_words,
        "contents": contents,
    }

    if video_meta:
        post["videoMeta"] = video_meta
    if hashtags:
        post["hashtags"] = hashtags
    if mentions:
        post["mentions"] = mentions
    if challenges:
        post["challenges"] = challenges

    raw_image_post = item.get("imagePost")
    if isinstance(raw_image_post, Mapping):
        images = raw_image_post.get("images")
        slide_count = len(images) if isinstance(images, list) else 0
        post["isPhotoPost"] = True
        post["mediaType"] = "photo"
        post["slideCount"] = slide_count
        if raw_image_post.get("title"):
            post["imagePostTitle"] = raw_image_post["title"]
    else:
        post["isPhotoPost"] = False
        post["mediaType"] = "video"

    raw_poi = item.get("poi")
    if isinstance(raw_poi, Mapping) and any(
        raw_poi.get(k) for k in ("name", "city", "category", "id")
    ):
        post["poi"] = {
            k: raw_poi.get(k)
            for k in (
                "id",
                "name",
                "address",
                "city",
                "province",
                "country",
                "countryCode",
                "category",
                "ttTypeNameTiny",
                "ttTypeNameMedium",
                "ttTypeNameSuper",
            )
            if raw_poi.get(k) not in (None, "")
        }

    raw_stickers = item.get("stickersOnItem")
    if isinstance(raw_stickers, list):
        sticker_texts: list[str] = []
        for sticker in raw_stickers:
            if not isinstance(sticker, Mapping):
                continue
            texts = sticker.get("stickerText")
            if isinstance(texts, list):
                for line in texts:
                    if isinstance(line, str) and line.strip():
                        sticker_texts.append(line.strip())
            elif isinstance(texts, str) and texts.strip():
                sticker_texts.append(texts.strip())
        if sticker_texts:
            post["stickerText"] = sticker_texts

    raw_effects = item.get("effectStickers")
    if isinstance(raw_effects, list):
        effects = [
            {"id": str(eff.get("ID") or eff.get("id") or ""), "name": str(eff.get("name") or "")}
            for eff in raw_effects
            if isinstance(eff, Mapping) and eff.get("name")
        ]
        if effects:
            post["effectStickers"] = effects

    raw_anchors = item.get("anchors")
    if isinstance(raw_anchors, list):
        anchors = [
            {
                k: anc.get(k)
                for k in ("id", "type", "keyword", "description")
                if anc.get(k) not in (None, "")
            }
            for anc in raw_anchors
            if isinstance(anc, Mapping) and (anc.get("keyword") or anc.get("description"))
        ]
        if anchors:
            post["anchors"] = anchors

    # TikTok sends CategoryType and AIGCDescription capitalized in live JSON.
    cat_type = item.get("CategoryType", item.get("categoryType"))
    if cat_type is not None:
        post["categoryType"] = cat_type
    aigc_desc = item.get("AIGCDescription", item.get("aigcDescription"))
    if aigc_desc not in (None, ""):
        post["aigcDescription"] = aigc_desc

    for opt_key in (
        "aigcLabelType",
        "diversificationId",
        "brandOrganicType",
        "adLabelVersion",
        "duetEnabled",
        "stitchEnabled",
        "shareEnabled",
        "itemCommentStatus",
        "isPinnedItem",
        "officalItem",
        "originalItem",
        "playlistId",
        "isContentClassified",
    ):
        if item.get(opt_key) is not None:
            post[opt_key] = item[opt_key]

    content_loc = item.get("contentLocation")
    if isinstance(content_loc, Mapping) and content_loc.get("address"):
        post["contentLocation"] = content_loc["address"]

    duet_info = item.get("duetInfo")
    if isinstance(duet_info, Mapping) and duet_info.get("duetFromId") not in (None, "", "0", 0):
        post["duetFromId"] = str(duet_info["duetFromId"])

    mix_info = item.get("mixInfo")
    if isinstance(mix_info, Mapping) and mix_info.get("name"):
        post["mixInfo"] = {
            "id": str(mix_info.get("id") or ""),
            "name": mix_info.get("name"),
        }

    warn_info = item.get("warnInfo")
    if isinstance(warn_info, list) and warn_info:
        warnings = [
            str(w.get("text") or "").strip()
            for w in warn_info
            if isinstance(w, Mapping) and w.get("text")
        ]
        if warnings:
            post["warnInfo"] = warnings

    post["scrapedAt"] = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    if favorites is not None:
        post["isFavorite"] = post_id in favorites
    return post


def _parse_retry_after(header_value: str | None) -> float | None:
    if not header_value:
        return None
    text = header_value.strip()
    try:
        seconds = float(text)
        return max(0.0, min(seconds, MAX_COOLDOWN))
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        delta = (dt - datetime.now(UTC)).total_seconds()
        return max(0.0, min(delta, MAX_COOLDOWN))
    except (TypeError, ValueError, OverflowError):
        return None


def _retry_wait_with_header(retry_state: RetryCallState) -> float:
    """Sleep once per retry attempt: max(Retry-After, RETRY_WAIT)."""
    base = float(RETRY_WAIT(retry_state))
    exc = retry_state.outcome.exception() if retry_state.outcome else None
    retry_after = exc.retry_after if isinstance(exc, RateLimitedError) else None
    if retry_after is not None and retry_after > base:
        log.debug(f"Honouring Retry-After header ({retry_after:.1f}s)")
        return retry_after
    return base


async def fetch_and_parse(
    client: httpx.AsyncClient,
    url: str,
    favorites: Container[str] | None,
    retries: int,
) -> dict[str, Any] | None:
    """Fetch and parse one post, or log why not and return {}. It never raises.

    Returns None for the bot challenge, which is worth trying again after a break.
    """
    try:
        async for attempt in AsyncRetrying(
            stop=stop_after_attempt(retries),
            wait=_retry_wait_with_header,
            retry=retry_if_exception_type((httpx.TransportError, RateLimitedError)),
            reraise=True,
        ):
            with attempt:
                response = await client.get(url)
                if response.status_code in RETRYABLE_STATUSES:
                    retry_after = _parse_retry_after(response.headers.get("Retry-After"))
                    raise RateLimitedError(f"HTTP {response.status_code}", retry_after=retry_after)
    except (httpx.TransportError, RateLimitedError) as exc:
        safe_msg = _URL_CREDS_RE.sub(r"\1***@", str(exc))
        log.warning(f"Gave up on {url} after {retries} tries ({type(exc).__name__}: {safe_msg})")
        return {}
    except Exception as exc:
        # Log class name only so encoding/protocol exceptions can never echo cookie headers.
        log.error(f"Couldn't fetch {url} ({type(exc).__name__})")
        return {}

    if response.status_code != 200:
        log.warning(f"TikTok answered {response.status_code} for {url}")
        return {}
    if is_challenge_page(response.text):
        log.debug(f"Bot challenge for {url}")
        return None
    try:
        return parse_post(response.text, favorites)
    except UnavailableError as exc:
        log.debug(f"{exc}: {url}")
        final_url = str(getattr(response, "url", "") or "")
        video_id = video_id_from_url(final_url) or video_id_from_url(url)
        return {"id": video_id, "statusCode": exc.status}
    except ValueError as exc:
        log.warning(f"{exc}: {url}")
        return {}
    except Exception as exc:
        log.error(f"Couldn't parse {url} ({type(exc).__name__})")
        return {}


def write_output(
    output_file: Path, posts: list[dict[str, Any]], *, keep_tmp_on_lock: bool = False
) -> None:
    """Atomically write JSON with fsync, surrogate-safe UTF-8, and Windows lock retry."""
    output_file.parent.mkdir(parents=True, exist_ok=True)
    tmp = output_file.with_name(f".{output_file.name}.{os.getpid()}.tmp")
    try:
        # errors="replace" prevents a lone UTF-16 surrogate in a caption from aborting saves.
        with tmp.open("w", encoding="utf-8", errors="replace") as file:
            json.dump(posts, file, indent=2, ensure_ascii=False)
            file.flush()
            os.fsync(file.fileno())
        for attempt in range(5):
            try:
                tmp.replace(output_file)
                return
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.1 * (2**attempt))
    except PermissionError:
        if not keep_tmp_on_lock:
            tmp.unlink(missing_ok=True)
        raise
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def load_existing(output_file: Path) -> list[dict[str, Any]]:
    """Return the posts saved by an earlier run, or [] if the file doesn't exist yet."""
    try:
        text = _read_text_auto(output_file)
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise InputError(f"Couldn't read {output_file} ({exc}).") from None

    hint = (
        f"Move or fix {output_file} before running again."
        if output_file.name == UNAVAILABLE_NAME
        else "Move it somewhere else, or pass --no-resume after backing it up to start over."
    )
    try:
        existing = json.loads(text)
    except json.JSONDecodeError as exc:
        raise InputError(
            f"Couldn't read the saved posts in {output_file} ({exc}). {hint}"
        ) from None
    if not isinstance(existing, list):
        raise InputError(
            f"Expected a JSON list in {output_file}, found {type(existing).__name__}. {hint}"
        )

    deduped: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in existing:
        if not isinstance(entry, dict):
            continue
        pid = str(entry["id"]).strip() if entry.get("id") not in (None, "") else ""
        if pid:
            entry["id"] = pid
            if pid in seen:
                continue
            seen.add(pid)
        deduped.append(entry)
    return deduped


def _format_duration(seconds: float) -> str:
    total = max(0, round(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}h {minutes}m {secs}s"
    if minutes:
        return f"{minutes}m {secs}s"
    return f"{secs}s"


def _post_aliases(entry: Mapping[str, Any]) -> set[str]:
    """Return every known post ID alias (canonical ID, requestedId, requestedIds) for an entry."""
    aliases: set[str] = set()
    for key in ("id", "requestedId"):
        val = entry.get(key)
        if isinstance(val, (str, int)) and not isinstance(val, bool) and str(val).strip():
            aliases.add(str(val).strip())
    req_ids = entry.get("requestedIds")
    if isinstance(req_ids, list):
        for val in req_ids:
            if isinstance(val, (str, int)) and not isinstance(val, bool) and str(val).strip():
                aliases.add(str(val).strip())
    return aliases


def _record_alias(entry: dict[str, Any], requested_id: str) -> None:
    """Attach requested_id to entry without overwriting earlier redirect aliases."""
    post_id = str(entry.get("id") or "")
    if not requested_id or not post_id or requested_id == post_id:
        return
    prev = entry.get("requestedId")
    existing: list[str] = []
    if isinstance(entry.get("requestedIds"), list):
        existing.extend(str(x) for x in entry["requestedIds"] if x)
    if isinstance(prev, str) and prev and prev not in existing:
        existing.append(prev)
    if requested_id not in existing:
        existing.append(requested_id)
    entry["requestedId"] = existing[0]
    if len(existing) > 1:
        entry["requestedIds"] = existing


def _attach_target_metadata(
    result: dict[str, Any],
    requested_id: str,
    liked_at: Mapping[str, str] | None,
    targets: Mapping[str, ExportTarget] | None,
    favorites: Container[str] | None = None,
) -> None:
    post_id = str(result.get("id") or "")
    _record_alias(result, requested_id)
    if favorites is not None and requested_id and requested_id in favorites:
        result["isFavorite"] = True
    if targets is not None:
        target = targets.get(post_id) or targets.get(requested_id)
        if target:
            is_unavailable = "statusCode" in result
            if target.sources and (
                not is_unavailable or len(target.sources) > 1 or target.sources != ["likes"]
            ):
                result["sources"] = list(target.sources)
            for ts_key, ts_val in target.timestamps.items():
                if ts_val:
                    result[ts_key] = ts_val
    if liked_at is not None and "likedAt" not in result:
        matched = liked_at.get(post_id) if post_id in liked_at else liked_at.get(requested_id)
        result["likedAt"] = matched


async def scrape_posts(
    client: httpx.AsyncClient,
    urls: list[str],
    favorites: Container[str] | None,
    output_file: Path,
    *,
    base_data: list[dict[str, Any]] | None = None,
    unavailable: list[dict[str, Any]] | None = None,
    prior_failed: list[dict[str, Any]] | None = None,
    liked_at: Mapping[str, str] | None = None,
    targets: Mapping[str, ExportTarget] | None = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
    batch_delay: float = DEFAULT_BATCH_DELAY,
    jitter: float = 0.0,
    retries: int = DEFAULT_RETRIES,
    clear_stale_failed: bool = False,
) -> bool:
    """Scrape urls in batches and merge them with base_data in output_file.

    Deleted and private posts go into unavailable.json next to it; recovered posts
    are removed from unavailable.json. Returns False if TikTok kept blocking requests
    or the network failed continuously.
    """
    posts_by_id: dict[str, dict[str, Any]] = {}
    extra_posts: list[dict[str, Any]] = []
    for p in base_data or ():
        pid = str(p.get("id") or "")
        if pid:
            posts_by_id[pid] = p
        else:
            extra_posts.append(p)

    gone_by_id: dict[str, dict[str, Any]] = {}
    extra_gone: list[dict[str, Any]] = []
    for g in unavailable or ():
        gid = str(g.get("id") or "")
        if gid:
            gone_by_id[gid] = g
        else:
            extra_gone.append(g)

    gone_file = output_file.with_name(UNAVAILABLE_NAME)
    failed_file = output_file.with_name(FAILED_NAME)
    failed_by_id: dict[str, dict[str, Any]] = {}
    extra_failed: list[dict[str, Any]] = []
    for f_entry in prior_failed or ():
        fid = str(f_entry.get("id") or "")
        if fid:
            failed_by_id[fid] = dict(f_entry)
        else:
            extra_failed.append(dict(f_entry))
    prior_failed_ids = set(failed_by_id)

    def record_failure(req_id: str, fail_url: str, reason: str) -> None:
        item = {"id": req_id, "url": fail_url, "reason": reason}
        if req_id:
            failed_by_id[req_id] = item
        else:
            extra_failed.append(item)

    def clear_failure(*ids: str) -> None:
        for key in ids:
            if key:
                failed_by_id.pop(key, None)

    queue: deque[str] = deque(dict.fromkeys(urls))
    stats: Counter[str] = Counter()
    unavailable_codes: Counter[str] = Counter()
    url_challenges: Counter[str] = Counter()
    cooldown = COOLDOWN
    streak_waited = 0.0
    consecutive_failed_batches = 0
    finished = False
    posts_dirty = False
    gone_dirty = False
    stop_reason = "challenge"

    def current_posts() -> list[dict[str, Any]]:
        return [*posts_by_id.values(), *extra_posts]

    def current_gone() -> list[dict[str, Any]]:
        return [*gone_by_id.values(), *extra_gone]

    def _save_one(path: Path, payload: list[dict[str, Any]], *, final: bool) -> bool:
        try:
            write_output(path, payload, keep_tmp_on_lock=final)
            return True
        except PermissionError as exc:
            if final:
                log.error(
                    f"Couldn't finalize {path} because another program locked it ({exc}). "
                    "Any .tmp file next to it was kept so your progress isn't lost."
                )
            else:
                log.warning(f"Checkpoint skipped because {path} is temporarily locked")
            return False

    def save(*, force: bool = False, final: bool = False) -> None:
        nonlocal posts_dirty, gone_dirty
        if (force or posts_dirty or not output_file.exists()) and _save_one(
            output_file, current_posts(), final=final
        ):
            posts_dirty = False
        gone_list = current_gone()
        if (force or gone_dirty or (gone_list and not gone_file.exists())) and _save_one(
            gone_file, gone_list, final=final
        ):
            gone_dirty = False
        if final:
            merged_failed = [*failed_by_id.values(), *extra_failed]
            if merged_failed:
                _save_one(failed_file, merged_failed, final=True)
            elif finished and clear_stale_failed and failed_file.exists():
                with contextlib.suppress(OSError):
                    failed_file.unlink(missing_ok=True)

    try:
        with tqdm(total=len(queue), desc="Scraping", unit="post") as bar:
            while queue:
                batch = [queue.popleft() for _ in range(min(batch_size, len(queue)))]
                results = await asyncio.gather(
                    *(fetch_and_parse(client, url, favorites, retries) for url in batch)
                )
                all_challenged = bool(results) and all(result is None for result in results)
                challenged_requeue: list[str] = []
                challenged_in_batch = 0
                failed_in_batch = 0
                fresh_failed_in_batch = 0

                for url, result in zip(batch, results, strict=True):
                    requested_id = video_id_from_url(url)
                    if result is None:
                        challenged_in_batch += 1
                        stats["challenged"] += 1
                        has_progress = bool(stats["scraped"] or stats["unavailable"])
                        if not all_challenged or (len(batch) == 1 and has_progress):
                            url_challenges[url] += 1
                            if url_challenges[url] > MAX_CHALLENGES_PER_URL:
                                log.warning(
                                    f"Skipped {url} after {MAX_CHALLENGES_PER_URL} bot challenges"
                                )
                                stats["failed"] += 1
                                failed_in_batch += 1
                                if requested_id not in prior_failed_ids:
                                    fresh_failed_in_batch += 1
                                record_failure(requested_id, url, "challenged")
                                continue
                        challenged_requeue.append(url)
                        continue

                    if result:
                        _attach_target_metadata(
                            result, requested_id, liked_at, targets, favorites
                        )

                    if "statusCode" in result:
                        pid = str(result.get("id") or requested_id)
                        if pid:
                            gone_by_id[pid] = result
                            gone_dirty = True
                        clear_failure(pid, requested_id)
                        stats["unavailable"] += 1
                        unavailable_codes[str(result.get("statusCode"))] += 1
                    elif result:
                        pid = str(result.get("id") or "")
                        if pid:
                            if pid in posts_by_id and requested_id and requested_id != pid:
                                _record_alias(posts_by_id[pid], requested_id)
                                if favorites is not None and requested_id in favorites:
                                    posts_by_id[pid]["isFavorite"] = True
                            else:
                                posts_by_id[pid] = result
                            for key in (pid, requested_id):
                                if key and key in gone_by_id:
                                    gone_by_id.pop(key, None)
                                    gone_dirty = True
                            clear_failure(pid, requested_id)
                            posts_dirty = True
                        stats["scraped"] += 1
                    else:
                        stats["failed"] += 1
                        failed_in_batch += 1
                        if requested_id not in prior_failed_ids:
                            fresh_failed_in_batch += 1
                        record_failure(requested_id, url, "failed")

                bar.update(len(batch) - len(challenged_requeue))
                bar.set_postfix(
                    ok=stats["scraped"],
                    gone=stats["unavailable"],
                    fail=stats["failed"],
                    waf=stats["challenged"],
                    refresh=False,
                )

                # Rotate single-URL challenges to the queue tail so one stubborn first post
                # can't hide healthy posts behind it; multi-URL full blocks stay at the front.
                if all_challenged and len(batch) > 1:
                    queue.extendleft(reversed(challenged_requeue))
                else:
                    queue.extend(challenged_requeue)

                if all_challenged and challenged_requeue:
                    if cooldown > MAX_COOLDOWN:
                        for url in challenged_requeue:
                            record_failure(video_id_from_url(url), url, "challenged")
                        stop_reason = "challenge"
                        break
                    save()
                    log.warning(f"TikTok wants a break, so this waits {cooldown:g} seconds")
                    await asyncio.sleep(cooldown)
                    streak_waited += cooldown
                    cooldown *= 2
                    continue

                if failed_in_batch == len(batch) and fresh_failed_in_batch > 0:
                    consecutive_failed_batches += 1
                    if consecutive_failed_batches >= MAX_CONSECUTIVE_FAILED_BATCHES:
                        stop_reason = "failures"
                        break
                elif failed_in_batch < len(batch):
                    consecutive_failed_batches = 0

                if challenged_in_batch > 0 and queue:
                    brief = min(cooldown, max(batch_delay * 2, 5.0)) if batch_delay > 0 else 0.0
                    if brief > 0:
                        await asyncio.sleep(brief)
                else:
                    cooldown = COOLDOWN
                    streak_waited = 0.0

                stats["batches"] += 1
                checkpoint_every = max(CHECKPOINT_EVERY, len(posts_by_id) // 200)
                if stats["batches"] % checkpoint_every == 0:
                    save()
                if queue and batch_delay > 0:
                    sleep_for = batch_delay
                    if jitter > 0:
                        factor = random.uniform(1.0 - jitter, 1.0 + jitter)  # noqa: S311
                        sleep_for = max(0.0, batch_delay * factor)
                    if sleep_for > 0:
                        await asyncio.sleep(sleep_for)
            else:
                finished = True
    finally:
        # This runs on Ctrl+C as well, so an interrupted run keeps what it got.
        save(force=True, final=True)

    code_note = ""
    if unavailable_codes:
        breakdown = ", ".join(f"{code}: {n}" for code, n in unavailable_codes.most_common(5))
        code_note = f" ({breakdown})"
    log.info(
        f"Scraped {stats['scraped']} posts into {output_file}. {stats['unavailable']} were "
        f"deleted or private{code_note}, {stats['failed']} failed, and TikTok challenged "
        f"{stats['challenged']} requests along the way"
    )
    if not finished:
        if stop_reason == "failures":
            log.error(
                f"Stopped after {MAX_CONSECUTIVE_FAILED_BATCHES} consecutive failed batches "
                "(network outage, HTTP 403/429 block, or TikTok layout change). "
                f"Failed URLs were recorded in {failed_file}."
            )
        else:
            waited_str = (
                f"{streak_waited:g}" if streak_waited else f"{MAX_COOLDOWN * 2 - COOLDOWN:g}"
            )
            log.error(
                f"TikTok kept answering with its bot challenge for {waited_str} "
                "seconds, so the run stopped. Your cookies are probably missing or expired. Grab "
                "fresh ones (see the README) and run it again, and it'll pick up where it left off."
            )
    return finished


def _backfill_existing(
    base_data: list[dict[str, Any]],
    unavailable: list[dict[str, Any]],
    bundle: ExportBundle,
) -> tuple[bool, bool]:
    """Update likedAt, isFavorite, and sources on already-saved posts without HTTP requests."""
    posts_changed = False
    gone_changed = False
    for post in base_data:
        aliases = _post_aliases(post)
        if not post.get("likedAt"):
            liked = next((bundle.likes[a] for a in aliases if a in bundle.likes), None)
            if liked:
                post["likedAt"] = liked
                posts_changed = True
        if bundle.favorites is not None:
            is_fav = any(a in bundle.favorites for a in aliases)
            if post.get("isFavorite") != is_fav:
                post["isFavorite"] = is_fav
                posts_changed = True
        target = next((bundle.targets[a] for a in aliases if a in bundle.targets), None)
        if target:
            existing_sources = list(post.get("sources") or [])
            if not existing_sources and post.get("likedAt"):
                existing_sources = ["likes"]
            merged_sources = list(dict.fromkeys([*existing_sources, *target.sources]))
            if merged_sources != existing_sources:
                post["sources"] = merged_sources
                posts_changed = True
            for ts_key, ts_val in target.timestamps.items():
                if ts_val and not post.get(ts_key):
                    post[ts_key] = ts_val
                    posts_changed = True

    for entry in unavailable:
        aliases = _post_aliases(entry)
        if not entry.get("likedAt"):
            liked = next((bundle.likes[a] for a in aliases if a in bundle.likes), None)
            if liked:
                entry["likedAt"] = liked
                gone_changed = True

    return posts_changed, gone_changed


async def run(args: argparse.Namespace) -> bool:
    """Scrape every target post that isn't saved yet. Returns False if TikTok blocked the run."""
    output_dir = Path(args.output_dir)
    output_file = output_dir / "post_data.json"
    recheck_unavailable = getattr(args, "recheck_unavailable", False)
    if recheck_unavailable and not args.resume:
        raise InputError("--recheck-unavailable cannot be combined with --no-resume.")
    sources = parse_sources(getattr(args, "source", "likes"))
    since = getattr(args, "since", None)
    until = getattr(args, "until", None)
    bundle = load_export_bundle(
        Path(args.input),
        limit=None if recheck_unavailable else args.limit,
        sources=sources,
        since=since,
        until=until,
    )
    log.info(
        f"Found {len(bundle.targets)} post(s) in {args.input} "
        f"(sources: {', '.join(sources)})"
    )

    # Always load existing archive so --no-resume and --recheck-unavailable refresh in place
    # instead of erasing previously scraped posts if cookies expire or Ctrl+C fires.
    base_data = load_existing(output_file)
    unavailable = load_existing(output_file.with_name(UNAVAILABLE_NAME))
    try:
        prior_failed = load_existing(output_file.with_name(FAILED_NAME))
    except InputError:
        prior_failed = []
    prior_failed_ids = {str(entry.get("id") or "") for entry in prior_failed if entry.get("id")}
    posts_dirty, gone_dirty = _backfill_existing(base_data, unavailable, bundle)

    if args.resume:
        done_posts = {ident for post in base_data for ident in _post_aliases(post)}
        done_gone = {ident for post in unavailable for ident in _post_aliases(post)}
        if recheck_unavailable:
            recheck_ids = [
                str(p["id"]) for p in unavailable if p.get("id") and p["id"] not in done_posts
            ]
            if args.limit is not None:
                recheck_ids = recheck_ids[: args.limit]
            remaining_targets: dict[str, ExportTarget] = {
                vid: bundle.targets.get(vid, ExportTarget(video_id=vid)) for vid in recheck_ids
            }
            log.info(f"Rechecking {len(remaining_targets)} previously unavailable post(s)")
        else:
            done = done_posts | done_gone
            unseen = {
                vid: target
                for vid, target in bundle.targets.items()
                if vid not in done and vid not in prior_failed_ids
            }
            deferred_failed = {
                vid: target
                for vid, target in bundle.targets.items()
                if vid not in done and vid in prior_failed_ids
            }
            # Put previously failed IDs at the end so scattered failures never cluster at
            # the front on resume and trip the circuit breaker before unseen posts run.
            remaining_targets = {**unseen, **deferred_failed}
            log.info(
                f"{len(base_data)} posts are already saved and {len(unavailable)} are deleted or "
                f"private, so {len(remaining_targets)} are left to scrape"
            )
    else:
        remaining_targets = dict(bundle.targets)
        log.info(f"Refreshing {len(remaining_targets)} post(s) (--no-resume keeps prior archive)")

    if not remaining_targets:
        if posts_dirty:
            write_output(output_file, base_data)
        if gone_dirty:
            write_output(output_file.with_name(UNAVAILABLE_NAME), unavailable)
        if not recheck_unavailable and args.limit is None:
            failed_file = output_file.with_name(FAILED_NAME)
            if failed_file.exists():
                with contextlib.suppress(OSError):
                    failed_file.unlink(missing_ok=True)
        log.info("Nothing new to scrape")
        return True

    cookies, cookie_report = load_cookies_with_report(args.cookies)
    if cookies is None:
        log.warning(
            "No cookies provided (--cookies or TIKTOK_COOKIE). "
            "TikTok usually blocks unauthenticated scrapes with a bot challenge."
        )
    elif cookie_report and not cookie_report.login_present:
        log.warning(
            "Loaded cookies do not contain a logged-in TikTok session cookie "
            "(sessionid, sid_tt, sessionid_ss); bot challenges may appear quickly."
        )

    started = time.perf_counter()
    proxy_url = validate_proxy_url(getattr(args, "proxy", None) or os.environ.get("TIKTOK_PROXY"))
    timeout_val = getattr(args, "timeout", None)
    client_kwargs: dict[str, Any] = {}
    if timeout_val is not None:
        client_kwargs["timeout"] = timeout_val
    if proxy_url:
        client_kwargs["proxy"] = proxy_url
    if getattr(args, "batch_size", None) and args.batch_size > 5:
        client_kwargs["max_connections"] = args.batch_size * 2

    # Call build_client(cookies) positionally when using defaults so offline test stubs stay compat.
    client_ctx = (
        build_client(cookies, **client_kwargs) if client_kwargs else build_client(cookies)
    )
    async with client_ctx as client:
        finished = await scrape_posts(
            client,
            [POST_URL.format(video_id=video_id) for video_id in remaining_targets],
            bundle.favorites,
            output_file,
            base_data=base_data,
            unavailable=unavailable,
            prior_failed=prior_failed,
            liked_at=bundle.likes,
            targets=remaining_targets,
            batch_size=args.batch_size,
            batch_delay=args.batch_delay,
            jitter=DEFAULT_JITTER if args.batch_delay > 0 else 0.0,
            retries=args.retries,
            clear_stale_failed=(not recheck_unavailable and args.limit is None),
        )
    log.info(f"Took {_format_duration(time.perf_counter() - started)}")
    return finished


async def scrape_single(
    url: str,
    cookies: str | None,
    retries: int,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    proxy: str | None = None,
) -> dict[str, Any] | None:
    if not url.strip().lower().startswith(("http://", "https://")):
        raise InputError(f"Expected an http:// or https:// URL for --url, got {url!r}.")
    loaded = load_cookies(cookies)
    async with build_client(loaded, timeout=timeout, proxy=proxy) as client:
        return await fetch_and_parse(client, url.strip(), None, retries)


def configure_logging(verbose: bool) -> None:
    log.remove()
    # Going through tqdm.write keeps log lines from tearing up the progress bar.
    log.add(
        lambda message: tqdm.write(message, file=sys.stderr, end=""),
        level="DEBUG" if verbose else "INFO",
    )


def positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError(f"needs to be 1 or more, got {value!r}")
    return number


def non_negative_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise argparse.ArgumentTypeError(f"needs to be 0 or greater, got {value!r}")
    return number


def positive_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError(f"needs to be greater than 0, got {value!r}")
    return number


def iso_date(value: str) -> str:
    text = value.strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        raise argparse.ArgumentTypeError(f"expected YYYY-MM-DD, got {value!r}")
    try:
        datetime.strptime(text, "%Y-%m-%d")
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid date {value!r}: {exc}") from None
    return text


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--input",
        default=DEFAULT_INPUT,
        help="your TikTok data export JSON or ZIP (default %(default)s)",
    )
    parser.add_argument(
        "--output-dir",
        default=str(DEFAULT_OUTPUT_DIR),
        help="where post_data.json goes (default %(default)s)",
    )
    parser.add_argument(
        "--source",
        default="likes",
        help="export lists to scrape: likes, favorites, watch, shares, reposts, or all "
        "(comma-separated, default %(default)s)",
    )
    parser.add_argument(
        "--limit", type=positive_int, help="only scrape this many of your most recent posts"
    )
    parser.add_argument(
        "--since", type=iso_date, help="only include export entries on or after YYYY-MM-DD"
    )
    parser.add_argument(
        "--until", type=iso_date, help="only include export entries on or before YYYY-MM-DD"
    )
    parser.add_argument(
        "--batch-size",
        type=positive_int,
        default=DEFAULT_BATCH_SIZE,
        help="how many posts to fetch at once (default %(default)s)",
    )
    parser.add_argument(
        "--batch-delay",
        type=non_negative_float,
        default=DEFAULT_BATCH_DELAY,
        help="seconds to wait between batches (default %(default)s)",
    )
    parser.add_argument(
        "--retries",
        type=positive_int,
        default=DEFAULT_RETRIES,
        help="tries per post when TikTok throttles or the network drops (default %(default)s)",
    )
    parser.add_argument(
        "--timeout",
        type=positive_float,
        default=None,
        help=f"HTTP read timeout in seconds (default {DEFAULT_TIMEOUT:g})",
    )
    parser.add_argument("--proxy", help="HTTP/HTTPS proxy URL (TIKTOK_PROXY env var also works)")
    parser.add_argument(
        "--no-resume",
        dest="resume",
        action="store_false",
        help="refresh matching posts in place instead of skipping already-saved IDs",
    )
    parser.add_argument(
        "--recheck-unavailable",
        action="store_true",
        help="retry posts previously recorded in unavailable.json",
    )
    parser.add_argument(
        "--cookies",
        help="a Cookie header, a file with one in it, or a Netscape cookies.txt. "
        "TikTok serves a bot challenge without it. TIKTOK_COOKIE works too",
    )
    one = parser.add_mutually_exclusive_group()
    one.add_argument("--url", help="scrape one post and print it, without saving anything")
    one.add_argument("--parse-html", metavar="FILE", help="parse a saved post page and print it")
    parser.add_argument("--verbose", action="store_true", help="log every request")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    configure_logging(args.verbose)

    try:
        if args.parse_html:
            post: dict[str, Any] | None = parse_post(_read_text_auto(Path(args.parse_html)))
        elif args.url:
            post = asyncio.run(
                scrape_single(
                    args.url,
                    args.cookies,
                    args.retries,
                    timeout=args.timeout if args.timeout is not None else DEFAULT_TIMEOUT,
                    proxy=args.proxy or os.environ.get("TIKTOK_PROXY"),
                )
            )
            if post is None:
                log.error(
                    "TikTok returned its bot challenge for this URL. "
                    "Pass fresh cookies with --cookies or TIKTOK_COOKIE."
                )
                sys.exit(1)
        else:
            sys.exit(0 if asyncio.run(run(args)) else 1)
    except (InputError, ValueError, OSError) as exc:
        log.error(str(exc))
        sys.exit(1)
    except KeyboardInterrupt:
        # scrape_posts has already saved what it got by the time this lands here.
        sys.exit(130)

    if not post:
        sys.exit(1)
    print(json.dumps(post, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    # Windows pipes default to cp1252, which can't print the emoji most captions have.
    for _stream in (sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            _stream.reconfigure(encoding="utf-8", errors="replace")
    main()

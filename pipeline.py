"""Run every step in order, from the scrape to the HTML report.

Each step is the same script the README describes, run from the repo root, and the
run stops at the first one that fails. Auto-discovers cookies.txt and your TikTok
export (user_data_tiktok.json or TikTok_Data_*.zip) when omitted, and provides
--doctor for an offline preflight check and --export-only for instant zero-scrape
analytics.

    python pipeline.py --cookies cookies.txt
    python pipeline.py --cookies cookies.txt --limit 500 --open
    python pipeline.py --skip-scrape
    python pipeline.py --export-only --open
    python pipeline.py --doctor
"""

from __future__ import annotations

import argparse
import importlib
import logging
import math
import os
import re
import shlex
import subprocess
import sys
import time
import urllib.parse
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

log: Any
try:
    from loguru import logger as _loguru_logger

    log = _loguru_logger
except ImportError:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s | %(message)s")
    log = logging.getLogger("pipeline")

ROOT = Path(__file__).resolve().parent
SCRAPER = "tiktok_post_scraper.py"
COLLECT = "post_processing/post_data_collection.py"
REPORT = "post_processing/report.py"


def _positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError(f"needs to be 1 or more, got {value!r}")
    return number


def _non_negative_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise argparse.ArgumentTypeError(f"needs to be 0 or greater, got {value!r}")
    return number


def _positive_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError(f"needs to be greater than 0, got {value!r}")
    return number


def _iso_date(value: str) -> str:
    text = value.strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        raise argparse.ArgumentTypeError(f"expected YYYY-MM-DD, got {value!r}")
    try:
        datetime.strptime(text, "%Y-%m-%d")
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid date {value!r}: {exc}") from None
    return text


def _resolve_user_path(raw: str) -> str:
    """Resolve an input path relative to CWD (falling back to ROOT if it exists there)."""
    candidate = Path(raw).expanduser()
    if candidate.is_absolute():
        return str(candidate)
    cwd_path = Path.cwd() / candidate
    if cwd_path.exists():
        return str(cwd_path.resolve())
    root_path = ROOT / candidate
    if root_path.exists():
        return str(root_path.resolve())
    return str(cwd_path.resolve())


def _resolve_output_path(raw: str) -> str:
    """Resolve an output path strictly relative to CWD so outputs never overwrite repo files."""
    candidate = Path(raw).expanduser()
    if candidate.is_absolute():
        return str(candidate)
    return str((Path.cwd() / candidate).resolve())


def _is_raw_cookie_header(value: str) -> bool:
    expanded = os.path.expanduser(value)  # noqa: PTH111, value may be a 3 KB header
    if os.path.isfile(expanded) or os.path.isdir(expanded):  # noqa: PTH112, PTH113
        return False
    stripped = value.strip()
    if ";" in stripped and "=" in stripped:
        return True
    lower = stripped.lower()
    if lower.endswith((".txt", ".cookies", ".json", ".jar")):
        return False
    return "=" in stripped


def _validate_proxy_string(proxy: str) -> str | None:
    """Return an error message if proxy URL is malformed, or None when valid."""
    cleaned = proxy.strip()
    if not cleaned:
        return None
    if not cleaned.lower().startswith(("http://", "https://")):
        return "Proxy URL must start with http:// or https:// (for example http://host:8080)."
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        return "Proxy URL contains invalid control characters."
    try:
        parsed = urllib.parse.urlsplit(cleaned)
        _ = parsed.port
    except ValueError:
        return (
            "Invalid proxy URL. Check the host and port, and percent-encode special characters "
            "like '#' ('%23') or '@' ('%40') in credentials."
        )
    if parsed.fragment or not parsed.hostname:
        return (
            "Proxy URL must include a hostname and no '#' fragment "
            "(encode '#' in passwords as '%23')."
        )
    return None


def _validate_tz_name(tz_name: str) -> bool:
    """Return True if tz_name is UTC, 'local', a valid fixed offset, or an installed IANA zone."""
    cleaned = tz_name.strip()
    upper = cleaned.upper()
    if upper in ("", "UTC", "Z", "LOCAL"):
        return True
    compact = re.sub(r"\s+", "", upper)
    offset_match = re.fullmatch(r"(?:UTC|GMT)?([+-])(\d{1,2})(?::?(\d{2}))?", compact)
    if offset_match:
        hours = int(offset_match.group(2))
        mins = int(offset_match.group(3) or 0)
        return hours <= 14 and mins < 60
    try:
        ZoneInfo(cleaned)
        return True
    except (ZoneInfoNotFoundError, ValueError):
        try:
            avail = {name.lower(): name for name in available_timezones()}
            if cleaned.lower() in avail:
                ZoneInfo(avail[cleaned.lower()])
                return True
        except Exception:  # noqa: S110
            pass
    return False


def discover_export(search_dirs: tuple[Path, ...] | None = None) -> Path | None:
    """Find the newest user_data_tiktok.json, user_data.json, or TikTok_Data_*.zip."""
    dirs = search_dirs or tuple(dict.fromkeys((Path.cwd(), ROOT)))
    candidates: list[Path] = []
    for folder in dirs:
        if not folder.is_dir():
            continue
        for name in ("user_data_tiktok.json", "user_data.json"):
            path = folder / name
            if path.is_file():
                candidates.append(path.resolve())
        candidates.extend(p.resolve() for p in folder.glob("TikTok_Data_*.zip") if p.is_file())
    if not candidates:
        return None
    return max(dict.fromkeys(candidates), key=lambda p: p.stat().st_mtime)


def discover_cookies(search_dirs: tuple[Path, ...] | None = None) -> Path | None:
    """Find cookies.txt in CWD or ROOT if no cookies were explicitly passed."""
    dirs = search_dirs or tuple(dict.fromkeys((Path.cwd(), ROOT)))
    for folder in dirs:
        candidate = folder / "cookies.txt"
        if candidate.is_file():
            return candidate.resolve()
    return None


def build_steps(args: argparse.Namespace) -> list[tuple[str, list[str]]]:
    """Turn the parsed flags into (label, script and arguments) pairs, in run order."""
    steps: list[tuple[str, list[str]]] = []

    raw_out = getattr(args, "output_dir", None)
    work_dir = Path(_resolve_output_path(raw_out)) if raw_out else None
    scrape_out = work_dir / "scraper_output" if work_dir else None
    tally_out = work_dir / "post_processing" if work_dir else None
    raw_input = getattr(args, "input", None) or getattr(args, "export", None)
    input_path = _resolve_user_path(raw_input) if raw_input else None
    export_only = bool(getattr(args, "export_only", False))
    label_dry_run = bool(getattr(args, "label_dry_run", False))

    if not args.skip_scrape and not export_only:
        scrape = [SCRAPER]
        if input_path:
            scrape += ["--input", input_path]
        if scrape_out:
            scrape += ["--output-dir", str(scrape_out)]
        if args.cookies:
            expanded = os.path.expanduser(args.cookies)  # noqa: PTH111, may be a 3 KB header
            # The steps run from the repo root, so a relative path has to be pinned down first.
            is_file = os.path.isfile(expanded)  # noqa: PTH113
            cookies = str(Path(expanded).resolve()) if is_file else args.cookies
            scrape += ["--cookies", cookies]
        if getattr(args, "source", None) and args.source != "likes":
            scrape += ["--source", args.source]
        if args.limit is not None:
            scrape += ["--limit", str(args.limit)]
        if getattr(args, "since", None):
            scrape += ["--since", args.since]
        if getattr(args, "until", None):
            scrape += ["--until", args.until]
        if getattr(args, "no_resume", False):
            scrape.append("--no-resume")
        if getattr(args, "recheck_unavailable", False):
            scrape.append("--recheck-unavailable")
        if getattr(args, "batch_size", None) is not None:
            scrape += ["--batch-size", str(args.batch_size)]
        if getattr(args, "batch_delay", None) is not None:
            scrape += ["--batch-delay", str(args.batch_delay)]
        if getattr(args, "retries", None) is not None:
            scrape += ["--retries", str(args.retries)]
        if getattr(args, "timeout", None) is not None:
            scrape += ["--timeout", str(args.timeout)]
        if getattr(args, "proxy", None):
            scrape += ["--proxy", args.proxy]
        if args.verbose:
            scrape.append("--verbose")
        steps.append(("scrape", scrape))

    tally = [COLLECT]
    if scrape_out and not export_only:
        tally += ["--input", str(scrape_out / "post_data.json")]
    if tally_out:
        tally += ["--output-dir", str(tally_out)]
    wants_export = bool(
        export_only or getattr(args, "include_export", False) or getattr(args, "sqlite", False)
    )
    export_arg = getattr(args, "export", None) or (input_path if wants_export else None)
    if export_arg:
        tally += ["--export", _resolve_user_path(export_arg)]
    if export_only:
        tally.append("--export-only")
    if getattr(args, "topics", None):
        tally += ["--topics", *(_resolve_user_path(p) for p in args.topics)]
    if args.label or (label_dry_run and not getattr(args, "label_posts", False)):
        tally.append("--label")
    if getattr(args, "label_posts", False):
        tally.append("--label-posts")
    if label_dry_run:
        tally.append("--dry-run")
    if getattr(args, "min_posts", None) is not None:
        tally += ["--min-posts", str(args.min_posts)]
    if getattr(args, "max_tags", None) is not None:
        tally += ["--max-tags", str(args.max_tags)]
    if getattr(args, "max_posts", None) is not None:
        tally += ["--max-posts", str(args.max_posts)]
    if getattr(args, "label_batch_size", None) is not None:
        tally += ["--batch-size", str(args.label_batch_size)]
    if getattr(args, "tz", None) and args.tz != "UTC":
        tally += ["--tz", args.tz]
    if getattr(args, "excel_safe", False):
        tally.append("--excel-safe")
    if getattr(args, "sqlite", False):
        tally.append("--sqlite")
    steps.append(("tally", tally))

    if not label_dry_run:
        report = [REPORT]
        if tally_out:
            report += ["--counts-dir", str(tally_out / "json_output_directory")]
        if getattr(args, "report_output", None):
            report += ["--output", _resolve_output_path(args.report_output)]
        elif work_dir is not None:
            report += ["--output", str(work_dir / "activity_report.html")]
        if getattr(args, "top_n", None) is not None:
            report += ["--top-n", str(args.top_n)]
        if getattr(args, "include_export", False) or export_only:
            report.append("--include-export")
        if args.open:
            report.append("--open")
        steps.append(("report", report))

    return steps


def shown(script_args: list[str]) -> str:
    """The command as it's safe to print, with cookies and proxy values blanked out."""
    out: list[str] = []
    hide_mode: str | None = None
    for arg in script_args:
        if hide_mode == "cookies":
            out.append("<cookies>")
            hide_mode = None
            continue
        if hide_mode == "proxy":
            out.append("<proxy>")
            hide_mode = None
            continue
        if arg == "--cookies":
            out.append("--cookies")
            hide_mode = "cookies"
            continue
        if arg.startswith("--cookies="):
            out.append("--cookies=<cookies>")
            continue
        if arg == "--proxy":
            out.append("--proxy")
            hide_mode = "proxy"
            continue
        if arg.startswith("--proxy="):
            out.append("--proxy=<proxy>")
            continue
        out.append(arg)
    return " ".join(shlex.quote(a) if (" " in a or "\t" in a) else a for a in out)


def _prepare_subprocess_call(script_args: list[str]) -> tuple[list[str], dict[str, str]]:
    """Move raw Cookie headers and all proxy URLs out of child CLI argv into env vars."""
    env = dict(os.environ)
    clean_args: list[str] = []
    i = 0
    while i < len(script_args):
        arg = script_args[i]
        if arg == "--cookies" and i + 1 < len(script_args):
            val = script_args[i + 1]
            if _is_raw_cookie_header(val):
                env["TIKTOK_COOKIE"] = val
            else:
                clean_args.extend(["--cookies", val])
            i += 2
            continue
        if arg.startswith("--cookies="):
            val = arg.split("=", 1)[1]
            if _is_raw_cookie_header(val):
                env["TIKTOK_COOKIE"] = val
            else:
                clean_args.append(arg)
            i += 1
            continue
        if arg == "--proxy" and i + 1 < len(script_args):
            env["TIKTOK_PROXY"] = script_args[i + 1]
            i += 2
            continue
        if arg.startswith("--proxy="):
            env["TIKTOK_PROXY"] = arg.split("=", 1)[1]
            i += 1
            continue
        clean_args.append(arg)
        i += 1
    return clean_args, env


def run_step(label: str, script_args: list[str]) -> None:
    log.info(f"Running {label}: python {shown(script_args)}")
    child_args, child_env = _prepare_subprocess_call(script_args)
    # Use Popen so Ctrl+C on Linux/macOS lets the child finish its checkpoint save cleanly.
    proc = subprocess.Popen([sys.executable, *child_args], cwd=ROOT, env=child_env)  # noqa: S603
    try:
        returncode = proc.wait()
    except KeyboardInterrupt:
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.terminate()
            proc.wait()
        raise
    if returncode != 0:
        log.error(f"Stopped, since the {label} step failed (exit code {returncode})")
        if label == "scrape":
            log.info(
                "Tip: any posts saved before the stop are kept. Run "
                "`python pipeline.py --skip-scrape --open` to view a report of partial progress."
            )
        sys.exit(returncode)


def run_doctor(args: argparse.Namespace) -> int:
    """Offline preflight diagnostic checking dependencies, export, cookies, progress, and LLM."""
    ok = True
    checks: list[tuple[str, str, str]] = []

    py_ok = sys.version_info >= (3, 11)
    checks.append(("OK" if py_ok else "FAIL", "Python", f"{sys.version.split()[0]} (need >= 3.11)"))
    if not py_ok:
        ok = False

    missing_pkgs: list[str] = []
    required_mods = ["httpx", "h2", "parsel", "tenacity", "loguru", "tqdm"]
    if sys.platform == "win32":
        required_mods.append("tzdata")
    for mod in required_mods:
        try:
            importlib.import_module(mod)
        except ImportError:
            missing_pkgs.append(mod)
    if missing_pkgs:
        ok = False
        checks.append(
            (
                "FAIL",
                "Packages",
                f"Missing: {', '.join(missing_pkgs)} (run pip install -r requirements.txt)",
            )
        )
        for badge, name, msg in checks:
            print(f"[{badge:4}] {name:10} {msg}")
        return 1
    checks.append(("OK", "Packages", ", ".join(required_mods) + " installed"))

    from post_processing.post_data_collection import (
        DEFAULT_LABEL_BASE_URL,
        DEFAULT_LABEL_MODEL,
        _resolve_api_key,
    )
    from tiktok_post_scraper import (
        DEFAULT_INPUT,
        FAILED_NAME,
        UNAVAILABLE_NAME,
        InputError,
        _post_aliases,
        load_cookies_with_report,
        load_existing,
        load_export_bundle,
        parse_sources,
    )

    raw_export_arg = getattr(args, "input", None) or getattr(args, "export", None)
    export_path: Path | None = None
    if raw_export_arg:
        export_path = Path(_resolve_user_path(raw_export_arg))
    elif not getattr(args, "no_auto_discover", False):
        export_path = discover_export()
    if export_path is None:
        export_path = ROOT / DEFAULT_INPUT

    target_ids: set[str] = set()
    if export_path.is_file():
        try:
            sources = parse_sources(getattr(args, "source", "likes"))
            bundle = load_export_bundle(
                export_path,
                limit=getattr(args, "limit", None),
                sources=sources,
                since=getattr(args, "since", None),
                until=getattr(args, "until", None),
            )
            target_ids = set(bundle.targets)
            act_counts = bundle.activity.get("counts") or {}
            checks.append(
                (
                    "OK",
                    "Export",
                    f"{export_path.name}: {len(bundle.targets):,} target(s) "
                    f"({', '.join(sources)}), "
                    f"{len(bundle.favorites or ()):,} favorites, "
                    f"{act_counts.get('watches', 0):,} watches, "
                    f"{act_counts.get('searches', 0):,} searches",
                )
            )
        except InputError as exc:
            ok = False
            checks.append(("FAIL", "Export", str(exc)))
    else:
        ok = False
        checks.append(
            (
                "FAIL",
                "Export",
                f"Not found at {export_path}. Drop user_data_tiktok.json or TikTok_Data_*.zip in "
                "the repo root, or pass --input.",
            )
        )

    cookie_src = args.cookies or os.environ.get("TIKTOK_COOKIE")
    if cookie_src and not _is_raw_cookie_header(cookie_src):
        resolved_cookie = _resolve_user_path(cookie_src)
        if Path(resolved_cookie).exists():
            cookie_src = resolved_cookie
    if not cookie_src and not getattr(args, "no_auto_discover", False):
        found_cookie = discover_cookies()
        if found_cookie:
            cookie_src = str(found_cookie)
    if cookie_src:
        try:
            _, report = load_cookies_with_report(cookie_src)
            if report:
                status = "WARN" if (report.auth_expired or not report.login_present) else "OK"
                detail = f"{report.total} cookies ({report.source_kind})"
                if report.login_present:
                    detail += f", login: {', '.join(report.login_present)}"
                else:
                    detail += ", no logged-in session cookies (sessionid/sid_tt/sessionid_ss)"
                if report.auth_expired:
                    detail += f", EXPIRED: {', '.join(report.auth_expired)}"
                checks.append((status, "Cookies", detail))
        except InputError as exc:
            ok = False
            checks.append(("FAIL", "Cookies", str(exc)))
    else:
        checks.append(
            (
                "WARN",
                "Cookies",
                "None configured (--cookies, TIKTOK_COOKIE, or cookies.txt). "
                "Needed for scraping, not needed for --export-only.",
            )
        )

    proxy_val = getattr(args, "proxy", None) or os.environ.get("TIKTOK_PROXY")
    if proxy_val:
        proxy_err = _validate_proxy_string(proxy_val)
        if proxy_err:
            ok = False
            checks.append(("FAIL", "Proxy", proxy_err))
        else:
            checks.append(("OK", "Proxy", "Proxy URL syntax valid"))

    tz_val = getattr(args, "tz", "UTC") or "UTC"
    if not _validate_tz_name(tz_val):
        ok = False
        checks.append(("FAIL", "Timezone", f"Invalid timezone {tz_val!r}"))

    if getattr(args, "topics", None):
        missing_topics = [
            raw for raw in args.topics if not Path(_resolve_user_path(raw)).is_file()
        ]
        if missing_topics:
            ok = False
            checks.append(("FAIL", "Topics", f"Not found: {', '.join(missing_topics)}"))

    raw_out = getattr(args, "output_dir", None)
    work_dir = Path(_resolve_output_path(raw_out)) if raw_out else ROOT / "scraper_data"
    post_file = work_dir / "scraper_output" / "post_data.json"
    gone_file = work_dir / "scraper_output" / UNAVAILABLE_NAME
    failed_file = work_dir / "scraper_output" / FAILED_NAME
    try:
        saved = load_existing(post_file)
        gone = load_existing(gone_file)
        failed = load_existing(failed_file)
        done_ids = {ident for entry in [*saved, *gone] for ident in _post_aliases(entry)}
        remaining = len(target_ids - done_ids)
        eta_min = round(remaining * 2 / 60)
        failed_note = (
            f", {len(failed):,} in failed.json (automatically retried on next resume)"
            if failed
            else ""
        )
        checks.append(
            (
                "OK",
                "Progress",
                f"{len(saved):,} scraped, {len(gone):,} unavailable, "
                f"{remaining:,} remaining (~{eta_min} min at ~2s/post){failed_note}",
            )
        )
    except InputError as exc:
        ok = False
        checks.append(("FAIL", "Progress", str(exc)))

    topics_csv = ROOT / "post_processing" / "topics.csv"
    my_topics = ROOT / "my_topics.csv"
    if not topics_csv.is_file():
        ok = False
    checks.append(
        (
            "OK" if topics_csv.is_file() else "FAIL",
            "Topics",
            f"shipped topics.csv {'present' if topics_csv.is_file() else 'MISSING'}, "
            f"my_topics.csv {'present' if my_topics.is_file() else 'not created yet'}",
        )
    )
    wants_llm = bool(args.label or getattr(args, "label_posts", False))
    any_llm_env = any(
        os.environ.get(k)
        for k in ("LABEL_BASE_URL", "LABEL_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_API_KEY")
    )
    if wants_llm or any_llm_env:
        base = os.environ.get("LABEL_BASE_URL") or DEFAULT_LABEL_BASE_URL
        model = os.environ.get("LABEL_MODEL") or DEFAULT_LABEL_MODEL
        has_key = bool(_resolve_api_key(base))
        host = (urllib.parse.urlsplit(base).hostname or "").lower()
        is_local = host in ("localhost", "127.0.0.1", "::1", "")
        if not has_key and not is_local:
            llm_badge = "FAIL" if wants_llm else "WARN"
            if wants_llm:
                ok = False
        else:
            llm_badge = "OK"
        checks.append(
            (llm_badge, "LLM Label", f"{model} at {base} (API key={'set' if has_key else 'unset'})")
        )

    for badge, name, msg in checks:
        print(f"[{badge:4}] {name:10} {msg}")
    return 0 if ok else 1


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])

    io_grp = parser.add_argument_group("Input & Output")
    io_grp.add_argument("--input", help="TikTok data export (user_data_tiktok.json or .zip)")
    io_grp.add_argument(
        "--output-dir",
        help="working directory for scraper_output/, post_processing/, and activity_report.html",
    )
    io_grp.add_argument(
        "--export",
        help="optional TikTok export (JSON or ZIP) for watch/search/comment/social analytics",
    )
    io_grp.add_argument(
        "--export-only",
        action="store_true",
        help="skip scraping and build instant analytics/report directly from your TikTok export",
    )
    io_grp.add_argument(
        "--no-auto-discover",
        action="store_true",
        help="skip automatic pickup of cookies.txt or export files from current/repo folders",
    )

    scrape_grp = parser.add_argument_group("Scraping")
    scrape_grp.add_argument("--cookies", help="cookies for the scrape step (see its --help)")
    scrape_grp.add_argument(
        "--source",
        default="likes",
        help="export lists to scrape: likes, favorites, watch, shares, reposts, or all",
    )
    scrape_grp.add_argument(
        "--limit", type=_positive_int, help="only scrape this many of your most recent posts"
    )
    scrape_grp.add_argument(
        "--since", type=_iso_date, help="only include posts on or after YYYY-MM-DD"
    )
    scrape_grp.add_argument(
        "--until", type=_iso_date, help="only include posts on or before YYYY-MM-DD"
    )
    scrape_grp.add_argument(
        "--no-resume",
        action="store_true",
        help="refresh matching posts in place instead of skipping already-saved IDs",
    )
    scrape_grp.add_argument(
        "--recheck-unavailable",
        action="store_true",
        help="retry posts previously recorded in unavailable.json",
    )
    scrape_grp.add_argument("--batch-size", type=_positive_int, help="posts fetched concurrently")
    scrape_grp.add_argument(
        "--batch-delay", type=_non_negative_float, help="seconds between scrape batches"
    )
    scrape_grp.add_argument(
        "--retries", type=_positive_int, help="retries per post on 429/5xx/network"
    )
    scrape_grp.add_argument("--timeout", type=_positive_float, help="HTTP read timeout in seconds")
    scrape_grp.add_argument("--proxy", help="HTTP/HTTPS proxy URL (passed via env to avoid leaks)")
    scrape_grp.add_argument("--skip-scrape", action="store_true", help="reuse the last scrape")

    proc_grp = parser.add_argument_group("Post-Processing & Labelling")
    proc_grp.add_argument("--topics", nargs="+", help="custom tag,topic,detail CSV files")
    proc_grp.add_argument(
        "--label", action="store_true", help="label unknown hashtags with a model (see the README)"
    )
    proc_grp.add_argument(
        "--label-posts",
        action="store_true",
        help="also send captions of hashtag-less posts to the labelling model (opt-in)",
    )
    proc_grp.add_argument(
        "--label-dry-run",
        action="store_true",
        help="preview --label batch and token estimates without calling the API or rebuilding HTML",
    )
    proc_grp.add_argument(
        "--min-posts", type=_positive_int, help="min post count for --label tags"
    )
    proc_grp.add_argument("--max-tags", type=_positive_int, help="max tags sent to --label")
    proc_grp.add_argument(
        "--max-posts", type=_positive_int, help="max posts sent to --label-posts"
    )
    proc_grp.add_argument(
        "--label-batch-size",
        type=_positive_int,
        help="tags per --label API request (use 25-50 for small local models)",
    )
    proc_grp.add_argument(
        "--tz",
        default="UTC",
        help="IANA timezone, 'local', or fixed offset (e.g. America/Toronto, UTC-5) for charts",
    )
    proc_grp.add_argument(
        "--excel-safe", action="store_true", help="escape Excel formula prefixes in output CSVs"
    )
    proc_grp.add_argument(
        "--sqlite", action="store_true", help="also build an activity.db SQLite database"
    )

    rep_grp = parser.add_argument_group("Report & Diagnostics")
    rep_grp.add_argument("--report-output", help="custom output path for the HTML report")
    rep_grp.add_argument(
        "--top-n", type=_positive_int, help="default visible rows per report chart"
    )
    rep_grp.add_argument(
        "--include-export",
        action="store_true",
        help="include private export sections (searches, watch history, following) in HTML report",
    )
    rep_grp.add_argument("--open", action="store_true", help="open the report when it's done")
    rep_grp.add_argument(
        "--dry-run", action="store_true", help="print commands without running them"
    )
    rep_grp.add_argument(
        "--doctor",
        action="store_true",
        help="run an offline preflight check of dependencies, export, cookies, and progress",
    )
    rep_grp.add_argument(
        "--verbose", action="store_true", help="log every request the scrape makes"
    )
    return parser.parse_args(argv)


def _apply_auto_discovery(args: argparse.Namespace) -> None:
    if args.no_auto_discover:
        return
    needs_export = not args.skip_scrape or args.export_only or args.include_export or args.sqlite
    if not args.input and not args.export and needs_export:
        found_export = discover_export()
        if found_export:
            args.input = str(found_export)
            log.info(f"Auto-discovered TikTok export: {found_export}")
        elif args.include_export:
            log.warning(
                "--include-export was passed, but no TikTok export file was found "
                "(pass --export PATH to include private export sections)."
            )
    if (
        not args.cookies
        and not os.environ.get("TIKTOK_COOKIE")
        and not args.skip_scrape
        and not args.export_only
    ):
        found_cookies = discover_cookies()
        if found_cookies:
            args.cookies = str(found_cookies)
            log.info(f"Auto-discovered cookies: {found_cookies}")


def _preflight_validate(args: argparse.Namespace) -> None:
    """Fail fast on invalid dates, proxy, timezone, conflicting flags, or missing --topics."""
    if args.since and args.until and args.since > args.until:
        log.error(f"--since ({args.since}) is later than --until ({args.until}).")
        sys.exit(1)
    if getattr(args, "no_resume", False) and getattr(args, "recheck_unavailable", False):
        log.error("--recheck-unavailable cannot be combined with --no-resume.")
        sys.exit(1)
    if args.proxy:
        proxy_err = _validate_proxy_string(args.proxy)
        if proxy_err:
            log.error(proxy_err)
            sys.exit(1)
    if getattr(args, "tz", None) and not _validate_tz_name(args.tz):
        log.error(
            f"Unknown timezone {args.tz!r}. Use an IANA name like America/Toronto, "
            "'local', or a fixed offset like UTC-5."
        )
        sys.exit(1)
    if args.topics:
        for raw in args.topics:
            resolved = Path(_resolve_user_path(raw))
            if not resolved.is_file():
                log.error(f"Couldn't find topic file {raw}.")
                sys.exit(1)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    if args.doctor:
        sys.exit(run_doctor(args))

    _preflight_validate(args)
    _apply_auto_discovery(args)
    steps = build_steps(args)
    if args.dry_run:
        for label, script_args in steps:
            print(f"[{label}] python {shown(script_args)}")
        return

    started = time.perf_counter()
    try:
        for label, script_args in steps:
            run_step(label, script_args)
    except KeyboardInterrupt:
        log.warning(
            "Interrupted. Any saved scrape progress is kept; run "
            "`python pipeline.py --skip-scrape --open` to inspect partial results."
        )
        sys.exit(130)

    if getattr(args, "label_dry_run", False):
        log.info(f"Finished labelling dry-run in {time.perf_counter() - started:.0f} seconds.")
        return

    if args.report_output:
        report_path = Path(_resolve_output_path(args.report_output))
    elif args.output_dir:
        report_path = Path(_resolve_output_path(args.output_dir)) / "activity_report.html"
    else:
        report_path = ROOT / "processed_data" / "activity_report.html"
    log.info(
        f"Finished in {time.perf_counter() - started:.0f} seconds. The report is at {report_path}"
    )


if __name__ == "__main__":
    for _stream in (sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            _stream.reconfigure(encoding="utf-8", errors="replace")
    main()

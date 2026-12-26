"""Tests for how pipeline.py builds its steps. Run with: python -m tests.test_pipeline

Nothing here starts a subprocess.
"""

import json
import os
import tempfile
from pathlib import Path

from pipeline import build_steps, parse_args, shown


def test_build_steps_full_run() -> None:
    steps = build_steps(parse_args(["--cookies", "c.txt", "--limit", "500", "--open"]))
    by_label = dict(steps)
    assert [label for label, _ in steps] == ["scrape", "tally", "report"]
    assert by_label["scrape"] == ["tiktok_post_scraper.py", "--cookies", "c.txt", "--limit", "500"]
    assert by_label["report"] == ["post_processing/report.py", "--open"]


def test_build_steps_skip_scrape() -> None:
    steps = build_steps(parse_args(["--skip-scrape"]))
    assert [label for label, _ in steps] == ["tally", "report"]


def test_build_steps_label_goes_to_the_tally() -> None:
    steps = dict(build_steps(parse_args(["--skip-scrape", "--label"])))
    assert steps["tally"] == ["post_processing/post_data_collection.py", "--label"]


def test_build_steps_minimal_has_no_optional_flags() -> None:
    steps = dict(build_steps(parse_args([])))
    assert steps["scrape"] == ["tiktok_post_scraper.py"]
    assert steps["report"] == ["post_processing/report.py"]


def test_cookie_file_path_survives_the_change_of_folder() -> None:
    # The steps run from the repo root, so a path relative to where you are would break.
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / "cookies.txt").write_text("a=b", encoding="utf-8")
        here = Path.cwd()
        os.chdir(tmp)
        try:
            scrape = dict(build_steps(parse_args(["--cookies", "cookies.txt"])))["scrape"]
            expected = str(Path("cookies.txt").resolve())
        finally:
            os.chdir(here)
        assert scrape == ["tiktok_post_scraper.py", "--cookies", expected]


def test_shown_hides_the_cookie_value() -> None:
    assert shown(["tiktok_post_scraper.py", "--cookies", "sessionid=secret", "--verbose"]) == (
        "tiktok_post_scraper.py --cookies <cookies> --verbose"
    )


def test_shown_masks_equals_repeated_and_trailing_cookies() -> None:
    assert shown(["tiktok_post_scraper.py", "--cookies=sessionid=secret", "--verbose"]) == (
        "tiktok_post_scraper.py --cookies=<cookies> --verbose"
    )
    assert shown(["tiktok_post_scraper.py", "--cookies", "a=1", "--cookies", "b=2"]) == (
        "tiktok_post_scraper.py --cookies <cookies> --cookies <cookies>"
    )
    assert shown(["tiktok_post_scraper.py", "--cookies"]) == "tiktok_post_scraper.py --cookies"
    assert shown(["tiktok_post_scraper.py", "--proxy", "http://user:p#w@proxy.local:8080"]) == (
        "tiktok_post_scraper.py --proxy <proxy>"
    )
    assert shown(["tiktok_post_scraper.py", "--proxy=user:pw@proxy.local:8080"]) == (
        "tiktok_post_scraper.py --proxy=<proxy>"
    )


def test_prepare_subprocess_call_moves_raw_cookie_header_to_env() -> None:
    from pipeline import _prepare_subprocess_call

    args, env = _prepare_subprocess_call(
        [
            "tiktok_post_scraper.py",
            "--cookies",
            "sessionid=secret; ttwid=abc",
            "--proxy",
            "http://u:p@proxy.local:8080",
        ]
    )
    assert args == ["tiktok_post_scraper.py"]
    assert env["TIKTOK_COOKIE"] == "sessionid=secret; ttwid=abc"
    assert env["TIKTOK_PROXY"] == "http://u:p@proxy.local:8080"

    file_args, _ = _prepare_subprocess_call(["tiktok_post_scraper.py", "--cookies", "cookies.txt"])
    assert file_args == ["tiktok_post_scraper.py", "--cookies", "cookies.txt"]


def test_include_export_forwards_input_to_tally() -> None:
    steps = dict(
        build_steps(parse_args(["--skip-scrape", "--input", "export.zip", "--include-export"]))
    )
    assert "--export" in steps["tally"]
    assert "--include-export" in steps["report"]


def test_parse_args_rejects_invalid_limit_and_forwards_flags() -> None:
    try:
        parse_args(["--limit", "0"])
    except SystemExit as exc:
        assert exc.code == 2
    else:
        raise AssertionError("--limit 0 should fail argument parsing")

    steps = dict(
        build_steps(
            parse_args(
                [
                    "--source",
                    "likes,favorites",
                    "--since",
                    "2026-01-01",
                    "--tz",
                    "UTC-5",
                    "--sqlite",
                    "--top-n",
                    "25",
                    "--verbose",
                ]
            )
        )
    )
    assert "--source" in steps["scrape"] and "likes,favorites" in steps["scrape"]
    assert "--since" in steps["scrape"] and "--verbose" in steps["scrape"]
    assert "--tz" in steps["tally"] and "--sqlite" in steps["tally"]
    assert "--top-n" in steps["report"] and "25" in steps["report"]


def test_export_only_skips_scrape_and_discovers_zip() -> None:
    import zipfile

    from pipeline import discover_cookies, discover_export, run_doctor

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        zpath = root / "TikTok_Data_2026.zip"
        export = {
            "Activity": {
                "Like List": {
                    "ItemFavoriteList": [
                        {"Date": "2026-01-02 10:00:00", "Link": "https://x/video/111/"},
                        {"Date": "2026-01-01 10:00:00", "Link": "https://x/video/222/"},
                    ]
                }
            }
        }
        with zipfile.ZipFile(zpath, "w") as zf:
            zf.writestr("user_data_tiktok.json", json.dumps(export))
        (root / "cookies.txt").write_text("sessionid=abc", encoding="utf-8")
        assert discover_export((root,)) == zpath.resolve()
        assert discover_cookies((root,)) == (root / "cookies.txt").resolve()

        # Run --doctor offline against synthetic export + cookies + output-dir.
        rc = run_doctor(
            parse_args(
                [
                    "--doctor",
                    "--export",
                    str(zpath),
                    "--cookies",
                    str(root / "cookies.txt"),
                    "--output-dir",
                    str(root / "work"),
                    "--limit",
                    "1",
                ]
            )
        )
        assert rc == 0

    steps = build_steps(parse_args(["--export-only", "--input", "export.zip"]))
    assert [label for label, _ in steps] == ["tally", "report"]
    assert "--export-only" in dict(steps)["tally"]
    assert "--include-export" in dict(steps)["report"]


def test_redteam_pipeline_output_isolation_proxy_tz_and_cookie_header() -> None:
    from pipeline import _prepare_subprocess_call, _validate_proxy_string, _validate_tz_name

    # 1. Raw cookie header ending in .txt moves to env var, not child argv.
    c_args, c_env = _prepare_subprocess_call(
        ["tiktok_post_scraper.py", "--cookies", "sessionid=SECRET; filename=export.txt"]
    )
    assert c_args == ["tiktok_post_scraper.py"]
    assert c_env["TIKTOK_COOKIE"] == "sessionid=SECRET; filename=export.txt"

    # 2. Strict proxy & timezone validation.
    assert _validate_proxy_string("http://user:MyPass#123@proxy.local:8080") is not None
    assert _validate_proxy_string("http://") is not None
    assert _validate_proxy_string("http://proxy.local:8080") is None
    assert _validate_tz_name("America/Toronto") is True
    assert _validate_tz_name("local") is True
    assert _validate_tz_name("UTC-5") is True
    assert _validate_tz_name("Mars/Olympus_Mons") is False

    # 3. --output-dir isolates report output too and resolves relative to CWD, not ROOT.
    with tempfile.TemporaryDirectory() as tmp:
        here = Path.cwd()
        os.chdir(tmp)
        try:
            steps = dict(build_steps(parse_args(["--skip-scrape", "--output-dir", "scraper_data"])))
            expected_dir = (Path(tmp) / "scraper_data").resolve()
            assert str(expected_dir / "post_processing") in steps["tally"]
            assert "--output" in steps["report"]
            assert str(expected_dir / "activity_report.html") in steps["report"]
        finally:
            os.chdir(here)

    # 4. --label-dry-run forwards --dry-run and skips report step.
    dry_steps = build_steps(parse_args(["--skip-scrape", "--label-dry-run"]))
    assert [lbl for lbl, _ in dry_steps] == ["tally"]
    assert "--dry-run" in dict(dry_steps)["tally"] and "--label" in dict(dry_steps)["tally"]


if __name__ == "__main__":
    for _name, _case in sorted(globals().items()):
        if _name.startswith("test_"):
            _case()
            print(f"ok  {_name}")
    print("all passed")

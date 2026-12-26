"""Tests for the HTML report, all offline. Run with: python -m tests.test_report"""

import json
import tempfile
from pathlib import Path

from post_processing.report import _top_items, build_html, generate, main


def _fixture(root: Path) -> Path:
    counts = root / "counts"
    counts.mkdir(parents=True)
    tables = {
        "uniqueId.json": {"chef": 12, "<script>": 3},
        "verified.json": {"true": 9, "false": 6},
        "locationCreated.json": {"Unknown": 11, "US": 3, "CA": 1},
        "diversificationLabels.json": {"Cooking": 12, "Music": 3},
        "topic.json": {"Cooking": 6, "#bagel": 3, "People and Personal Accounts": 9},
        "detail.json": {"Sourdough": 2},
    }
    for name, table in tables.items():
        (counts / name).write_text(json.dumps(table), encoding="utf-8")
    return counts


def test_top_items_sorts_and_limits() -> None:
    assert _top_items({"a": 1, "b": 5, "c": 3, "": 9}, limit=2) == [("b", 5), ("c", 3)]
    assert _top_items(None) == []


def test_build_html_none_when_no_data() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        assert build_html(root / "counts") is None


def test_build_html_has_sections_and_escapes() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        page = build_html(_fixture(Path(tmp)))
    assert page is not None
    for heading in (
        "Top Topics",
        "Specific Interests",
        "Top Creators",
        "Content Categories",
        "Locations",
    ):
        assert f"<h2>{heading}</h2>" in page
    assert '<div class="num">15</div>' in page  # 9 verified and 6 not
    assert '<div class="num">60%</div>' in page
    assert "People and Personal Accounts" not in page
    assert "<script>" not in page
    assert "&lt;script&gt;" in page


def test_top_location_skips_unknown() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        page = build_html(_fixture(Path(tmp)))
    assert page is not None
    assert '<div class="num">US</div><div class="lbl">top location</div>' in page


def test_topics_and_categories_show_a_share_of_posts() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        page = build_html(_fixture(Path(tmp)))
    assert page is not None
    assert '<span class="count">6 · 40.0%</span>' in page
    assert '<span class="count">12 · 80.0%</span>' in page


def test_generate_writes_file() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "out" / "activity_report.html"
        assert generate(_fixture(Path(tmp)), out, open_browser=False) is True
        assert out.read_text(encoding="utf-8").startswith("<!doctype html>")


def test_empty_report_exits_with_1() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        try:
            main(["--counts-dir", str(root / "c"), "--output", str(root / "report.html")])
        except SystemExit as exc:
            assert exc.code == 1
        else:
            raise AssertionError("an empty report should exit with 1")
        assert not (root / "report.html").exists()


def test_build_html_resilient_to_non_dict_and_detail_only() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        counts = Path(tmp) / "counts"
        counts.mkdir()
        (counts / "topic.json").write_text("[1, 2, 3]", encoding="utf-8")
        (counts / "uniqueId.json").write_text("null", encoding="utf-8")
        (counts / "detail.json").write_text(
            json.dumps({"Sourdough": 4, "Bad": None}), encoding="utf-8"
        )
        page = build_html(counts)
    assert page is not None
    assert "<h2>Specific Interests</h2>" in page
    assert "Sourdough" in page
    assert "posts analyzed" not in page  # no broken '0 posts analyzed' card


def test_build_html_escapes_script_breakout_in_embedded_json() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        counts = Path(tmp) / "counts"
        counts.mkdir()
        payload = "</script><img src=x onerror=alert(1)>"
        (counts / "hashtagName.json").write_text(json.dumps({payload: 5}), encoding="utf-8")
        page = build_html(counts)
    assert page is not None
    assert "</script><img" not in page
    assert "\\u003c/script\\u003e" in page


def test_build_html_renders_analytics_svg_and_opt_in_export() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        counts = _fixture(root)
        analytics = {
            "timezone": "UTC-5",
            "overview": {
                "totalPosts": 15,
                "totalDurationSeconds": 3660,
                "medianPlays": 250000,
                "favoritePct": 20.0,
                "dateMin": "2026-01-01",
                "dateMax": "2026-03-01",
            },
            "classificationCoverage": {
                "tagCoveragePct": 85.5,
                "uniqueUnlabelledTags": 3,
                "topUnlabelledTags": [{"tag": "zzqx", "count": 2}],
            },
            "temporal": {
                "likesByMonth": {"2026-01": 5, "2026-02": 10},
                "activityHeatmap": [
                    [1 if (d == 0 and h == 21) else 0 for h in range(24)] for d in range(7)
                ],
                "topicEvolution": {"months": ["2026-01", "2026-02"], "series": {"Cooking": [2, 4]}},
                "bingeSessions": {
                    "longestDailyStreak": 4,
                    "maxLikesInSession": 6,
                    "lateNightPct": 12.5,
                },
            },
            "highlights": {
                "mostViral": {
                    "id": "7400543367504858373",
                    "author": "chef",
                    "desc": "Best bagel",
                    "plays": 900000,
                }
            },
            "exportActivity": {
                "counts": {"watches": 100, "searches": 12, "comments": 3, "shares": 2},
                "topSearches": [{"query": "sourdough", "count": 5}],
                "social": {
                    "following": 50,
                    "followers": 20,
                    "mutuals": 10,
                    "topUnfollowedLikedCreators": [],
                },
            },
        }
        (root / "analytics_summary.json").write_text(json.dumps(analytics), encoding="utf-8")

        default_page = build_html(counts)
        assert default_page is not None
        assert "Time &amp; Habits" in default_page
        assert "Post Highlights" in default_page
        assert "Hashtag Topic Coverage: 85.5%" in default_page
        assert "Top Search Queries" not in default_page  # private export hidden by default

        with_export = build_html(counts, include_export=True)
        assert with_export is not None
        assert "Top Search Queries" in with_export
        assert "sourdough" in with_export


def test_report_js_syntax_single_pass_xss_top_n_and_export_only_override() -> None:
    import re
    import shutil
    import subprocess

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        counts = _fixture(root)
        # Craft a sound title containing template markers to verify single-pass substitution.
        (counts / "sound.json").write_text(
            json.dumps({"__REPORT_DATA__ onmouseover=alert(1)": 3}), encoding="utf-8"
        )
        # 600 hashtags to verify true total (600) vs embedded cap (500) and --top-n 25.
        (counts / "hashtagName.json").write_text(
            json.dumps({f"tag{i}": 600 - i for i in range(600)}), encoding="utf-8"
        )
        page = build_html(counts, top_n=25)
        assert page is not None
        assert 'lines.join("\\n")' in page
        assert "script-src 'sha256-" in page
        assert "__REPORT_DATA__ onmouseover=alert(1)" in page
        assert '"defaultLimit": 25' in page
        assert '"totalRows": 600' in page
        assert "Showing 25 of 600" in page

        # Validate extracted inline JS with Node when available.
        node = shutil.which("node")
        if node:
            m = re.search(r'<script type="text/javascript">(.*?)</script>', page, flags=re.S)
            assert m is not None
            js_file = root / "check.js"
            js_file.write_text(m.group(1), encoding="utf-8")
            res = subprocess.run([node, "--check", str(js_file)], capture_output=True, text=True)
            assert res.returncode == 0, f"JS syntax error: {res.stderr}"

        # Export-only analytics (totalPosts=0 + exportActivity) must override stale count tables.
        export_only = {
            "overview": {"totalPosts": 0},
            "exportActivity": {
                "counts": {"watches": 50, "searches": 5, "comments": 1, "shares": 0},
                "topSearches": [{"query": "coffee", "count": 5}],
                "social": {
                    "following": 10,
                    "followers": 4,
                    "mutuals": 2,
                    "topUnfollowedLikedCreators": [],
                },
            },
        }
        (root / "analytics_summary.json").write_text(json.dumps(export_only), encoding="utf-8")
        eo_page = build_html(counts)
        assert eo_page is not None
        assert "Top Search Queries" in eo_page
        assert "Top Creators" not in eo_page


def test_report_resilient_to_malformed_analytics_and_edge_cases() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        counts = _fixture(root)
        # Negative verified count ignored; only Unknown creators doesn't link @Unknown.
        (counts / "verified.json").write_text(
            json.dumps({"true": -2, "false": 5}), encoding="utf-8"
        )
        (counts / "uniqueId.json").write_text(json.dumps({"Unknown": 5}), encoding="utf-8")
        # Malformed sub-fields across every analytics block must never raise.
        bad_analytics = {
            "overview": {"totalPosts": "not_int"},
            "temporal": {
                "likesByMonth": {"2026-01": "bad"},
                "activityHeatmap": [["x"] * 24 for _ in range(7)],
                "topicEvolution": ["not", "a", "dict"],
                "contentAgeLag": ["bad"],
            },
            "highlights": {"mostViral": {"id": "123", "plays": "9999"}},
            "topCreatorsTable": 123,
            "classificationCoverage": {"tagCoveragePct": "NaN%"},
            "cooccurrence": ["bad"],
            "exportActivity": {"topSearches": [{"query": "cats"}]},
        }
        (root / "analytics_summary.json").write_text(json.dumps(bad_analytics), encoding="utf-8")
        page = build_html(counts, top_n=50, include_export=True)
        assert page is not None
        assert "https://www.tiktok.com/@Unknown" not in page
        assert "0 different creators" not in page
        assert "-67%" not in page
        # Button deduplication: top_n=50 should not render duplicate Top 50 buttons.
        assert page.count(">Top 50</button>") <= 1

        # Mentions-only directory still generates a valid report.
        only_m = root / "only_mentions"
        only_m.mkdir()
        (only_m / "mentions.json").write_text(json.dumps({"alice": 4}), encoding="utf-8")
        m_page = build_html(only_m)
        assert m_page is not None and "Top Mentions" in m_page and 'data-csv="mentions"' in m_page


if __name__ == "__main__":
    for _name, _case in sorted(globals().items()):
        if _name.startswith("test_"):
            _case()
            print(f"ok  {_name}")
    print("all passed")

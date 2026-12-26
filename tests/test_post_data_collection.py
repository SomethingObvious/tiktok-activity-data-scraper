"""Tests for the counting step, all offline. Run with: python -m tests.test_post_data_collection"""

import csv
import json
import os
import tempfile
from collections import Counter
from pathlib import Path
from unittest import mock

import httpx

from post_processing.post_data_collection import (
    FILLER,
    TOPICS_FILE,
    ask_model,
    count_frequencies,
    label_for,
    label_unknown,
    load_topics,
    main,
)

TOPICS = {
    "dogs": ("Dogs", ""),
    "dog": ("Dogs", ""),
    "goldenretriever": ("Dogs", "Golden Retriever"),
    "realestate": ("Real Estate", ""),
    "makeup": ("Makeup", ""),
    "chicago": ("Chicago", ""),
    "hairstylist": ("Hair", ""),
    "fyp": (FILLER, ""),
    "love": (FILLER, ""),
}


def topic_for(tag: str) -> str | None:
    label = label_for(tag, TOPICS)
    return label[0] if label else None


POSTS = [
    {
        "id": "1",
        "author": {"uniqueId": "chef", "verified": True},
        "locationCreated": "CA",
        "diversificationLabels": ["Cooking", "Food"],
        "suggestedWords": ["bagel"],
        "contents": [
            {"textExtra": [{"hashtagName": "Bagel"}, {"hashtagName": "bagel"}, {"hashtagName": ""}]}
        ],
    },
    # The scraper writes null for anything the post didn't have.
    {
        "id": "2",
        "author": {"uniqueId": None, "verified": None},
        "locationCreated": None,
        "diversificationLabels": None,
        "suggestedWords": None,
        "contents": None,
    },
    {"id": "3", "author": None, "contents": [{"textExtra": [{"hashtagName": "bagel"}]}]},
]


def test_count_frequencies_turns_nulls_into_unknown() -> None:
    counts = count_frequencies(POSTS)
    assert counts["uniqueId"] == {"chef": 1, "Unknown": 2}
    assert counts["verified"] == {True: 1, False: 2}
    assert counts["locationCreated"] == {"CA": 1, "Unknown": 2}
    assert counts["diversificationLabels"] == {"Cooking": 1, "Food": 1}


def test_count_frequencies_counts_a_hashtag_once_per_post() -> None:
    # #Bagel and #bagel are one tag on TikTok, and the empty name is an @mention.
    assert count_frequencies(POSTS)["hashtagName"] == {"bagel": 2}


def test_topic_for_knows_variants_and_run_together_tags() -> None:
    assert topic_for("dogs") == "Dogs"
    assert topic_for("Dogs\u2022") == "Dogs"
    assert topic_for("dogsoftiktok") == "Dogs"
    assert topic_for("dogtok") == "Dogs"
    assert topic_for("makeuptips") == "Makeup"
    assert topic_for("dubairealestate") == "Real Estate"
    # The longest known piece wins, and an ending counts as much as a start.
    assert topic_for("chicagohairstylist") == "Hair"
    # A longer tag keeps the detail of the one it was built on.
    assert label_for("goldenretrieverpuppy", TOPICS) == ("Dogs", "Golden Retriever")


def test_topic_for_filler_and_unknown_tags() -> None:
    assert topic_for("fyp") == FILLER
    assert topic_for("fyppppppppp") == FILLER
    assert topic_for("foryoupagee") == FILLER
    # A filler piece doesn't make the whole tag filler, and doesn't hide a real one.
    assert topic_for("homielove") is None
    assert topic_for("lovedogs") == "Dogs"
    assert topic_for("cardio") is None
    assert topic_for("") is None


def test_count_frequencies_counts_a_topic_once_per_post() -> None:
    posts = [
        {"contents": [{"textExtra": [{"hashtagName": n} for n in ("dog", "dogs", "fyp", "rizz")]}]},
        {"contents": [{"textExtra": [{"hashtagName": n} for n in ("dogtok", "goldenretriever")]}]},
    ]
    counts = count_frequencies(posts, TOPICS)
    assert counts["topic"] == {"Dogs": 2, "#rizz": 1}
    assert counts["detail"] == {"Golden Retriever": 1}
    assert counts["unlabelled"] == {"rizz": 1}
    assert counts["hashtagName"] == {
        "dog": 1,
        "dogs": 1,
        "rizz": 1,
        "dogtok": 1,
        "goldenretriever": 1,
    }


def test_shipped_topic_table_is_clean() -> None:
    topics = load_topics(TOPICS_FILE)
    assert len(topics) > 50000
    assert all(key == key.lower() and key.strip() == key and key for key in topics)
    assert topics["gymtok"][0] == "Fitness"
    assert topics["goldenretriever"] == ("Dogs", "Golden Retriever")
    assert topics["fyp"] == (FILLER, "")
    assert topics["2024"] == (FILLER, "")
    assert topics["vanderpumprules"] == ("Reality TV", "Vanderpump Rules")


def test_later_tables_win_and_blank_topics_are_skipped() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        shipped, mine = Path(tmp) / "a.csv", Path(tmp) / "b.csv"
        shipped.write_text("tag,topic,detail\ndogs,Dogs,\nrizz,Comedy,\n", encoding="utf-8")
        mine.write_text(
            "tag,topic,detail,posts\nRizz,Relationships,Rizz,4\nsza,,,9\n", encoding="utf-8-sig"
        )
        topics = load_topics(shipped, mine)
    assert topics == {"dogs": ("Dogs", ""), "rizz": ("Relationships", "Rizz")}


def test_main_writes_both_kinds_of_table() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "post_data.json").write_text(json.dumps(POSTS), encoding="utf-8")
        main(["--input", str(root / "post_data.json"), "--output-dir", str(root / "out")])
        verified_json = json.loads(
            (root / "out" / "json_output_directory" / "verified.json").read_text(encoding="utf-8")
        )
        verified_txt = (root / "out" / "output_directory" / "verified.txt").read_text(
            encoding="utf-8"
        )
    assert verified_json == {"false": 2, "true": 1}
    assert verified_txt == "False: 2\nTrue: 1\n"


def test_main_writes_one_csv_row_per_post() -> None:
    post = {
        **POSTS[0],
        "desc": "line one\nline two café",
        "createTime": 1723073280,
        "likedAt": "2024-08-08 00:00:00",
        "stats": {"playCount": 900, "diggCount": 10},
    }
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "post_data.json").write_text(json.dumps([post, POSTS[1]]), encoding="utf-8")
        main(["--input", str(root / "post_data.json"), "--output-dir", str(root)])
        with (root / "posts.csv").open(encoding="utf-8-sig", newline="") as file:
            rows = list(csv.DictReader(file))
    assert len(rows) == 2
    assert rows[0]["url"] == "https://www.tiktok.com/@chef/video/1"
    assert rows[0]["createTime"] == "2024-08-07 23:28:00"
    assert rows[0]["likedAt"] == "2024-08-08 00:00:00"
    assert rows[0]["desc"] == "line one\nline two café"
    assert rows[0]["hashtags"] == "bagel"
    assert rows[0]["labels"] == "Cooking|Food"
    assert (rows[0]["plays"], rows[0]["likes"], rows[0]["shares"]) == ("900", "10", "")
    assert rows[1]["url"] == "https://www.tiktok.com/@i/video/2"


def test_main_uses_my_topics_and_lists_what_is_left() -> None:
    post = {"contents": [{"textExtra": [{"hashtagName": n} for n in ("bagel", "zzqx", "fyp")]}]}
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "post_data.json").write_text(json.dumps([post, post]), encoding="utf-8")
        (root / "mine.csv").write_text("tag,topic,detail\nbagel,Baking,Bagel\n", encoding="utf-8")
        topics = ["--topics", str(TOPICS_FILE), str(root / "mine.csv")]
        main(["--input", str(root / "post_data.json"), "--output-dir", str(root), *topics])
        with (root / "posts.csv").open(encoding="utf-8-sig", newline="") as file:
            row = next(csv.DictReader(file))
        left = (root / "unlabelled_tags.csv").read_text(encoding="utf-8-sig")
    assert (row["topics"], row["details"]) == ("Baking|#zzqx", "Bagel")
    assert left == "tag,topic,detail,posts\nzzqx,,,2\n"


def test_label_unknown_keeps_valid_answers_and_saves_them() -> None:
    posts = [{"contents": [{"textExtra": [{"hashtagName": n} for n in ("pupcup", "dogs", "fyp")]}]}]
    asked = []

    def ask(system: str, text: str) -> str:
        asked.append((system, text))
        # One good row, a FILLER with a stray detail, a made-up topic and a tag nobody asked about.
        return "pupcup\tDogs\tPuppuccino\nwhatever\tFILLER\tx\nzzqx\tNot A Topic\t\nother\tDogs\t\n"

    unknown = Counter({"pupcup": 3, "whatever": 1, "zzqx": 1})
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "my_topics.csv"
        path.write_text("tag,topic,detail\nbagel,Baking,Bagel", encoding="utf-8")
        found = label_unknown(unknown, posts, TOPICS, path, ask)
        saved = load_topics(path)
    assert found == {"pupcup": ("Dogs", "Puppuccino"), "whatever": (FILLER, "")}
    assert saved == {"bagel": ("Baking", "Bagel"), **found}
    system, text = asked[0]
    assert "\nDogs\n" in system and "\nFILLER\n" not in system
    assert text.splitlines()[0] == "pupcup\tseen with: dogs"


def test_ask_model_talks_to_any_chat_completions_server() -> None:
    sent = []

    def server(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        if json.loads(request.content)["messages"][1]["content"] == "break":
            return httpx.Response(500, text="down")
        return httpx.Response(200, json={"choices": [{"message": {"content": "dogs\tDogs\t"}}]})

    client = httpx.Client(transport=httpx.MockTransport(server))
    settings = {"LABEL_BASE_URL": "http://localhost:11434/v1/", "LABEL_MODEL": "llama3.2"}
    for key in ({}, {"LABEL_API_KEY": "secret"}):
        with mock.patch.dict(os.environ, settings | key, clear=True):
            ask = ask_model(client)
            assert ask("the rules", "dogs") == "dogs\tDogs\t"
            assert ask("the rules", "break") is None
    first, _, keyed, _ = sent
    body = json.loads(first.content)
    assert str(first.url) == "http://localhost:11434/v1/chat/completions"
    assert body["model"] == "llama3.2"
    assert [m["role"] for m in body["messages"]] == ["system", "user"]
    assert "authorization" not in first.headers
    assert keyed.headers["authorization"] == "Bearer secret"


def test_label_unknown_stops_when_the_model_does() -> None:
    unknown = Counter({f"tag{i}": 1 for i in range(250)})
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "my_topics.csv"
        assert label_unknown(unknown, [], TOPICS, path, lambda _s, _t: None) == {}
        assert not path.exists() or load_topics(path) == {}


def test_hashtags_of_reads_top_level_challenges_desc_and_mentions() -> None:
    from post_processing.post_data_collection import hashtags_of, mentions_of

    p1 = {
        "contents": None,
        "textExtra": [{"hashtagName": "Café"}, {"userUniqueId": "ChefOne"}],
        "challenges": [{"title": "Baking"}],
    }
    assert hashtags_of(p1) == ["café", "baking"]
    assert mentions_of(p1) == ["chefone"]

    p2 = {"desc": "Made with @friend #Sourdough #bread"}
    assert hashtags_of(p2) == ["sourdough", "bread"]
    assert mentions_of(p2) == ["friend"]


def test_label_for_regression_suite_against_shipped_table() -> None:
    topics = load_topics(TOPICS_FILE)
    cases = [
        ("dog_lover", "Dogs"),
        ("golden_retriever", "Dogs"),
        ("goldenretrieverpuppy", "Dogs"),
        ("ramenlover", "Asian Food"),
        ("studyguide", "Studying"),
        ("fypdogs", "Dogs"),
        ("viralrecipes", "Cooking"),
        ("trending2025", FILLER),
        ("trending2026", FILLER),
        ("trendqzxw", FILLER),
        ("café", "Coffee Shops and Cafes"),
        ("10K?", "Content Creation"),
        ("R&B", "R&B"),
        ("elden_ring", "Video Games"),
        ("anthropic", "Artificial Intelligence"),
        ("claude", "Artificial Intelligence"),
        ("balatro", "Video Games"),
        ("blackmythwukong", "Video Games"),
        ("haaland", "Football (Soccer)"),
        ("refactoring", None),
        ("tinkering", None),
        ("deadline", None),
        ("stemcell", None),
        ("overclock", None),
        ("darkmode", None),
        ("roadmap", None),
        ("atlas", None),
        ("discuss", None),
        ("compass", None),
        ("fyodor", None),
        ("shadowban", FILLER),
    ]
    for tag, expected in cases:
        got = label_for(tag, topics)
        got_topic = got[0] if got else None
        assert got_topic == expected, f"{tag}: expected {expected!r}, got {got!r}"


def test_shipped_topics_table_invariants() -> None:
    import re
    from collections import defaultdict

    topics = load_topics(TOPICS_FILE)
    assert len(topics) > 50300
    by_norm: dict[tuple[str, str], set[str]] = defaultdict(set)
    for tag, (topic, detail) in topics.items():
        if topic == FILLER:
            assert detail == "", f"FILLER tag {tag!r} has detail {detail!r}"
        if detail:
            by_norm[(topic, re.sub(r"[\W_]+", "", detail.lower()))].add(detail)
    dups = {k: v for k, v in by_norm.items() if len(v) > 1}
    assert not dups, f"Within-topic detail duplicates: {dups}"


def test_filler_detail_never_leaks_and_multi_signal_classifies_zero_hashtag_posts() -> None:
    from post_processing.post_data_collection import TopicMatcher, classify_post_extended, labels_of

    dirty_topics = {"fyp": (FILLER, "Should Not Leak"), "dogs": ("Dogs", "")}
    assert labels_of({"contents": [{"textExtra": [{"hashtagName": "fyp"}]}]}, dirty_topics) == (
        [],
        [],
    )

    matcher = TopicMatcher(load_topics(TOPICS_FILE))
    post_div = {"id": "10", "diversificationLabels": ["Cooking"], "contents": []}
    topics_out, _, source = classify_post_extended(post_div, matcher)
    assert topics_out == ["Cooking"] and source == "diversification"

    post_poi = {"id": "11", "poi": {"category": "Coffee Shop"}, "contents": []}
    topics_out, _, source = classify_post_extended(post_poi, matcher)
    assert topics_out == ["Coffee Shops and Cafes"] and source == "entity"

    post_cap = {"id": "12", "desc": "My golden retriever loves walks", "contents": []}
    topics_out, details_out, source = classify_post_extended(post_cap, matcher)
    assert "Dogs" in topics_out and "Golden Retriever" in details_out and source == "caption"


def test_parse_labels_handles_think_blocks_fences_and_pipes() -> None:
    from post_processing.post_data_collection import parse_labels

    reply = (
        "<think>reasoning here</think>\n```tsv\n"
        "- #PupCup \t dogs \t Puppuccino\n"
        "zzqx | FILLER | stray\n"
        "```\n"
    )
    parsed = parse_labels(reply, ["pupcup", "zzqx"], {"Dogs"})
    assert parsed == {"pupcup": ("Dogs", "Puppuccino"), "zzqx": (FILLER, "")}


def test_ask_model_does_not_leak_vendor_key_to_third_party_host() -> None:
    sent: list[httpx.Request] = []

    def server(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    client = httpx.Client(transport=httpx.MockTransport(server))
    for bad_url in ("http://192.168.1.50:11434/v1", "http://api.anthropic.com/v1"):
        env_bad = {
            "LABEL_BASE_URL": bad_url,
            "ANTHROPIC_API_KEY": "sk-ant-secret",
            "OPENAI_API_KEY": "sk-openai-secret",
        }
        with mock.patch.dict(os.environ, env_bad, clear=True):
            ask = ask_model(client)
            assert ask("sys", "user") == "ok"
    assert "authorization" not in sent[0].headers
    assert "authorization" not in sent[1].headers  # refuses cleartext HTTP even for official host

    env_anthropic = {
        "LABEL_BASE_URL": "https://api.anthropic.com/v1",
        "ANTHROPIC_API_KEY": "sk-ant-secret",
    }
    with mock.patch.dict(os.environ, env_anthropic, clear=True):
        ask = ask_model(client)
        assert ask("sys", "user") == "ok"
    assert sent[2].headers["authorization"] == "Bearer sk-ant-secret"


def test_resolve_tz_handles_invalid_and_out_of_range_values() -> None:
    from post_processing.post_data_collection import _resolve_tz

    _, label = _resolve_tz("UTC-5")
    assert label == "UTC-5"
    for bad in ("../etc/passwd", "/abs/path", "+15", "UTC+99"):
        _, fallback = _resolve_tz(bad)
        assert fallback == "UTC"


def test_main_sqlite_excel_safe_and_export_only() -> None:
    import sqlite3

    post = {
        "id": "500",
        "desc": "@friend =SUM(1,2)",
        "createTime": 1723073280,
        "likedAt": "2024-08-08 01:00:00",
        "author": {
            "uniqueId": "chef",
            "nickname": '=HYPERLINK("http://evil","x")',
            "verified": True,
            "followerCount": 50000,
        },
        "stats": {"playCount": 10000, "diggCount": 1200, "collectCount": 300},
        "music": {"title": "Beat", "authorName": "DJ", "original": True},
        "video": {"duration": 25},
        "contents": [{"textExtra": [{"hashtagName": "cooking"}]}],
    }
    export = {
        "Your Activity": {
            "Watch History": {
                "VideoList": [{"Date": "2024-08-08 01:00:00", "Link": "https://x/video/500"}]
            },
            "Search History": {
                "SearchList": [{"Date": "2024-08-08 01:05:00", "SearchTerm": "pasta"}]
            },
            "Following": {"Following": [{"Date": "2024-01-01 00:00:00", "UserName": "other"}]},
        }
    }
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "post_data.json").write_text(json.dumps([post]), encoding="utf-8")
        (root / "export.json").write_text(json.dumps(export), encoding="utf-8")
        main(
            [
                "--input",
                str(root / "post_data.json"),
                "--output-dir",
                str(root / "out"),
                "--export",
                str(root / "export.json"),
                "--excel-safe",
                "--sqlite",
                "--tz",
                "UTC-5",
            ]
        )
        with (root / "out" / "posts.csv").open(encoding="utf-8-sig", newline="") as file:
            row = next(csv.DictReader(file))
        assert row["desc"].startswith("'@friend")
        summary = json.loads((root / "out" / "analytics_summary.json").read_text(encoding="utf-8"))
        assert summary["overview"]["totalPosts"] == 1
        assert summary["exportActivity"]["counts"]["searches"] == 1
        assert (root / "out" / "creators.csv").is_file()
        with (root / "out" / "creators.csv").open(encoding="utf-8-sig", newline="") as file:
            creator_row = next(csv.DictReader(file))
        assert creator_row["nickname"].startswith("'=HYPERLINK")
        assert (root / "out" / "topics_summary.csv").is_file()
        conn = sqlite3.connect(root / "out" / "activity.db")
        try:
            assert conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0] == 1
            assert conn.execute("SELECT COUNT(*) FROM export_searches").fetchone()[0] == 1
        finally:
            conn.close()


def test_main_rejects_raw_export_passed_as_input() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "user_data_tiktok.json").write_text(
            json.dumps({"Activity": {"Like List": {}}}), encoding="utf-8"
        )
        try:
            main(
                ["--input", str(root / "user_data_tiktok.json"), "--output-dir", str(root / "out")]
            )
        except SystemExit as exc:
            assert exc.code == 1
        else:
            raise AssertionError("passing raw export to --input should exit with 1")


def test_diversification_and_poi_maps_and_matcher_hardening() -> None:
    from post_processing.diversification_map import (
        DIVERSIFICATION_TO_TOPIC,
        POI_CATEGORY_TO_TOPIC,
        map_poi_category,
    )
    from post_processing.post_data_collection import (
        TopicMatcher,
        append_topics,
        classify_post_extended,
        compute_analytics,
        hashtags_of,
        mentions_of,
    )

    topics = load_topics(TOPICS_FILE)
    valid_topics = {topic for topic, _ in topics.values()}
    for k, v in DIVERSIFICATION_TO_TOPIC.items():
        assert v in valid_topics, f"DIVERSIFICATION_TO_TOPIC[{k!r}] -> {v!r} missing in topics.csv"
    for k, v in POI_CATEGORY_TO_TOPIC.items():
        assert v in valid_topics, f"POI_CATEGORY_TO_TOPIC[{k!r}] -> {v!r} missing in topics.csv"

    assert map_poi_category("Barber Shop") == "Barbers and Haircuts"
    assert map_poi_category("Theme Park") == "Theme Parks"
    assert map_poi_category("Parking Lot") is None
    assert map_poi_category("Small Business") is None

    # Adjacent hashtags, emoji prefix, pure digit #1, trailing period on @mention.
    assert hashtags_of({"desc": "😂#cats#dogs rank #1"}) == ["cats", "dogs"]
    assert mentions_of({"desc": "Thanks @friend."}) == ["friend"]

    # Filler guards & year suffixes.
    assert label_for("forum", topics) != (FILLER, "")
    assert label_for("trendyol", topics) != (FILLER, "")
    assert label_for("dogs2025", topics) == ("Dogs", "")
    assert label_for("gym2026", topics) is not None and label_for("gym2026", topics)[0] == "Fitness"

    # Caption matcher doesn't mislabel ordinary English sentences.
    matcher = TopicMatcher(topics)
    assert matcher.match_phrase_text("The boys went out last night") == []
    assert matcher.match_phrase_text("What a good girl") == []

    # Name-only post falls through to diversificationLabels.
    name_post = {
        "id": "88",
        "contents": [{"textExtra": [{"hashtagName": "aaron"}]}],
        "diversificationLabels": ["Cooking"],
    }
    ext_t, _, src = classify_post_extended(name_post, matcher)
    assert ext_t == ["Cooking"] and src == "diversification"

    # Per-topic details stay with their own topic in topics_summary & missing months are filled.
    posts = [
        {
            "id": "1",
            "likedAt": "2025-01-15 10:00:00",
            "contents": [
                {"textExtra": [{"hashtagName": "goldenretriever"}, {"hashtagName": "baking"}]}
            ],
        },
        {
            "id": "2",
            "likedAt": "2025-03-15 10:00:00",
            "contents": [{"textExtra": [{"hashtagName": "dogs"}]}],
        },
    ]
    counts = count_frequencies(posts, topics, matcher=matcher)
    summary, _, topics_rows = compute_analytics(posts, counts, matcher)
    by_topic = {r["topic"]: r for r in topics_rows}
    assert "Golden Retriever" in by_topic["Dogs"]["topDetails"]
    assert "Golden Retriever" not in by_topic["Baking"]["topDetails"]
    assert list(summary["temporal"]["likesByMonth"]) == ["2025-01", "2025-02", "2025-03"]
    assert summary["temporal"]["likesByMonth"]["2025-02"] == 0

    # append_topics preserves blank-topic rows and extra columns, and refuses headerless files.
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / "my_topics.csv"
        p.write_text("tag,topic,detail,posts\nunlabelled_one,,,5\n", encoding="utf-8")
        append_topics(p, {"pupcup": ("Dogs", "Puppuccino")})
        raw_text = p.read_text(encoding="utf-8")
        assert "unlabelled_one,,,5" in raw_text
        assert "pupcup,Dogs,Puppuccino," in raw_text

        bad = Path(tmp) / "bad.csv"
        bad.write_text("dogs,Dogs,\n", encoding="utf-8")
        try:
            append_topics(bad, {"cat": ("Cats", "")})
        except ValueError as exc:
            assert "header" in str(exc)
        else:
            raise AssertionError("headerless file should raise ValueError")

        # Semicolon-delimited CSV keeps semicolons on append so labels reload cleanly.
        semi = Path(tmp) / "semi.csv"
        semi.write_text("tag;topic;detail\ndogs;Dogs;\n", encoding="utf-8")
        append_topics(semi, {"pupcup": ("Dogs", "Puppuccino")})
        assert load_topics(semi) == {"dogs": ("Dogs", ""), "pupcup": ("Dogs", "Puppuccino")}

    # Non-ASCII API key is rejected cleanly without echoing it.
    client = httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(200)))
    with mock.patch.dict(os.environ, {"LABEL_API_KEY": "sk-secret…"}, clear=True):
        ask = ask_model(client)
        assert ask("sys", "user") is None

    # SQLite post_topics keeps each detail with its own topic.
    import sqlite3

    from post_processing.post_data_collection import write_sqlite

    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "activity.db"
        multi_post = {
            "id": "999",
            "contents": [
                {"textExtra": [{"hashtagName": "goldenretriever"}, {"hashtagName": "bmw"}]}
            ],
        }
        write_sqlite([multi_post], [], matcher, db_path)
        conn = sqlite3.connect(db_path)
        try:
            rows_db = dict(conn.execute("SELECT topic, detail FROM post_topics").fetchall())
        finally:
            conn.close()
        assert rows_db.get("Dogs") == "Golden Retriever"
        assert "Golden Retriever" not in (rows_db.get("Cars") or "")


def test_ask_model_retries_529_and_persists_max_tokens() -> None:
    calls: list[dict] = []

    def server(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        calls.append(body)
        if "max_completion_tokens" in body:
            return httpx.Response(400, text="unknown parameter: max_completion_tokens")
        if len(calls) == 2:
            return httpx.Response(529, text="overloaded", headers={"Retry-After": "0"})
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    client = httpx.Client(transport=httpx.MockTransport(server))
    with mock.patch.dict(os.environ, {"LABEL_BASE_URL": "http://localhost:11434/v1"}, clear=True):
        ask = ask_model(client, retries=3)
        assert ask("sys", "batch1") == "ok"
        assert ask("sys", "batch2") == "ok"
    # Second batch goes straight to max_tokens without another 400.
    assert "max_tokens" in calls[-1] and "max_completion_tokens" not in calls[-1]


def test_redteam_type_chaos_security_multisource_and_append() -> None:
    from post_processing.diversification_map import map_diversification_label, map_poi_category
    from post_processing.post_data_collection import (
        TopicMatcher,
        _parse_iso_datetime,
        append_topics,
        compute_analytics,
        csv_row,
        parse_labels,
        write_sqlite,
        write_unlabelled,
    )

    # 1. Type-chaos resilience: scalar ints/lists/dicts in every field never crash.
    chaos_post = {
        "id": "chaos1",
        "desc": ["not", "a", "str"],
        "suggestedWords": 5,
        "contents": 42,
        "anchors": 123,
        "hashtags": "cats",
        "sources": "likes",
        "diversificationLabels": "Comedy",
        "author": {"uniqueId": ["bad"], "followerCount": [100], "verified": "false"},
        "video": {"duration": [30]},
        "music": {"title": ["song"]},
        "textLanguage": ["en"],
        "locationCreated": {"country": "US"},
        "isAd": "false",
        "isAigc": "0",
        "stats": {"playCount": -500, "diggCount": 10},
    }
    topics = load_topics(TOPICS_FILE)
    matcher = TopicMatcher(topics)
    counts = count_frequencies([chaos_post, None], topics, matcher=matcher)  # type: ignore[list-item]
    assert counts["uniqueId"]["Unknown"] == 1
    row = csv_row(chaos_post, topics, matcher=matcher)
    assert row["hashtags"] == "" and row["sources"] == ""
    summary, creators, _ = compute_analytics([chaos_post], counts, matcher)
    assert summary["overview"]["adPct"] == 0.0 and summary["overview"]["aigcPct"] == 0.0
    assert summary["overview"]["medianPlays"] is None

    with tempfile.TemporaryDirectory() as tmp:
        write_sqlite([chaos_post], creators, matcher, Path(tmp) / "chaos.db")

    # 2. ISO-8601 timezone offset is converted accurately to UTC (not truncated).
    dt = _parse_iso_datetime("2025-06-15T23:30:00-05:00")
    assert dt is not None and dt.strftime("%Y-%m-%d %H:%M:%S") == "2025-06-16 04:30:00"

    # 3. Multi-source non-like post (favoritedAt only) still drives temporal analytics.
    fav_post = {
        "id": "fav1",
        "favoritedAt": "2026-03-10 15:00:00",
        "createTime": 1773000000,
        "author": {"uniqueId": "baker"},
        "contents": [{"textExtra": [{"hashtagName": "sourdough"}]}],
    }
    fav_counts = count_frequencies([fav_post], topics, matcher=matcher)
    fav_summary, fav_creators, _ = compute_analytics([fav_post], fav_counts, matcher)
    assert fav_summary["temporal"]["likesByMonth"] == {"2026-03": 1}
    assert fav_creators[0]["firstLikedAt"] == "2026-03-10 15:00:00"

    # 4. --excel-safe escapes unlabelled_tags.csv AND leading-space / leading-newline formulas.
    with tempfile.TemporaryDirectory() as tmp:
        u_path = Path(tmp) / "unlabelled.csv"
        write_unlabelled(
            Counter({'=hyperlink("http://evil","x")': 2, " =SUM(1,2)": 1}),
            u_path,
            excel_safe=True,
        )
        raw_u = u_path.read_text(encoding="utf-8-sig")
        assert "'=hyperlink" in raw_u and "' =SUM(1,2)" in raw_u

        # 5. Reordered columns and 2-column CSVs preserve column mapping on append_topics.
        reord = Path(tmp) / "reord.csv"
        reord.write_text("topic,tag,detail\nDogs,oldtag,Pug\n", encoding="utf-8")
        append_topics(reord, {"newtag": ("Cats", "Tabby")})
        assert load_topics(reord) == {"oldtag": ("Dogs", "Pug"), "newtag": ("Cats", "Tabby")}

        two_col = Path(tmp) / "two.csv"
        two_col.write_text("tag,topic\noldtag,Dogs\n", encoding="utf-8")
        append_topics(two_col, {"newtag": ("Cats", "Tabby")})
        assert load_topics(two_col) == {"oldtag": ("Dogs", ""), "newtag": ("Cats", "")}

        # 6. UTF-16 topics.csv loads cleanly, while ANSI/cp1252 is rejected before --label append.
        u16 = Path(tmp) / "u16.csv"
        u16.write_bytes("tag,topic,detail\noldtag,Dogs,Pug\n".encode("utf-16"))
        assert load_topics(u16) == {"oldtag": ("Dogs", "Pug")}

        ansi = Path(tmp) / "ansi.csv"
        ansi.write_bytes("tag,topic,detail\ncafé,Coffee,\n".encode("cp1252"))
        ansi_calls = 0

        def _should_not_run(_s: str, _t: str) -> str:
            nonlocal ansi_calls
            ansi_calls += 1
            return "犬\tDogs\t"

        try:
            label_unknown(Counter({"犬": 1}), [], topics, ansi, _should_not_run)
        except ValueError as exc:
            assert "UTF-8" in str(exc) and ansi_calls == 0
        else:
            raise AssertionError("ANSI/cp1252 CSV should be rejected before any model call")

    # 7. Unclosed <think> and 4-column pipe tables parse safely.
    assert parse_labels("<think>\nt1\tCats\tWrong", ["t1"], {"Cats"}) == {}
    assert parse_labels("| t1 | Dogs | Pug | extra |", ["t1"], {"Dogs"}) == {"t1": ("Dogs", "Pug")}

    # 8. ask_model refuses remote cleartext HTTP with key, control chars, and handles list content.
    client = httpx.Client(
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(
                200,
                json={
                    "choices": [
                        {"message": {"content": [{"type": "text", "text": "t1\tDogs\t"}]}}
                    ]
                },
            )
        )
    )
    with mock.patch.dict(
        os.environ,
        {"LABEL_BASE_URL": "http://api.anthropic.com/v1", "LABEL_API_KEY": "sk-secret"},
        clear=True,
    ):
        assert ask_model(client)("sys", "u") is None
    with mock.patch.dict(
        os.environ,
        {"LABEL_BASE_URL": "https://api.anthropic.com/v1", "LABEL_API_KEY": "sk-a\r\nX: y"},
        clear=True,
    ):
        assert ask_model(client)("sys", "u") is None
    with mock.patch.dict(
        os.environ,
        {"LABEL_BASE_URL": "http://localhost:11434/v1"},
        clear=True,
    ):
        assert ask_model(client)("sys", "u") == "t1\tDogs\t"

    # 9. Taxonomy & diversification/POI improvements.
    assert label_for("c++", topics) == (FILLER, "")
    assert label_for("f12025", topics) is not None
    assert label_for("2025dogs", topics) == ("Dogs", "")
    assert map_diversification_label("Lip-sync") == "Lip Sync"
    assert map_diversification_label(None) is None  # type: ignore[arg-type]
    assert map_poi_category("Sushi Bar") == "Asian Food"
    assert map_poi_category("Park Avenue Dentist") is None


if __name__ == "__main__":
    for _name, _case in sorted(globals().items()):
        if _name.startswith("test_"):
            _case()
            print(f"ok  {_name}")
    print("all passed")

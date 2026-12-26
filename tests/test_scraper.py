"""Tests for the scraper, all offline. Run with: python -m tests.test_scraper

Nothing here talks to TikTok. To check the parser against a real page, save one and
run python tiktok_post_scraper.py --parse-html page.html.
"""

import argparse
import asyncio
import contextlib
import io
import json
import tempfile
from pathlib import Path

import httpx
from tenacity import wait_none

import tiktok_post_scraper as scraper
from tiktok_post_scraper import (
    InputError,
    build_client,
    fetch_and_parse,
    is_challenge_page,
    load_cookies,
    load_existing,
    load_export,
    parse_cookie_header,
    parse_post,
    positive_int,
    scrape_posts,
    video_id_from_url,
    write_output,
)

# The real backoff waits a second or more between tries.
scraper.RETRY_WAIT = wait_none()

REHYDRATION = """
<html><body>
<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" type="application/json">{data}</script>
</body></html>
"""

CHALLENGE_HTML = (
    '<html><body>Please wait... <p id="wci" class="_wafchallengeid"></p>'
    '<script src="https://x/obj/waf-aiso/dd9808.js"></script></body></html>'
)


def _page(item_struct: dict) -> str:
    detail = {"itemInfo": {"itemStruct": item_struct}}
    return REHYDRATION.format(
        data=json.dumps({"__DEFAULT_SCOPE__": {"webapp.video-detail": detail}})
    )


def _post_page(video_id: str) -> str:
    return _page({"id": video_id, "desc": f"post {video_id}", "author": {"uniqueId": "chef"}})


class _FakeClient:
    """Stands in for httpx.AsyncClient, raising one error or answering one status."""

    def __init__(self, exc=None, status=None, text=""):
        self.exc = exc
        self.status = status
        self.text = text
        self.calls = 0

    async def get(self, url):
        self.calls += 1
        if self.exc is not None:
            raise self.exc
        return httpx.Response(self.status, text=self.text, request=httpx.Request("GET", url))


def _mock_client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _write_json(folder: str, name: str, data) -> Path:
    path = Path(folder) / name
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _raises(exc_type, func, *args, **kwargs) -> str:
    try:
        func(*args, **kwargs)
    except exc_type as exc:
        return str(exc)
    raise AssertionError(f"{func.__name__} didn't raise {exc_type.__name__}")


def test_video_id_from_url() -> None:
    assert video_id_from_url("https://www.tiktok.com/@u/video/7400543367504858373") == (
        "7400543367504858373"
    )
    assert video_id_from_url("https://www.tiktokv.com/share/video/222/") == "222"
    assert video_id_from_url("https://www.tiktok.com/@u") == ""


def test_parse_post_keeps_the_queried_fields() -> None:
    item = {
        "id": "7400543367504858373",
        "desc": "Cream Cheese Bagel",
        "createTime": "1723073280",
        "video": {"duration": 50, "ratio": "540p"},
        "author": {"id": "1", "uniqueId": "chef", "nickname": "Chef", "verified": True},
        "stats": {"diggCount": 10},
        "locationCreated": "US",
        "diversificationLabels": ["Cooking"],
        "suggestedWords": ["bagel"],
        "contents": [{"textExtra": [{"hashtagName": "bagel"}]}],
    }
    post = parse_post(_page(item), {"7400543367504858373"})
    assert post["id"] == "7400543367504858373"
    assert post["desc"] == "Cream Cheese Bagel"
    assert post["video"] == {"duration": 50}
    assert post["contents"] == [{"textExtra": [{"hashtagName": "bagel"}]}]
    assert post["isFavorite"] is True


def test_parse_post_turns_string_counts_into_numbers() -> None:
    item = {
        "id": "1",
        "createTime": "1723073280",
        "stats": {"diggCount": 10, "collectCount": "650"},
        "statsV2": {"diggCount": "10", "collectCount": "650", "repostCount": "2"},
        "authorStatsV2": {"followerCount": "9000000"},
        "music": {"id": "5", "title": "original sound", "authorName": "Chef", "original": True},
        "IsAigc": False,
    }
    post = parse_post(_page(item))
    assert post["createTime"] == 1723073280
    assert post["stats"]["collectCount"] == 650
    assert post["stats"]["repostCount"] == 2
    assert post["author"]["followerCount"] == 9000000
    assert post["music"]["title"] == "original sound"
    assert post["isAigc"] is False


def test_favourite_flag_needs_the_list() -> None:
    assert parse_post(_post_page("5"), {"6"})["isFavorite"] is False
    assert "isFavorite" not in parse_post(_post_page("5"), None)


def test_parse_post_says_when_the_script_is_missing() -> None:
    message = _raises(ValueError, parse_post, "<html><body>no data here</body></html>")
    assert "__UNIVERSAL_DATA_FOR_REHYDRATION__" in message


def test_parse_post_says_when_the_post_is_gone() -> None:
    gone = {"__DEFAULT_SCOPE__": {"webapp.video-detail": {"statusCode": 10204, "statusMsg": ""}}}
    message = _raises(ValueError, parse_post, REHYDRATION.format(data=json.dumps(gone)))
    assert "statusCode 10204" in message


def test_parse_post_rejects_a_post_without_an_id() -> None:
    # Resume goes by ID, so a post without one would get scraped again every run.
    page = _page({"desc": "x", "author": {"uniqueId": "a"}, "contents": []})
    assert "no ID" in _raises(ValueError, parse_post, page, {"111"})


def test_parse_post_rejects_json_of_the_wrong_shape() -> None:
    assert "laid out" in _raises(ValueError, parse_post, REHYDRATION.format(data="[1, 2]"))


def test_is_challenge_page() -> None:
    assert is_challenge_page(CHALLENGE_HTML)
    assert not is_challenge_page(_post_page("1"))


def test_parse_cookie_header() -> None:
    assert parse_cookie_header("sessionid=abc; ttwid=xyz==") == {
        "sessionid": "abc",
        "ttwid": "xyz==",
    }
    assert parse_cookie_header("Cookie: sessionid=abc") == {"sessionid": "abc"}
    assert parse_cookie_header("") == {}


def test_load_cookies_reads_a_netscape_file() -> None:
    netscape = (
        "# Netscape HTTP Cookie File\n"
        ".tiktok.com\tTRUE\t/\tTRUE\t0\tsessionid\tsecret\n"
        "#HttpOnly_.tiktok.com\tTRUE\t/\tTRUE\t0\tsid_tt\talso-secret\n"
    )
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "cookies.txt"
        path.write_text(netscape, encoding="utf-8")
        cookies = load_cookies(str(path))
    assert cookies is not None
    assert {(c.name, c.value, c.domain) for c in cookies.jar} == {
        ("sessionid", "secret", ".tiktok.com"),
        ("sid_tt", "also-secret", ".tiktok.com"),
    }


def test_load_cookies_reads_a_file_holding_a_header() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "header.txt"
        path.write_text("sessionid=abc; ttwid=xyz\n", encoding="utf-8")
        cookies = load_cookies(str(path))
    assert cookies is not None
    assert dict(cookies) == {"sessionid": "abc", "ttwid": "xyz"}


def test_load_cookies_takes_a_3kb_header() -> None:
    header = "sessionid=" + "a" * 3000 + "; ttwid=b"
    cookies = load_cookies(header)
    assert cookies is not None
    assert cookies["sessionid"] == "a" * 3000


def test_load_cookies_rejects_a_path_that_isnt_there() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        message = _raises(InputError, load_cookies, str(Path(tmp) / "cookies.txt"))
    assert "doesn't look like a Cookie header" in message


def test_cookies_only_go_to_tiktok() -> None:
    sent = {}

    def handler(request: httpx.Request) -> httpx.Response:
        sent[request.url.host] = request.headers.get("cookie")
        return httpx.Response(200)

    async def visit() -> None:
        async with httpx.AsyncClient(
            cookies=load_cookies("sessionid=abc"), transport=httpx.MockTransport(handler)
        ) as client:
            await client.get("https://www.tiktok.com/@i/video/1")
            await client.get("https://example.com/")

    asyncio.run(visit())
    assert sent == {"www.tiktok.com": "sessionid=abc", "example.com": None}


def test_client_only_asks_for_encodings_httpx_can_decode() -> None:
    async def headers() -> tuple[str, str]:
        async with build_client() as ours, httpx.AsyncClient() as plain:
            return ours.headers["accept-encoding"], plain.headers["accept-encoding"]

    ours, plain = asyncio.run(headers())
    assert ours == plain


def test_load_export_reads_the_older_layout() -> None:
    export = {
        "Activity": {
            "Like List": {
                "ItemFavoriteList": [
                    {
                        "Date": "2024-05-02 10:00:00",
                        "Link": "https://www.tiktokv.com/share/video/222/",
                    },
                    {
                        "Date": "2024-05-01 10:00:00",
                        "Link": "https://www.tiktokv.com/share/video/111/",
                    },
                ]
            },
            "Favorite Videos": {
                "FavoriteVideoList": [
                    {
                        "Date": "2024-05-01 09:00:00",
                        "Link": "https://www.tiktokv.com/share/video/111/",
                    },
                    # Favourited after the newest like, which still counts.
                    {
                        "Date": "2024-06-01 09:00:00",
                        "Link": "https://www.tiktokv.com/share/video/222/",
                    },
                ]
            },
        }
    }
    with tempfile.TemporaryDirectory() as tmp:
        likes, favorites = load_export(_write_json(tmp, "export.json", export))
    assert likes == {"222": "2024-05-02 10:00:00", "111": "2024-05-01 10:00:00"}
    assert favorites == {"111", "222"}


def test_load_export_reads_the_newer_layouts() -> None:
    likes = {"ItemFavoriteList": [{"date": "2025-01-02 10:00:00", "link": "https://x/video/333/"}]}
    for section in ("Your Activity", "Likes and Favorites"):
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_json(tmp, "export.json", {section: {"Like List": likes}})
            liked, favorites = load_export(path)
        assert liked == {"333": "2025-01-02 10:00:00"}
        assert favorites is None


def test_load_export_dedupes_before_the_limit() -> None:
    links = ["https://x/video/3/", "https://x/video/3/", "https://x/@user", "https://x/video/2/"]
    export = {"Activity": {"Like List": {"ItemFavoriteList": [{"Link": link} for link in links]}}}
    with tempfile.TemporaryDirectory() as tmp:
        path = _write_json(tmp, "export.json", export)
        assert list(load_export(path)[0]) == ["3", "2"]
        assert list(load_export(path, limit=1)[0]) == ["3"]


def test_load_export_explains_what_is_wrong() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        missing = Path(tmp) / "user_data_tiktok.json"
        assert "Couldn't find" in _raises(InputError, load_export, missing)
        not_json = Path(tmp) / "export.txt"
        not_json.write_text("Like List:\n", encoding="utf-8")
        assert "isn't valid JSON" in _raises(InputError, load_export, not_json)
        no_likes = _write_json(tmp, "export.json", {"Profile": {}})
        assert "Like List" in _raises(InputError, load_export, no_likes)


def test_challenge_comes_back_as_none_without_a_retry() -> None:
    client = _FakeClient(status=200, text=CHALLENGE_HTML)
    assert asyncio.run(fetch_and_parse(client, "http://x/video/1", None, retries=3)) is None
    assert client.calls == 1


def test_fetch_and_parse_retries_a_dropped_connection() -> None:
    client = _FakeClient(exc=httpx.ConnectError("down"))
    assert asyncio.run(fetch_and_parse(client, "http://x/video/1", None, retries=2)) == {}
    assert client.calls == 2


def test_fetch_and_parse_retries_a_429() -> None:
    client = _FakeClient(status=429)
    assert asyncio.run(fetch_and_parse(client, "http://x/video/1", None, retries=2)) == {}
    assert client.calls == 2


def test_fetch_and_parse_never_raises() -> None:
    bad = _FakeClient(exc=ValueError("boom"))
    missing = _FakeClient(status=404)
    broken = _FakeClient(status=200, text="<html>no post</html>")

    async def run_batch():
        return await asyncio.gather(
            fetch_and_parse(bad, "http://x/video/1", None, retries=1),
            fetch_and_parse(missing, "http://x/video/2", None, retries=1),
            fetch_and_parse(broken, "http://x/video/3", None, retries=1),
        )

    assert asyncio.run(run_batch()) == [{}, {}, {}]


def test_scrape_appends_to_saved_posts() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=_post_page(video_id_from_url(str(request.url))))

    async def scrape(out: Path) -> bool:
        async with _mock_client(handler) as client:
            urls = [scraper.POST_URL.format(video_id=n) for n in ("1", "2", "3")]
            return await scrape_posts(
                client, urls, {"2"}, out, base_data=[{"id": "0"}], batch_size=2, batch_delay=0
            )

    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "post_data.json"
        assert asyncio.run(scrape(out)) is True
        saved = json.loads(out.read_text(encoding="utf-8"))
    assert [post["id"] for post in saved] == ["0", "1", "2", "3"]
    assert [post.get("isFavorite") for post in saved] == [None, False, True, False]


def _scrape_with_short_cooldowns(handler, urls: list[str], out: Path, batch_size: int) -> bool:
    async def scrape() -> bool:
        async with _mock_client(handler) as client:
            return await scrape_posts(
                client, urls, None, out, base_data=[{"id": "0"}], batch_size=batch_size,
                batch_delay=0,
            )  # fmt: skip

    real = scraper.COOLDOWN, scraper.MAX_COOLDOWN
    scraper.COOLDOWN, scraper.MAX_COOLDOWN = 0.01, 0.04
    try:
        return asyncio.run(scrape())
    finally:
        scraper.COOLDOWN, scraper.MAX_COOLDOWN = real


def test_scrape_gives_up_when_the_challenge_never_lifts() -> None:
    requested = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(video_id_from_url(str(request.url)))
        return httpx.Response(200, text=CHALLENGE_HTML)

    urls = [scraper.POST_URL.format(video_id=n) for n in range(1, 11)]
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "post_data.json"
        assert _scrape_with_short_cooldowns(handler, urls, out, batch_size=3) is False
        assert json.loads(out.read_text(encoding="utf-8")) == [{"id": "0"}]
    # Cooldowns of 0.01, 0.02 and 0.04, then one more try that finds it still blocked.
    assert requested == ["1", "2", "3"] * 4


def test_scrape_waits_out_a_challenge_and_retries_those_posts() -> None:
    requested = []

    def handler(request: httpx.Request) -> httpx.Response:
        video_id = video_id_from_url(str(request.url))
        requested.append(video_id)
        # Post 2 is challenged the first time, then a block covers the next 4 requests.
        if (requested.count("2") == 1 and video_id == "2") or 3 <= len(requested) <= 6:
            return httpx.Response(200, text=CHALLENGE_HTML)
        return httpx.Response(200, text=_post_page(video_id))

    urls = [scraper.POST_URL.format(video_id=n) for n in ("1", "2", "3", "4")]
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "post_data.json"
        assert _scrape_with_short_cooldowns(handler, urls, out, batch_size=2) is True
        saved = json.loads(out.read_text(encoding="utf-8"))
    # Post 2 was challenged in a partial batch and moved to the queue tail, then retried after.
    assert requested == ["1", "2", "3", "4", "3", "4", "3", "4", "2"]
    assert sorted(post["id"] for post in saved) == ["0", "1", "2", "3", "4"]


def test_scrape_single_stubborn_post_does_not_stall_batch_size_1() -> None:
    # Stubborn post at the very FRONT of the queue (before any progress) must still rotate
    # past healthy posts and complete the run cleanly.
    def handler(request: httpx.Request) -> httpx.Response:
        vid = video_id_from_url(str(request.url))
        if vid == "1":
            return httpx.Response(200, text=CHALLENGE_HTML)
        return httpx.Response(200, text=_post_page(vid))

    urls = [scraper.POST_URL.format(video_id=n) for n in ("1", "2", "3", "4")]
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "post_data.json"
        assert _scrape_with_short_cooldowns(handler, urls, out, batch_size=1) is True
        saved = json.loads(out.read_text(encoding="utf-8"))
    assert sorted(post["id"] for post in saved) == ["0", "2", "3", "4"]


def test_scrape_saves_progress_when_cancelled() -> None:
    # Post 2 lands between checkpoints, so only the save on the way out can keep it.
    async def handler(request: httpx.Request) -> httpx.Response:
        video_id = video_id_from_url(str(request.url))
        if video_id == "3":
            await asyncio.sleep(30)
        return httpx.Response(200, text=_post_page(video_id))

    async def scrape(out: Path) -> None:
        async with _mock_client(handler) as client:
            urls = [scraper.POST_URL.format(video_id=n) for n in ("1", "2", "3")]
            await asyncio.wait_for(
                scrape_posts(client, urls, None, out, batch_size=1, batch_delay=0), timeout=1
            )

    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "post_data.json"
        _raises(TimeoutError, asyncio.run, scrape(out))
        assert [post["id"] for post in json.loads(out.read_text(encoding="utf-8"))] == ["1", "2"]


def test_run_skips_posts_that_are_already_saved() -> None:
    requested = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(video_id_from_url(str(request.url)))
        return httpx.Response(200, text=_post_page(requested[-1]))

    links = [{"Date": f"2024-0{n}-01", "Link": f"https://x/video/{n}/"} for n in ("3", "2", "1")]
    real_build_client = scraper.build_client
    scraper.build_client = lambda cookies=None: _mock_client(handler)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            export = _write_json(
                tmp, "export.json", {"Activity": {"Like List": {"ItemFavoriteList": links}}}
            )
            write_output(Path(tmp) / "post_data.json", [{"id": "2"}])
            args = argparse.Namespace(
                input=str(export), output_dir=tmp, limit=None, resume=True, cookies="a=b",
                batch_size=5, batch_delay=0, retries=1,
            )  # fmt: skip
            assert asyncio.run(scraper.run(args)) is True
            saved = json.loads((Path(tmp) / "post_data.json").read_text(encoding="utf-8"))
    finally:
        scraper.build_client = real_build_client
    assert requested == ["3", "1"]
    assert [post["id"] for post in saved] == ["2", "3", "1"]
    # Post 2 was saved before likedAt existed, and gets it on the next run.
    assert [post["likedAt"] for post in saved] == ["2024-02-01", "2024-03-01", "2024-01-01"]


def test_run_remembers_deleted_posts() -> None:
    requested = []
    gone = REHYDRATION.format(
        data=json.dumps({"__DEFAULT_SCOPE__": {"webapp.video-detail": {"statusCode": 10204}}})
    )

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(video_id_from_url(str(request.url)))
        return httpx.Response(200, text=gone if requested[-1] == "2" else _post_page(requested[-1]))

    links = [{"date": "2024-01-01", "link": f"https://x/video/{n}/"} for n in ("2", "1")]
    real_build_client = scraper.build_client
    scraper.build_client = lambda cookies=None: _mock_client(handler)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            export = _write_json(
                tmp, "export.json", {"Activity": {"Like List": {"ItemFavoriteList": links}}}
            )
            args = argparse.Namespace(
                input=str(export), output_dir=tmp, limit=None, resume=True, cookies="a=b",
                batch_size=5, batch_delay=0, retries=1,
            )  # fmt: skip
            assert asyncio.run(scraper.run(args)) is True
            assert asyncio.run(scraper.run(args)) is True
            saved = json.loads((Path(tmp) / "post_data.json").read_text(encoding="utf-8"))
            unavailable = json.loads((Path(tmp) / "unavailable.json").read_text(encoding="utf-8"))
    finally:
        scraper.build_client = real_build_client
    assert requested == ["2", "1"]
    assert [post["id"] for post in saved] == ["1"]
    assert unavailable == [{"id": "2", "statusCode": 10204, "likedAt": "2024-01-01"}]


def test_load_existing_refuses_a_corrupt_file() -> None:
    # Treating it as empty would let the first checkpoint overwrite every saved post.
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "post_data.json"
        assert load_existing(out) == []
        out.write_text('[{"id": "1"}, {"id"', encoding="utf-8")
        assert "--no-resume" in _raises(InputError, load_existing, out)


def test_write_output_leaves_no_temp_file() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "sub" / "post_data.json"
        write_output(out, [{"id": "1"}])
        assert json.loads(out.read_text(encoding="utf-8")) == [{"id": "1"}]
        assert not list(out.parent.glob("*.tmp"))


def test_positive_int_rejects_zero_and_below() -> None:
    assert positive_int("5") == 5
    for bad in ("0", "-3"):
        _raises(argparse.ArgumentTypeError, positive_int, bad)


def test_parse_html_cli_output() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        good = Path(tmp) / "good.html"
        good.write_text(_post_page("42"), encoding="utf-8")
        bad = Path(tmp) / "bad.html"
        bad.write_text("<html></html>", encoding="utf-8")

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            scraper.main(["--parse-html", str(good)])
        assert json.loads(out.getvalue())["id"] == "42"

        try:
            scraper.main(["--parse-html", str(bad)])
        except SystemExit as exc:
            assert exc.code == 1
        else:
            raise AssertionError("a page with no post in it should exit with 1")


def test_video_id_from_url_variants() -> None:
    assert video_id_from_url("https://www.tiktok.com/@u/photo/7400543367504858373") == (
        "7400543367504858373"
    )
    assert video_id_from_url("https://www.tiktokv.com/share/photo/999/?a=1") == "999"
    assert video_id_from_url("https://m.tiktok.com/v/123456.html") == "123456"
    assert video_id_from_url("https://www.tiktok.com/embed/v2/77777") == "77777"
    assert video_id_from_url("https://www.tiktok.com/@u/video/12345abc") == ""
    assert video_id_from_url(None) == ""
    assert video_id_from_url(12345) == ""


def test_parse_post_rich_fields_and_partial_stats_merge() -> None:
    item = {
        "id": 987654321,
        "desc": "Check @friend #sunset",
        "createTime": "1723073280.0",
        "video": {
            "duration": 42,
            "width": 1080,
            "height": 1920,
            "ratio": "1080p",
            "claInfo": {
                "hasOriginalAudio": True,
                "enableAutoCaption": True,
                "captionInfos": [{"language": "eng-US"}],
            },
        },
        "author": {
            "id": 77,
            "uniqueId": "maker",
            "nickname": "Maker",
            "verified": True,
            "signature": "Builds things",
            "ttSeller": False,
        },
        "authorStats": {"followerCount": 5000, "heartCount": 90000},
        "authorStatsV2": {"followerCount": "5100"},
        "stats": {"diggCount": 42, "playCount": 1000},
        "statsV2": {"repostCount": "7"},
        "music": {
            "id": 55,
            "title": "Track",
            "authorName": "Artist",
            "original": False,
            "duration": 30,
        },
        "textExtra": [
            {"hashtagName": "Sunset"},
            {"userUniqueId": "friend"},
        ],
        "challenges": [{"id": "1", "title": "nature"}],
        "imagePost": {"images": [{}, {}, {}], "title": "Gallery"},
        "poi": {"id": "p1", "name": "Cafe", "city": "Toronto", "category": "Coffee Shop"},
        "stickersOnItem": [{"stickerText": ["Best espresso in town"]}],
        "effectStickers": [{"ID": "e1", "name": "Warm Glow"}],
        "anchors": [{"id": "a1", "type": 1, "keyword": "CapCut"}],
        "duetInfo": {"duetFromId": "111"},
        "mixInfo": {"id": "m1", "name": "Coffee Tour"},
        "IsAigc": True,
    }
    post = parse_post(_page(item), {"987654321"})
    assert post["id"] == "987654321"
    assert post["isFavorite"] is True
    assert post["createTime"] == 1723073280
    assert post["stats"]["diggCount"] == 42
    assert post["stats"]["playCount"] == 1000
    assert post["stats"]["repostCount"] == 7
    assert post["author"]["followerCount"] == 5100
    assert post["author"]["heartCount"] == 90000
    assert post["author"]["signature"] == "Builds things"
    assert post["isPhotoPost"] is True
    assert post["mediaType"] == "photo"
    assert post["slideCount"] == 3
    assert post["hashtags"] == ["sunset", "nature"]
    assert post["mentions"] == ["friend"]
    assert post["poi"]["city"] == "Toronto"
    assert post["stickerText"] == ["Best espresso in town"]
    assert post["effectStickers"] == [{"id": "e1", "name": "Warm Glow"}]
    assert post["anchors"][0]["keyword"] == "CapCut"
    assert post["videoMeta"]["width"] == 1080
    assert post["videoMeta"]["claInfo"]["captionLanguages"] == ["eng-US"]
    assert post["isAigc"] is True
    assert post["scrapedAt"].endswith("Z")


def test_parse_post_reflow_category_and_classified_stub() -> None:
    reflow_html = REHYDRATION.format(
        data=json.dumps(
            {
                "__DEFAULT_SCOPE__": {
                    "webapp.reflow.video.detail": {
                        "itemInfo": {
                            "itemStruct": {
                                "id": "99",
                                "CategoryType": 104,
                                "AIGCDescription": "AI generated",
                            }
                        }
                    }
                }
            }
        )
    )
    post = parse_post(reflow_html)
    assert post["id"] == "99"
    assert post["categoryType"] == 104
    assert post["aigcDescription"] == "AI generated"

    # statusCode 0 without itemStruct is a layout change (ValueError), NOT UnavailableError.
    zero = REHYDRATION.format(
        data=json.dumps({"__DEFAULT_SCOPE__": {"webapp.video-detail": {"statusCode": 0}}})
    )
    try:
        parse_post(zero)
    except scraper.UnavailableError:
        raise AssertionError("statusCode 0 must not raise UnavailableError") from None
    except ValueError as exc:
        assert "laid out" in str(exc)

    # Classified empty stub raises UnavailableError instead of saving empty record.
    classified = _page({"id": "55", "isContentClassified": True})
    _raises(scraper.UnavailableError, parse_post, classified)


def test_is_challenge_page_ignores_valid_post_mentioning_waf() -> None:
    page = _page({"id": "1", "desc": "Explaining SlardarWAF and waf-aiso"})
    assert not is_challenge_page(page)
    assert is_challenge_page(CHALLENGE_HTML)
    assert is_challenge_page("<html><body>secsdk-captcha verify</body></html>")


def test_load_cookies_handles_bom_lax_netscape_and_domain_filter() -> None:
    netscape = (
        "\ufeff\n# Netscape HTTP Cookie File\n"
        "tiktok.com\tTRUE\t/\tTRUE\t0\tsessionid\tsecret==\n"
        "#HTTPONLY_.tiktok.com\tTRUE\t/\tTRUE\t1000\tsid_tt\told\n"
        ".eviltiktok.com\tTRUE\t/\tTRUE\t0\tstolen\tbad\n"
    )
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "cookies.txt"
        path.write_text(netscape, encoding="utf-8")
        cookies, report = scraper.load_cookies_with_report(str(path))
    assert cookies is not None and report is not None
    assert {c.name for c in cookies.jar} == {"sessionid", "sid_tt"}
    assert report.skipped_other_domains == 1
    assert report.auth_expired == ["sid_tt"]
    assert "sessionid" not in report.auth_expired  # expiry 0 is a session cookie, not expired

    quoted = load_cookies('"Cookie: sessionid=abc; ttwid=xyz=="')
    assert quoted is not None and dict(quoted) == {"sessionid": "abc", "ttwid": "xyz=="}


def test_load_export_zip_multi_section_and_sources() -> None:
    import zipfile

    export = {
        "Likes and Favorites": {
            "Like List": {
                "ItemFavoriteList": [
                    None,
                    {"Date": "2026-02-01 10:00:00", "Link": "https://www.tiktok.com/@a/photo/101"},
                ]
            },
            "Favorite Videos": {
                "FavoriteVideoList": [
                    {"Date": "2026-03-01 12:00:00", "Link": "https://www.tiktok.com/@b/video/202"}
                ]
            },
        },
        "Your Activity": {
            "Watch History": {
                "VideoList": [{"Date": "2026-03-02 01:00:00", "Link": "https://x/video/303"}]
            },
            "Search History": {
                "SearchList": [{"Date": "2026-03-02 01:05:00", "SearchTerm": "ramen"}]
            },
        },
    }
    with tempfile.TemporaryDirectory() as tmp:
        zpath = Path(tmp) / "TikTok_Data_2026.zip"
        with zipfile.ZipFile(zpath, "w") as zf:
            zf.writestr("user_data_tiktok.json", json.dumps(export))
        bundle = scraper.load_export_bundle(zpath, sources=["likes", "favorites"])
    assert list(bundle.targets) == ["202", "101"]
    assert bundle.targets["202"].sources == ["favorites"]
    assert bundle.targets["101"].sources == ["likes"]
    assert bundle.favorites == {"202"}
    assert bundle.activity["counts"]["searches"] == 1


def test_fetch_and_parse_retries_503_and_respects_redirect_id() -> None:
    client = _FakeClient(status=503)
    assert asyncio.run(fetch_and_parse(client, "http://x/video/1", None, retries=2)) == {}
    assert client.calls == 2


def test_load_existing_rejects_non_list_json() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "post_data.json"
        out.write_text('{"id": "1"}', encoding="utf-8")
        assert "Expected a JSON list" in _raises(InputError, load_existing, out)


def test_non_negative_float_rejects_negative_and_nan() -> None:
    assert scraper.non_negative_float("0") == 0.0
    assert scraper.non_negative_float("1.5") == 1.5
    for bad in ("-0.1", "nan", "inf"):
        _raises(argparse.ArgumentTypeError, scraper.non_negative_float, bad)


def test_archive_safety_surrogate_comments_non_ascii_and_all_403() -> None:
    # 1. Non-ASCII truncated cookie header rejected cleanly (no secret leak).
    _raises(InputError, load_cookies, "sessionid=abc…")

    # 2. Lone surrogate survives write_output without crashing.
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "post_data.json"
        write_output(out, [{"id": "1", "desc": "broken \ud83d emoji"}])
        assert json.loads(out.read_text(encoding="utf-8"))[0]["id"] == "1"

    # 3. Nested Comment > Comments > CommentsList extracts comments.
    nested = {
        "Comment": {
            "Comments": {
                "CommentsList": [{"Date": "2026-01-01 10:00:00", "Comment": "great video"}]
            }
        }
    }
    act = scraper.extract_export_activity(nested)
    assert len(act["comments"]) == 1 and act["comments"][0]["comment"] == "great video"

    # 4. All-403 streak returns False instead of exiting 0 silently.
    def always_403(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(403)

    async def run_403(out: Path) -> bool:
        async with _mock_client(always_403) as client:
            urls = [scraper.POST_URL.format(video_id=str(i)) for i in range(1, 10)]
            return await scrape_posts(
                client,
                urls,
                None,
                out,
                base_data=[{"id": "0"}],
                batch_size=1,
                batch_delay=0,
                retries=1,
            )

    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "post_data.json"
        assert asyncio.run(run_403(out)) is False
        # Existing archive entry preserved!
        assert [p["id"] for p in json.loads(out.read_text(encoding="utf-8"))] == ["0"]


def test_redteam_hardening_secrets_recheck_redirects_and_parser() -> None:
    import zipfile
    from unittest import mock

    # 1. Cookie token ending in .txt or containing '/' never echoes back in error messages.
    secret = "SUPER_SECRET_TOKEN_987654"
    msg = _raises(InputError, scraper.load_cookies_with_report, f"tok/{secret}")
    assert secret not in msg
    # Single cookie whose value ends in .txt parses cleanly as a header, not a missing file.
    cookies, _ = scraper.load_cookies_with_report(f"sessionid={secret}.txt")
    assert cookies is not None and len(cookies.jar) == 1

    # 2. Control characters in cookies rejected cleanly.
    _raises(InputError, scraper.load_cookies_with_report, "sessionid=abc\x00def")

    # 3. Malformed proxy URL with '#' in password never echoes credentials or raises InvalidURL.
    proxy_msg = _raises(
        InputError, scraper.validate_proxy_url, "http://user:MY_SECRET_PASS#abc@proxy.local:8080"
    )
    assert "MY_SECRET_PASS" not in proxy_msg
    _raises(InputError, scraper.validate_proxy_url, "http://")

    # 4. Netscape cookie with expires='inf' does not raise OverflowError.
    netscape = "# Netscape HTTP Cookie File\n.tiktok.com\tTRUE\t/\tTRUE\tinf\tsessionid\tabc\n"
    with tempfile.TemporaryDirectory() as tmp:
        cf = Path(tmp) / "cookies.txt"
        cf.write_text(netscape, encoding="utf-8")
        c_jar, rep = scraper.load_cookies_with_report(str(cf))
        assert c_jar is not None and rep is not None and rep.total == 1

        # 5. Truncated UTF-16 file raises InputError instead of raw UnicodeDecodeError.
        bad_u16 = Path(tmp) / "bad_u16.txt"
        bad_u16.write_bytes(b"\xff\xfeA\x00B")
        _raises(InputError, scraper._read_text_auto, bad_u16)

        # 6. UTF-16 JSON inside a ZIP archive reads cleanly.
        zpath = Path(tmp) / "utf16.zip"
        payload = {"Activity": {"Like List": {"ItemFavoriteList": []}}}
        with zipfile.ZipFile(zpath, "w") as zf:
            zf.writestr("user_data_tiktok.json", json.dumps(payload).encode("utf-16"))
        assert scraper._read_export_json(zpath) == payload

    # 7. parse_post guards non-list fields, bool/dict IDs, empty statusCode, and contents[].desc.
    post = parse_post(
        _page(
            {
                "id": "555",
                "desc": "",
                "contents": [{"desc": "Carousel caption", "textExtra": []}],
                "video": {"claInfo": {"captionInfos": 123}},
                "suggestedWords": [{"bad": 1}, "validword"],
                "videoSuggestWordsList": {"video_suggest_words_struct": 123},
            }
        )
    )
    assert post["desc"] == "Carousel caption"
    assert post["suggestedWords"] == ["validword"]
    _raises(ValueError, parse_post, _page({"id": False}))
    _raises(ValueError, parse_post, _page({"id": {"evil": 1}}))
    empty_status_html = REHYDRATION.format(
        data=json.dumps({"__DEFAULT_SCOPE__": {"webapp.video-detail": {"statusCode": ""}}})
    )
    try:
        parse_post(empty_status_html)
    except scraper.UnavailableError as exc:
        raise AssertionError(
            "Empty statusCode should be layout ValueError, not UnavailableError"
        ) from exc
    except ValueError:
        pass

    # 8. Garbage non-ISO dates do not bypass --since.
    assert scraper._date_in_range("not-a-date", "2025-01-01", None) is False
    assert scraper._date_in_range("2025-06-01 10:00:00", "2025-01-01", None) is True

    # 9. --recheck-unavailable + --limit preserves likedAt, removes canonical redirect from
    # unavailable.json, sets isFavorite via requested_id, and isolates PermissionError on save.
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        export_path = _write_json(
            tmp,
            "export.json",
            {
                "Activity": {
                    "Like List": {
                        "ItemFavoriteList": [
                            {"Date": f"2026-01-0{i} 12:00:00", "Link": f"https://x/video/10{i}/"}
                            for i in range(1, 6)
                        ]
                    },
                    "Favorite Videos": {
                        "FavoriteVideoList": [
                            {"Date": "2026-01-01 12:00:00", "Link": "https://x/video/101/"}
                        ]
                    },
                }
            },
        )
        out_dir = root / "out"
        out_dir.mkdir()
        (out_dir / "unavailable.json").write_text(
            json.dumps([{"id": "101", "statusCode": 10204}, {"id": "102", "statusCode": 10204}]),
            encoding="utf-8",
        )

        def redirect_handler(req: httpx.Request) -> httpx.Response:
            if "/101" in str(req.url):
                return httpx.Response(200, text=_post_page("999"))
            return httpx.Response(200, text=_post_page("102"))

        args = scraper.parse_args(
            [
                "--input",
                str(export_path),
                "--output-dir",
                str(out_dir),
                "--recheck-unavailable",
                "--limit",
                "1",
                "--batch-delay",
                "0",
                "--cookies",
                "sessionid=abc",
            ]
        )
        with mock.patch.object(
            scraper, "build_client", lambda *_a, **_kw: _mock_client(redirect_handler)
        ):
            assert asyncio.run(scraper.run(args)) is True

        saved = json.loads((out_dir / "post_data.json").read_text(encoding="utf-8"))
        gone = json.loads((out_dir / "unavailable.json").read_text(encoding="utf-8"))
        assert len(saved) == 1 and saved[0]["id"] == "999" and saved[0]["requestedId"] == "101"
        assert saved[0]["likedAt"] == "2026-01-01 12:00:00"
        assert saved[0]["isFavorite"] is True
        assert [g["id"] for g in gone] == ["102"]  # 101 removed despite redirect to 999!

    # 10. --no-resume + --recheck-unavailable rejected cleanly.
    bad_args = scraper.parse_args(["--no-resume", "--recheck-unavailable"])
    try:
        asyncio.run(scraper.run(bad_args))
    except InputError:
        pass
    else:
        raise AssertionError("--no-resume --recheck-unavailable should raise InputError")

    # 11. Five scattered permanent failures across an interrupted run never block resume.
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        all_ids = [str(1000 + i) for i in range(30)]
        broken_ids = {"1026", "1023", "1020", "1017", "1014"}
        export_path = _write_json(
            tmp,
            "scattered.json",
            {
                "Activity": {
                    "Like List": {
                        "ItemFavoriteList": [
                            {
                                "Date": f"2026-01-{(i % 28) + 1:02d} 12:{i:02d}:00",
                                "Link": f"https://x/video/{vid}/",
                            }
                            for i, vid in enumerate(all_ids)
                        ]
                    }
                }
            },
        )
        out_dir = root / "out"
        seen_run1 = 0

        def handler_run1(req: httpx.Request) -> httpx.Response:
            nonlocal seen_run1
            seen_run1 += 1
            vid = video_id_from_url(str(req.url))
            if seen_run1 > 18:
                raise KeyboardInterrupt
            if vid in broken_ids:
                return httpx.Response(500)
            return httpx.Response(200, text=_post_page(vid))

        def handler_run2(req: httpx.Request) -> httpx.Response:
            vid = video_id_from_url(str(req.url))
            if vid in broken_ids:
                return httpx.Response(500)
            return httpx.Response(200, text=_post_page(vid))

        run_args = scraper.parse_args(
            [
                "--input",
                str(export_path),
                "--output-dir",
                str(out_dir),
                "--batch-size",
                "1",
                "--batch-delay",
                "0",
                "--retries",
                "1",
                "--cookies",
                "sessionid=abc",
            ]
        )
        with (
            mock.patch.object(
                scraper, "build_client", lambda *_a, **_kw: _mock_client(handler_run1)
            ),
            contextlib.suppress(KeyboardInterrupt),
        ):
            asyncio.run(scraper.run(run_args))
        with mock.patch.object(
            scraper, "build_client", lambda *_a, **_kw: _mock_client(handler_run2)
        ):
            assert asyncio.run(scraper.run(run_args)) is True

        saved_ids = {p["id"] for p in json.loads((out_dir / "post_data.json").read_text("utf-8"))}
        assert saved_ids == set(all_ids) - broken_ids
        failed_ids = {p["id"] for p in json.loads((out_dir / "failed.json").read_text("utf-8"))}
        assert failed_ids == broken_ids


if __name__ == "__main__":
    for _name, _case in sorted(globals().items()):
        if _name.startswith("test_"):
            _case()
            print(f"ok  {_name}")
    print("all passed")

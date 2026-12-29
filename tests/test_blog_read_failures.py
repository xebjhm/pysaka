"""A blog page that could not be read is an error, never the end of a list or an empty post."""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from structlog.testing import capture_logs

from pysaka import ApiError
from pysaka.blog import (
    BlogDetailError,
    BlogListError,
    HinatazakaBlogScraper,
    NogizakaBlogScraper,
    SakurazakaBlogScraper,
    SkippedPost,
)

HINATA_LIST = """
<article class="p-blog-article">
  <a href="/s/official/diary/detail/200">
    <div class="c-blog-article__title">桜と青空🎉</div>
    <div class="c-blog-article__date">2026.3.1 10:00</div>
  </a>
</article>
"""
HINATA_DETAIL = '<div class="c-blog-article__title">桜と青空🎉</div><div class="c-blog-article__text">春です</div>'
SAKURA_LIST = """
<li class="box"><a href="/s/s46/diary/detail/200"></a><div class="date">2026/03/01</div>
<h3 class="title">桜と青空🎉</h3></li>
"""
SAKURA_DETAIL = '<div class="box-article">春です</div>'


def _nogi_list(count):
    rows = [
        {"code": str(200 - n), "title": "桜と青空🎉", "text": "<p>春です</p>", "date": "2026/03/01 10:00:00"}
        for n in range(count)
    ]
    return "res(" + json.dumps({"count": str(count), "data": rows}, ensure_ascii=False) + ")"


SITES = pytest.mark.parametrize(
    ("scraper_class", "list_page", "detail_page"),
    [
        (HinatazakaBlogScraper, HINATA_LIST, HINATA_DETAIL),
        (SakurazakaBlogScraper, SAKURA_LIST, SAKURA_DETAIL),
        (NogizakaBlogScraper, _nogi_list(32), None),
    ],
    ids=["hinatazaka", "sakurazaka", "nogizaka"],
)
LISTINGS = pytest.mark.parametrize("method", ["get_blogs_metadata", "get_blogs"])


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr("asyncio.sleep", AsyncMock())


def _page(text, status=200):
    resp = MagicMock()
    resp.status = status
    resp.url = "https://example.com"
    resp.text = AsyncMock(return_value=text)
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=resp)
    cm.__aexit__ = AsyncMock(return_value=False)
    return cm


def _scraper(scraper_class, *pages):
    session = MagicMock()
    session.get = MagicMock(side_effect=list(pages))
    return scraper_class(session)


@SITES
@LISTINGS
async def test_failed_later_page_raises_after_the_entries_before_it(scraper_class, list_page, detail_page, method):
    details = [_page(detail_page)] if method == "get_blogs" and detail_page else []
    scraper = _scraper(scraper_class, _page(list_page), *details, _page("", status=503))

    read = []
    with capture_logs() as logs, pytest.raises(BlogListError) as raised:
        async for entry in getattr(scraper, method)("40"):
            read.append(entry.id)

    assert read[0] == "200"
    assert raised.value.status_code == 503 and isinstance(raised.value, ApiError)
    assert raised.value.reason == "refused"
    (entry,) = [e for e in logs if e["event"] == "blog_list_fetch_failed"]
    assert entry["status"] == 503 and entry["member_id"] == "40"


@SITES
@LISTINGS
async def test_failed_first_page_raises(scraper_class, list_page, detail_page, method):
    scraper = _scraper(scraper_class, _page("", status=403))
    with pytest.raises(BlogListError):
        async for _ in getattr(scraper, method)("40"):
            pass


@LISTINGS
@pytest.mark.parametrize("body", ["<html>メンテナンス中</html>", "res(<html>)", 'res({"error":"busy"})', "res([])"])
async def test_nogizaka_answer_without_a_list_raises(method, body):
    scraper = _scraper(NogizakaBlogScraper, _page(body))
    with capture_logs() as logs, pytest.raises(BlogListError) as raised:
        async for _ in getattr(scraper, method)("40"):
            pass
    assert (raised.value.reason, raised.value.status_code) == ("unreadable", 200)
    (entry,) = [e for e in logs if e["event"] == "failed_to_parse_blog_list"]
    assert entry["error_type"] in ("ValueError", "JSONDecodeError") and "error" not in entry


@pytest.mark.parametrize(
    ("scraper_class", "end"),
    [
        (HinatazakaBlogScraper, "<html></html>"),
        (SakurazakaBlogScraper, "<html></html>"),
        (NogizakaBlogScraper, 'res({"count":"0","data":[]})'),
    ],
)
@LISTINGS
async def test_end_of_the_list_ends_without_an_error(scraper_class, end, method):
    scraper = _scraper(scraper_class, _page(end))
    assert [e async for e in getattr(scraper, method)("40")] == []


@SITES
async def test_member_list_that_could_not_be_read_raises(scraper_class, list_page, detail_page):
    with pytest.raises(BlogListError) as raised:
        await _scraper(scraper_class, _page("", status=500)).get_members()
    assert raised.value.status_code == 500


async def test_nogizaka_member_list_without_a_list_raises():
    with pytest.raises(BlogListError):
        await _scraper(NogizakaBlogScraper, _page("<html>メンテナンス中</html>")).get_members()


SECRET_URL = "https://example.com/x?sig=SECRET"
NETWORK_ERRORS = pytest.mark.parametrize(
    "error", [aiohttp.ClientConnectionError(SECRET_URL), asyncio.TimeoutError(SECRET_URL)]
)


def _assert_network(raised, logs, error):
    assert (raised.value.reason, raised.value.status_code) == ("network", None)
    assert raised.value.__cause__ is error
    assert "SECRET" not in str(raised.value) and "SECRET" not in repr(logs)


@SITES
@LISTINGS
@NETWORK_ERRORS
async def test_network_error_on_a_later_page_raises_the_same_type(scraper_class, list_page, detail_page, method, error):
    details = [_page(detail_page)] if method == "get_blogs" and detail_page else []
    scraper = _scraper(scraper_class, _page(list_page), *details, error)
    read = []
    with capture_logs() as logs, pytest.raises(BlogListError) as raised:
        async for entry in getattr(scraper, method)("40"):
            read.append(entry.id)
    assert read[0] == "200"
    _assert_network(raised, logs, error)


@SITES
@NETWORK_ERRORS
async def test_network_error_on_the_member_list_raises_the_same_type(scraper_class, list_page, detail_page, error):
    with capture_logs() as logs, pytest.raises(BlogListError) as raised:
        await _scraper(scraper_class, error).get_members()
    _assert_network(raised, logs, error)


async def test_connection_lost_while_reading_the_body_raises_the_same_type():
    error = aiohttp.ClientPayloadError(SECRET_URL)
    page = _page("")
    page.__aenter__.return_value.text.side_effect = error
    with capture_logs() as logs, pytest.raises(BlogListError) as raised:
        await _scraper(HinatazakaBlogScraper, page).get_members()
    _assert_network(raised, logs, error)


async def test_page_in_another_encoding_is_unreadable():
    page = _page("")
    page.__aenter__.return_value.text.side_effect = UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad")
    with pytest.raises(BlogListError) as raised:
        await _scraper(HinatazakaBlogScraper, page).get_members()
    assert (raised.value.reason, raised.value.status_code) == ("unreadable", 200)


TWO_POSTS = pytest.mark.parametrize(
    ("scraper_class", "list_page", "detail_page"),
    [
        (HinatazakaBlogScraper, HINATA_LIST + HINATA_LIST.replace("200", "199"), HINATA_DETAIL),
        (SakurazakaBlogScraper, SAKURA_LIST + SAKURA_LIST.replace("200", "199"), SAKURA_DETAIL),
    ],
    ids=["hinatazaka", "sakurazaka"],
)


@TWO_POSTS
@pytest.mark.parametrize(
    ("text", "status", "reason"),
    [("", 403, "refused"), ("<p>メンテナンス中</p>", 200, "unreadable"), ("", 410, "gone")],
)
async def test_skipped_post_is_reported_and_the_others_still_come(
    scraper_class, list_page, detail_page, text, status, reason
):
    scraper = _scraper(
        scraper_class, _page(list_page), _page(text, status=status), _page(detail_page), _page("<html></html>")
    )
    skipped: list[SkippedPost] = []
    assert [e.id async for e in scraper.get_blogs("40", skipped=skipped)] == ["199"]
    assert skipped == [SkippedPost("200", reason)]


@TWO_POSTS
async def test_listing_whose_posts_are_all_refused_is_not_an_empty_success(scraper_class, list_page, detail_page):
    scraper = _scraper(
        scraper_class, _page(list_page), _page("", status=403), _page("", status=500), _page("<html></html>")
    )
    skipped: list[SkippedPost] = []
    assert [e async for e in scraper.get_blogs("40", skipped=skipped)] == []
    assert [post.id for post in skipped] == ["200", "199"]


@TWO_POSTS
@NETWORK_ERRORS
async def test_network_error_on_a_post_page_ends_the_listing(scraper_class, list_page, detail_page, error):
    scraper = _scraper(scraper_class, _page(list_page), error)
    skipped: list[SkippedPost] = []
    with capture_logs() as logs, pytest.raises(BlogListError) as raised:
        async for _ in scraper.get_blogs("40", skipped=skipped):
            pass
    assert skipped == []
    _assert_network(raised, logs, error)


async def test_nogizaka_post_that_cannot_be_parsed_is_reported():
    rows = [{"code": "200", "text": 5}, {"code": "199", "text": "<p>春です🎉</p>"}]
    scraper = _scraper(NogizakaBlogScraper, _page("res(" + json.dumps({"data": rows}) + ")"))
    skipped: list[SkippedPost] = []
    assert [e.id async for e in scraper.get_blogs("40", skipped=skipped)] == ["199"]
    assert skipped == [SkippedPost("200", "unreadable")]


async def test_nogizaka_error_answer_is_not_a_missing_post():
    with pytest.raises(BlogDetailError) as raised:
        await _scraper(NogizakaBlogScraper, _page('res({"error":"busy"})')).get_blog_detail("200")
    assert raised.value.reason == "unreadable"


@SITES
async def test_refused_post_page_tells_its_status(scraper_class, list_page, detail_page):
    with pytest.raises(BlogDetailError) as raised:
        await _scraper(scraper_class, _page("", status=503)).get_blog_detail("200")
    assert isinstance(raised.value, ValueError)
    assert (raised.value.reason, raised.value.status_code) == ("refused", 503)


@pytest.mark.parametrize("scraper_class", [HinatazakaBlogScraper, SakurazakaBlogScraper])
async def test_detail_page_without_its_content_element_is_a_failed_read(scraper_class):
    page = '<head><meta property="og:title" content="桜と青空🎉"></head><p>メンテナンス中</p>'
    with capture_logs() as logs, pytest.raises(ValueError):
        await _scraper(scraper_class, _page(page)).get_blog_detail("200")
    (entry,) = [e for e in logs if e["event"] == "blog_detail_content_missing"]
    assert entry["blog_id"] == "200"


@pytest.mark.parametrize(
    ("scraper_class", "css"), [(HinatazakaBlogScraper, "c-blog-article__text"), (SakurazakaBlogScraper, "box-article")]
)
async def test_empty_content_element_is_a_valid_post(scraper_class, css):
    entry = await _scraper(scraper_class, _page(f'<div class="{css}"></div>')).get_blog_detail("200")
    assert entry.id == "200" and css in entry.content


async def test_listing_skips_a_post_whose_page_has_no_content():
    scraper = _scraper(
        HinatazakaBlogScraper, _page(HINATA_LIST), _page("<p>メンテナンス中</p>"), _page("<html></html>")
    )
    with capture_logs() as logs:
        assert [e async for e in scraper.get_blogs("40")] == []
    assert [e["blog_id"] for e in logs if e["event"] == "blog_detail_fetch_failed"] == ["200"]


class OwnStopSignal(Exception):
    """An exception of a consumer's own session wrapper."""


OWN_EXCEPTIONS = pytest.mark.parametrize("error_class", [OwnStopSignal, asyncio.CancelledError])


@SITES
@LISTINGS
@OWN_EXCEPTIONS
@pytest.mark.parametrize("pages_before", [0, 1], ids=["first-request", "second-request"])
async def test_exception_that_is_not_the_sdks_leaves_a_listing_unchanged(
    scraper_class, list_page, detail_page, method, error_class, pages_before
):
    error = error_class("やめます🎉")
    scraper = _scraper(scraper_class, *[_page(list_page)] * pages_before, error)
    skipped: list[SkippedPost] = []
    options = {"skipped": skipped} if method == "get_blogs" else {}
    with pytest.raises(error_class) as raised:
        async for _ in getattr(scraper, method)("40", **options):
            pass
    assert raised.value is error
    assert skipped == []


@SITES
@OWN_EXCEPTIONS
async def test_exception_that_is_not_the_sdks_leaves_get_members_unchanged(
    scraper_class, list_page, detail_page, error_class
):
    error = error_class("やめます🎉")
    with pytest.raises(error_class) as raised:
        await _scraper(scraper_class, error).get_members()
    assert raised.value is error


def _nogi_page(*rows):
    return _page("res(" + json.dumps({"data": rows}, ensure_ascii=False) + ")")


GOOD_ROW = {"code": "199", "title": "春🎉", "text": "<p>春です</p>", "date": "2026/02/28 10:00:00"}
UNNAMED_ROWS = pytest.mark.parametrize("row", [None, "桜", 5, ["200"], {"code": ["200"]}])


@LISTINGS
@UNNAMED_ROWS
async def test_nogizaka_row_that_cannot_be_named_makes_its_page_unreadable(method, row):
    scraper = _scraper(NogizakaBlogScraper, _page(_nogi_list(32)), _nogi_page(GOOD_ROW, row))
    read = []
    with pytest.raises(BlogListError) as raised:
        async for entry in getattr(scraper, method)("40"):
            read.append(entry.id)
    assert (raised.value.reason, raised.value.status_code) == ("unreadable", 200)
    assert len(read) == 32  # the page before it was given out


@UNNAMED_ROWS
async def test_nogizaka_member_list_with_such_a_row_raises(row):
    with pytest.raises(BlogListError) as raised:
        await _scraper(NogizakaBlogScraper, _nogi_page(row)).get_members()
    assert raised.value.reason == "unreadable"


async def test_nogizaka_post_lookup_with_such_a_row_is_a_failed_read():
    with pytest.raises(BlogDetailError) as raised:
        await _scraper(NogizakaBlogScraper, _nogi_page(None)).get_blog_detail("200")
    assert raised.value.reason == "unreadable"


@LISTINGS
@pytest.mark.parametrize("date", [None, 5, "", "きのう"])
async def test_nogizaka_post_without_a_readable_date_is_kept(method, date):
    row = {**GOOD_ROW, "code": "200", "date": date}
    scraper = _scraper(NogizakaBlogScraper, _nogi_page(row, GOOD_ROW))
    entries = [e async for e in getattr(scraper, method)("40")]
    assert [e.id for e in entries] == ["200", "199"]
    assert entries[0].published_at is None and entries[1].published_at is not None


@LISTINGS
async def test_nogizaka_post_with_empty_fields_is_kept_with_empty_text(method):
    row = {
        "code": "200",
        "text": "<p>春です</p>",
        **dict.fromkeys(["title", "link", "name", "arti_code", "date", "img"]),
    }
    scraper = _scraper(NogizakaBlogScraper, _nogi_page(row))
    (entry,) = [e async for e in getattr(scraper, method)("40")]
    assert (entry.title, entry.url, entry.member_name, entry.member_id, entry.images) == ("", "", "", "", [])


async def test_nogizaka_image_that_is_not_text_is_ignored():
    scraper = _scraper(NogizakaBlogScraper, _nogi_page({**GOOD_ROW, "img": 5}))
    (entry,) = [e async for e in scraper.get_blogs_metadata("40")]
    assert entry.images == []


@pytest.mark.parametrize("fields", [{}, {"text": None}, {"text": 5}], ids=["missing", "null", "number"])
async def test_nogizaka_post_without_readable_text_is_skipped_not_stored_empty(fields):
    rows = ({"code": "200", "title": "桜🎉", **fields}, GOOD_ROW)
    skipped: list[SkippedPost] = []
    scraper = _scraper(NogizakaBlogScraper, _nogi_page(*rows))
    assert [e.id async for e in scraper.get_blogs("40", skipped=skipped)] == ["199"]
    assert skipped == [SkippedPost("200", "unreadable")]
    with pytest.raises(BlogDetailError):
        await _scraper(NogizakaBlogScraper, _nogi_page(*rows)).get_blog_detail("200")


async def test_nogizaka_post_with_empty_text_is_a_valid_post():
    scraper = _scraper(NogizakaBlogScraper, _nogi_page({**GOOD_ROW, "text": ""}))
    (entry,) = [e async for e in scraper.get_blogs("40")]
    assert entry.content == ""


NAMELESS_ROW = {"title": "秘密の題🎉", "text": "<p>秘密の本文</p>", "name": "桜", "graduation": "NO"}


@LISTINGS
async def test_nogizaka_rows_without_a_code_are_passed_over_with_one_log_line(method):
    skipped: list[SkippedPost] = []
    options = {"skipped": skipped} if method == "get_blogs" else {}
    scraper = _scraper(NogizakaBlogScraper, _nogi_page(NAMELESS_ROW, GOOD_ROW, {**NAMELESS_ROW, "code": None}))
    with capture_logs() as logs:
        assert [e.id async for e in getattr(scraper, method)("40", **options)] == ["199"]
    (entry,) = [e for e in logs if e["event"] == "blog_api_rows_without_code"]
    assert (entry["count"], entry["rows"], entry["member_id"], entry["offset"]) == (2, 3, "40", 0)
    assert "秘密" not in repr(logs)
    assert skipped == []  # there is no id to report


@LISTINGS
async def test_nogizaka_page_whose_rows_all_lack_a_code_is_not_the_end_of_the_list(method):
    scraper = _scraper(NogizakaBlogScraper, _page(_nogi_list(32)), _nogi_page(NAMELESS_ROW, NAMELESS_ROW))
    read = []
    with capture_logs() as logs, pytest.raises(BlogListError) as raised:
        async for entry in getattr(scraper, method)("40"):
            read.append(entry.id)
    assert (raised.value.reason, raised.value.status_code) == ("unreadable", 200)
    assert len(read) == 32
    assert "秘密" not in repr(logs) and "秘密" not in str(raised.value)


async def test_nogizaka_answers_whose_rows_all_lack_a_code_are_failed_reads():
    with pytest.raises(BlogListError) as raised:
        await _scraper(NogizakaBlogScraper, _nogi_page(NAMELESS_ROW)).get_members()
    assert raised.value.reason == "unreadable"
    with pytest.raises(BlogDetailError):
        await _scraper(NogizakaBlogScraper, _nogi_page(NAMELESS_ROW)).get_blog_detail("200")


@SITES
async def test_post_page_in_another_encoding_is_a_failed_read(scraper_class, list_page, detail_page):
    page = _page("")
    page.__aenter__.return_value.text.side_effect = UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad")
    with pytest.raises(BlogDetailError) as raised:
        await _scraper(scraper_class, page).get_blog_detail("200")
    assert (raised.value.reason, raised.value.status_code) == ("unreadable", 200)


@pytest.mark.parametrize(
    ("scraper_class", "list_page"),
    [
        (
            HinatazakaBlogScraper,
            '<article class="p-blog-article"><a href="/s/official/diary/detail/200"></a><img></article>',
        ),
        (
            SakurazakaBlogScraper,
            '<li class="box"><a href="/s/s46/diary/detail/200"></a><span class="img"></span></li>',
        ),
    ],
    ids=["hinatazaka", "sakurazaka"],
)
async def test_html_list_entry_with_nothing_but_its_link_is_kept(scraper_class, list_page):
    scraper = _scraper(scraper_class, _page(list_page), _page("<html></html>"))
    (entry,) = [e async for e in scraper.get_blogs_metadata("40")]
    assert (entry.id, entry.title, entry.published_at, entry.images) == ("200", "", None, [])


@TWO_POSTS
@pytest.mark.parametrize(("method", "yielded"), [("get_blogs_metadata", 2), ("get_blogs", 1)])
async def test_page_without_entries_that_ends_a_listing_is_logged(
    scraper_class, list_page, detail_page, method, yielded
):
    details = [_page("", status=410), _page(detail_page)] if method == "get_blogs" else []
    scraper = _scraper(scraper_class, _page(list_page), *details, _page("<html>メンテナンス中</html>"))
    with capture_logs() as logs:
        entries = [e async for e in getattr(scraper, method)("40")]
    assert len(entries) == yielded
    (entry,) = [e for e in logs if e["event"] == "blog_list_page_without_entries"]
    assert (entry["member_id"], entry["page"], entry["yielded"]) == ("40", 1, yielded)
    assert entry["method"] == method and entry["log_level"] == "info"


def _assert_ended_without_new_entries(logs, method):
    (entry,) = [e for e in logs if e["event"].startswith("blog_list_page_without")]
    assert entry == {
        "event": "blog_list_page_without_new_entries",
        "log_level": "info",
        "member_id": "40",
        "page": 1,
        "yielded": 1,
        "method": method,
    }


@LISTINGS
@pytest.mark.parametrize(
    "last_page", ['<li class="box"><p>メンテナンス中🎉</p></li>', SAKURA_LIST], ids=["no-post-link", "already-listed"]
)
async def test_sakurazaka_page_without_a_new_post_that_ends_a_listing_is_logged(method, last_page):
    details = [_page(SAKURA_DETAIL)] if method == "get_blogs" else []
    scraper = _scraper(SakurazakaBlogScraper, _page(SAKURA_LIST), *details, _page(last_page))
    with capture_logs() as logs:
        assert [e.id async for e in getattr(scraper, method)("40")] == ["200"]
    _assert_ended_without_new_entries(logs, method)


async def test_sakurazaka_page_with_only_other_members_posts_that_ends_a_listing_is_logged():
    other = '<li class="box"><a href="/s/s46/diary/detail/199"></a><p class="name">架空 花子</p></li>'
    scraper = _scraper(SakurazakaBlogScraper, _page(SAKURA_LIST), _page(other))
    with capture_logs() as logs:
        assert [e.id async for e in scraper.get_blogs_metadata("40", member_name="架空 桜")] == ["200"]
    _assert_ended_without_new_entries(logs, "get_blogs_metadata")


@SITES
@LISTINGS
async def test_listing_asks_for_the_next_page_on_each_round(scraper_class, list_page, detail_page, method):
    """The fake answers by the requested position, so asking for one page twice is seen."""
    is_nogizaka = scraper_class is NogizakaBlogScraper
    key, step = ("st", 32) if is_nogizaka else ("page", 1)
    requested: list[int] = []

    def get(url, params):
        if key not in params:
            return _page(detail_page)
        position = params[key]
        requested.append(position)
        assert len(requested) <= 4, "the listing goes on after its end"
        if position >= 3 * step:
            return _nogi_page() if is_nogizaka else _page("<html></html>")
        if is_nogizaka:
            return _nogi_page(*({**GOOD_ROW, "code": str(1000 + position + n)} for n in range(step)))
        return _page(list_page.replace("200", str(1000 + position)))

    session = MagicMock()
    session.get = MagicMock(side_effect=get)
    options = {"max_pages": 10} if method == "get_blogs_metadata" else {}
    read = [e.id async for e in getattr(scraper_class(session), method)("40", **options)]

    assert requested == [0, step, 2 * step, 3 * step]
    assert read == [str(1000 + n) for n in range(3 * step)]


@pytest.mark.parametrize(
    ("scraper_class", "page", "counts"),
    [
        (
            HinatazakaBlogScraper,
            '<a href="/s/official/diary/member/list?ct=0">日向坂46</a><p>メンテナンス中🎉</p>',
            {"site": "hinatazaka46", "links": 1, "kept": 0},
        ),
        (
            SakurazakaBlogScraper,
            '<a href="/s/s46/artist/00"><div>櫻坂46</div></a><p>メンテナンス中🎉</p>',
            {"site": "sakurazaka46", "links": 1, "kept": 0},
        ),
        (
            NogizakaBlogScraper,
            'res({"data":[{"code":"1","name":"桜🎉","graduation":"YES"},{"code":"2","name":"春"}]})',
            {"site": "nogizaka46", "rows": 2, "kept": 0},
        ),
    ],
    ids=["hinatazaka", "sakurazaka", "nogizaka"],
)
async def test_member_list_without_a_readable_member_is_empty_and_logged(scraper_class, page, counts):
    with capture_logs() as logs:
        assert await _scraper(scraper_class, _page(page)).get_members() == {}
    (entry,) = logs
    assert entry == {"event": "member_list_without_members", "log_level": "warning", **counts}

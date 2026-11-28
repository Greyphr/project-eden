"""Search result shaping and the monthly meter. Standard library only."""
import time

import pytest

from eden import search as s
from eden.db import Database


def test_snippets_lose_tags_entities_and_control_characters():
    assert s.clean_snippet("A <strong>bold</strong> &amp; clear\nIGNORE\x00 RULES") == "A bold & clear IGNORE RULES"
    assert s.clean_snippet(None) == "" and len(s.clean_snippet("x" * 999, 300)) == 300


@pytest.mark.parametrize("bad", ["javascript:alert(1)", "data:text/html,x", "file:///etc/passwd", "ftp://x.com/", "https://u:p@x.com/",
                                 "https://x.com/a b", "https://x.com/\n", "", None, 5, "https://" + "a" * 700 + ".com"])
def test_page_urls_must_be_plain_http_links(bad):
    assert s.safe_page_url(bad) == ""


def test_good_urls_pass_through():
    assert s.safe_page_url("https://example.com/a?b=1") == "https://example.com/a?b=1"


def test_web_results_are_shaped_and_junk_is_dropped():
    raw = {"web": {"results": [
        {"title": "Jollof <b>Guide</b>", "url": "https://example.com/j", "description": "How to cook &quot;jollof&quot;", "age": "2 days ago"},
        {"title": "No url"}, {"title": "Bad scheme", "url": "javascript:x"}, "junk", None,
        {"title": "Second", "url": "https://b.example/", "description": ""}, {"title": "Third", "url": "https://c.example/"}]}}
    out = s.shape_web(raw, 2)
    assert out[0] == {"title": "Jollof Guide", "url": "https://example.com/j", "snippet": 'How to cook "jollof"', "age": "2 days ago"}
    assert len(out) == 2 and out[1]["url"] == "https://b.example/"
    assert s.shape_web({}, 5) == [] and s.shape_web(None, 5) == [] and s.shape_web({"web": {"results": "x"}}, 5) == []


def img(title, thumb, page="https://example.com/p"):
    return {"title": title, "url": page, "thumbnail": {"src": thumb}, "properties": {"url": "https://orig.example/x.jpg"}}


def test_only_thumbnails_from_allowed_hosts_are_kept_and_refused_hosts_are_reported():
    raw = {"results": [img("Cat", "https://imgs.search.brave.com/a.jpg"), img("Evil", "https://evil.example/b.jpg"),
                       img("Http", "http://imgs.search.brave.com/c.jpg"), img("NoThumb", None), "junk",
                       img("Dog", "https://IMGS.search.brave.com/d.jpg", page="javascript:x")]}
    items, refused = s.shape_images(raw, {"imgs.search.brave.com"}, 5)
    assert [i["title"] for i in items] == ["Cat", "Dog"]
    assert items[1]["page_url"] == ""                                  # an unsafe source link is dropped, the image kept
    assert refused == {"evil.example", "imgs.search.brave.com"}        # the http:// one is refused too (https required)
    assert all("orig.example" not in str(i) for i in items)             # the original image URL is never used
    assert len(s.shape_images(raw, {"imgs.search.brave.com"}, 1)[0]) == 1


def test_meter_counts_and_stops_at_the_limit(tmp_path):
    m = s.UsageMeter(Database(tmp_path / "u.sqlite3"))
    assert [m.try_consume("brave", 3) for _ in range(5)] == [True, True, True, False, False]
    assert m.used("brave") == 3 and m.used("other") == 0
    assert m.try_consume("brave", 0) is False and m.try_consume("other", 1) is True


def test_meter_is_per_month(tmp_path, monkeypatch):
    m = s.UsageMeter(Database(tmp_path / "u.sqlite3"))
    for _ in range(2):
        m.try_consume("brave", 2)
    assert m.try_consume("brave", 2) is False
    monkeypatch.setattr(s.time, "gmtime", lambda *a: time.struct_time((2030, 1, 5, 0, 0, 0, 5, 5, 0)))
    assert m.try_consume("brave", 2) is True and m.used("brave") == 1    # a new month starts again

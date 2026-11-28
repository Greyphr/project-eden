"""Safe page fetching: URL rules, public-address checks, redirects, caps and text extraction.
Uses a fake network and a fake DNS resolver, so it runs with the standard library only."""
import asyncio
import re

import pytest

from eden.webfetch import (ConnectFailed, FetchError, RawResponse, SafeFetcher, check_ips, html_to_text, parse_url,
                           scrub_text)

PUBLIC = "93.184.216.34"


# ------------------------------------------------------------------ URL rules
@pytest.mark.parametrize("url", [
    "ftp://example.com/x", "file:///etc/passwd", "javascript:alert(1)", "gopher://example.com", "//example.com/x", "example.com",
    "http://127.0.0.1/", "http://[::1]/", "http://169.254.169.254/latest/meta-data/", "http://10.0.0.5/", "http://192.168.1.1/",
    "http://0x7f.1/", "http://127.1/", "http://2130706433/", "http://localhost/", "http://speaker:9000/", "http://caddy/",
    "http://eden.internal/", "http://printer.local/", "http://router.lan/", "http://svc.cluster.local/", "http://a.localhost/",
    "https://user:pass@example.com/", "https://example.com:8080/", "https://example.com:22/", "https://exa mple.com/",
    "https://example.com/a b", "", "   ", "https://" + "a" * 70 + ".com/", "https://example.com/" + "x" * 3000,
])
def test_unsafe_or_unusable_links_are_refused(url):
    with pytest.raises(FetchError):
        parse_url(url)


def test_normal_links_are_accepted_and_normalised():
    t = parse_url("HTTPS://Example.COM./a/b?q=1#frag")
    assert (t.scheme, t.host, t.path) == ("https", "example.com", "/a/b?q=1")
    assert parse_url("http://example.org").path == "/"
    assert parse_url("https://example.com:443/x").host == "example.com"
    assert parse_url("https://bücher.de/").host == "xn--bcher-kva.de"


@pytest.mark.parametrize("ip", [
    "127.0.0.1", "10.1.2.3", "172.16.0.1", "192.168.0.1", "169.254.169.254", "100.64.0.1", "0.0.0.0", "224.0.0.1", "240.0.0.1",
    "::1", "fe80::1", "fc00::1", "::ffff:127.0.0.1", "::ffff:10.0.0.1", "64:ff9b::7f00:1", "2002:7f00:1::1", "ff02::1",
])
def test_non_public_addresses_are_refused(ip):
    with pytest.raises(FetchError):
        check_ips([ip])


def test_one_bad_address_poisons_the_whole_answer():
    with pytest.raises(FetchError):
        check_ips([PUBLIC, "10.0.0.1"])          # a site that resolves to both a public and a private address
    with pytest.raises(FetchError):
        check_ips([])
    assert check_ips([PUBLIC, "2606:2800:220:1:248:1893:25c8:1946"]) == [PUBLIC, "2606:2800:220:1:248:1893:25c8:1946"]


# ------------------------------------------------------------------ fetching with a fake network
def make_fetcher(pages, dns=None, calls=None):
    """pages: {(host, path): RawResponse}. dns: {host: [addresses]} (default: everything is public)."""
    async def resolver(host):
        return (dns or {}).get(host, [PUBLIC])

    async def transport(scheme, host, ip, path, max_bytes, want_body):
        if calls is not None:
            calls.append((scheme, host, ip, path))
        r = pages.get((host, path))
        if r is None:
            return RawResponse(404, {"content-type": "text/html"})
        if r.status in (301, 302, 303, 307, 308) or not want_body(r.status, r.headers):
            return RawResponse(r.status, r.headers)
        return RawResponse(r.status, r.headers, r.body[:max_bytes], len(r.body) > max_bytes)
    return SafeFetcher(transport=transport, resolver=resolver, max_bytes=2000)


def page(html, ct="text/html; charset=utf-8", status=200):
    return RawResponse(status, {"content-type": ct}, html.encode())


def run(coro):
    return asyncio.run(coro)


ARTICLE = ("<html><head><title>Jollof Rice Guide</title><script>evil()</script></head><body><nav>Home | About | Login</nav>"
           "<h1>How to cook jollof</h1><p>Start with good tomatoes.</p><ul><li>Rice</li><li>Pepper</li></ul>"
           "<p>" + "Simmer slowly and stir. " * 12 + "</p><footer>Copyright</footer></body></html>")


def test_a_page_is_reduced_to_titled_plain_text_without_scripts_or_menus():
    f = make_fetcher({("example.com", "/jollof"): page(ARTICLE)})
    out = run(f.fetch("https://example.com/jollof"))
    assert out["title"] == "Jollof Rice Guide" and out["url"] == "https://example.com/jollof"
    assert "# How to cook jollof" in out["text"] and "- Rice" in out["text"] and "good tomatoes" in out["text"]
    assert "evil()" not in out["text"] and "Login" not in out["text"] and "Copyright" not in out["text"]


def test_the_connection_goes_to_the_checked_address_with_the_site_name_kept():
    calls = []
    f = make_fetcher({("example.com", "/"): page(ARTICLE)}, calls=calls)
    run(f.fetch("https://example.com/"))
    assert calls == [("https", "example.com", PUBLIC, "/")]


def test_a_site_that_resolves_to_a_private_address_is_never_contacted():
    calls = []
    f = make_fetcher({("evil.example", "/"): page("<p>secret</p>")}, dns={"evil.example": ["192.168.1.10"]}, calls=calls)
    with pytest.raises(FetchError):
        run(f.fetch("https://evil.example/"))
    assert calls == []


def test_a_redirect_to_an_internal_address_is_blocked_before_any_request_to_it():
    calls = []
    pages = {("example.com", "/go"): RawResponse(302, {"location": "http://169.254.169.254/latest/meta-data/"})}
    f = make_fetcher(pages, calls=calls)
    with pytest.raises(FetchError):
        run(f.fetch("https://example.com/go"))
    assert calls == [("https", "example.com", PUBLIC, "/go")]


def test_a_redirect_to_a_hostname_that_resolves_privately_is_blocked():
    calls = []
    pages = {("example.com", "/go"): RawResponse(301, {"location": "https://sneaky.example/admin"})}
    f = make_fetcher(pages, dns={"sneaky.example": ["10.0.0.7"]}, calls=calls)
    with pytest.raises(FetchError):
        run(f.fetch("https://example.com/go"))
    assert len(calls) == 1


def test_relative_and_cross_site_redirects_are_followed_and_rechecked():
    pages = {("a.example", "/x"): RawResponse(302, {"location": "/y"}),
             ("a.example", "/y"): RawResponse(307, {"location": "https://b.example/z"}),
             ("b.example", "/z"): page(ARTICLE)}
    out = run(make_fetcher(pages).fetch("https://a.example/x"))
    assert out["url"] == "https://b.example/z" and out["title"] == "Jollof Rice Guide"


def test_redirect_loops_stop():
    pages = {("a.example", "/x"): RawResponse(302, {"location": "/x"})}
    with pytest.raises(FetchError, match="too many"):
        run(make_fetcher(pages).fetch("https://a.example/x"))


def test_a_redirect_to_a_non_web_scheme_is_refused():
    pages = {("a.example", "/x"): RawResponse(302, {"location": "file:///etc/passwd"})}
    with pytest.raises(FetchError):
        run(make_fetcher(pages).fetch("https://a.example/x"))


def test_files_that_are_not_text_pages_are_refused_without_downloading_them():
    pages = {("example.com", "/v.mp4"): RawResponse(200, {"content-type": "video/mp4"}, b"\x00" * 10_000),
             ("example.com", "/f.pdf"): RawResponse(200, {"content-type": "application/pdf"}, b"%PDF"),
             ("example.com", "/none"): RawResponse(200, {}, b"hi")}
    f = make_fetcher(pages)
    for path in ("/v.mp4", "/f.pdf", "/none"):
        with pytest.raises(FetchError, match="not a web page"):
            run(f.fetch("https://example.com" + path))


@pytest.mark.parametrize("status,words", [(404, "not found"), (410, "not found"), (403, "access denied"), (401, "access denied"),
                                          (429, "limiting"), (500, "error (500)"), (503, "error (503)")])
def test_http_errors_become_clear_messages(status, words):
    f = make_fetcher({("example.com", "/"): RawResponse(status, {"content-type": "text/html"}, b"x")})
    with pytest.raises(FetchError, match=re.escape(words)):
        run(f.fetch("https://example.com/"))


def test_big_pages_are_cut_at_the_byte_cap_and_the_text_cap():
    big = page("<p>" + "word " * 5000 + "</p>")                   # far over the 2000-byte test cap
    out = run(make_fetcher({("example.com", "/"): big}).fetch("https://example.com/", max_chars=500))
    assert out["truncated"] is True and len(out["text"]) <= 500


def test_plain_text_and_encodings_are_handled():
    f = make_fetcher({("example.com", "/t"): page("Hello  \u200bworld\x00!", ct="text/plain"),
                      ("example.com", "/l"): RawResponse(200, {"content-type": "text/html; charset=latin-1"}, "<p>caf\xe9 au lait</p>".encode("latin-1"))})
    assert run(f.fetch("https://example.com/t"))["text"] == "Hello world!"      # zero-width and control chars removed
    assert "café au lait" in run(f.fetch("https://example.com/l"))["text"]
    unknown = make_fetcher({("example.com", "/u"): RawResponse(200, {"content-type": "text/html; charset=nonsense"}, b"<p>ok fine</p>")})
    assert "ok fine" in run(unknown.fetch("https://example.com/u"))["text"]


def test_a_failed_connection_tries_the_next_address_then_gives_up_politely():
    tried = []

    async def resolver(host):
        return [PUBLIC, "93.184.216.35", "93.184.216.36"]

    async def transport(scheme, host, ip, path, max_bytes, want_body):
        tried.append(ip)
        raise ConnectFailed("down")
    f = SafeFetcher(transport=transport, resolver=resolver)
    with pytest.raises(FetchError, match="could not connect"):
        run(f.fetch("https://example.com/"))
    assert tried == [PUBLIC, "93.184.216.35"]                          # two attempts at most


def test_a_slow_site_times_out(monkeypatch):
    import eden.webfetch as w
    monkeypatch.setattr(w, "TOTAL_TIMEOUT_S", 0.05)

    async def resolver(host):
        return [PUBLIC]

    async def transport(*a):
        await asyncio.sleep(1)
    with pytest.raises(FetchError, match="too long"):
        run(SafeFetcher(transport=transport, resolver=resolver).fetch("https://example.com/"))


def test_a_page_with_an_unclosed_nav_still_yields_its_content():
    html = "<html><body><nav>menu<h1>Real title</h1><p>" + "Important content here. " * 15 + "</p></body></html>"
    title, text = html_to_text(html)
    assert "Important content here." in text


def test_malformed_markup_never_crashes():
    for junk in ("<<<>>>", "<p", "<script>", "</div></div>", "\x00\x01", "<a href=''><b></a></b>", ""):
        html_to_text(junk)


def test_a_javascript_only_page_is_flagged_not_pretended():
    f = make_fetcher({("example.com", "/"): page("<html><body><div id=app></div><script>render()</script></body></html>")})
    out = run(f.fetch("https://example.com/"))
    assert out["text"] == "" and "JavaScript" in out["note_page"]


def test_scrub_text_removes_invisible_characters_and_collapses_space():
    assert scrub_text("a\u200b\u2060b\n\n\n\nc   d\x07") == "ab\n\nc d"

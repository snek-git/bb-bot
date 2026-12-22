from __future__ import annotations

import json

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from bb import bbtwitter
from bb.links import sites

Answer = tuple[int, str, str, "str | None"]

# FxTwitter's preview page for a real tweet (2026-11), as Discord gets it, trimmed of its ASCII-art banner.
PAGE = (
    '<!DOCTYPE html><html lang="en"><head>'
    '<link rel="canonical" href="https://x.com/linluyun_rin/status/2122140096984215569"/>'
    '<meta property="theme-color" content="#6363ff"/>'
    '<meta property="og:title" content="鹿隱於雲 (@linluyun_rin)"/>'
    '<meta property="og:site_name" content="FxTwitter"/>'
    "<link href='https://assets.fxembed.com/logos/fxtwitter.svg' rel='icon' sizes='svgxsvg' "
    "type='image/svg+xml'>"
    "<link href='https://assets.fxembed.com/logos/fxtwitter64.png' rel='icon' sizes='64x64' type='image/png'>"
    '<link rel="alternate" href="https://fxtwitter.com/owoembed?text=%F0%9F%92%AC%205&status=2122140096984215569'
    '&author=linluyun_rin" type="application/json+oembed" title="鹿隱於雲">'
    "<link href='https://fxtwitter.com/users/linluyun_rin/statuses/6608666766545354' rel='alternate' "
    "type='application/activity+json'></head><body></body></html>"
)
OEMBED = {
    "author_name": "💬 5   🔁 2.4K", "author_url": "https://x.com/linluyun_rin/status/2122140096984215569",
    "provider_name": "FxTwitter", "provider_url": "https://github.com/FxEmbed/FxEmbed", "type": "rich",
}
# FxTwitter's answer when it fails to fetch a post that exists (2026-11), banner trimmed.
UNAVAILABLE = (
    '<!DOCTYPE html><html ><head><meta property="og:title" content="FxTwitter"/>'
    '<meta property="og:description" content="This post is unavailable :("/>'
    '<meta property="theme-color" content="#6363ff"/></head><body></body></html>'
)
STATUS = {"id": "2122140096984215569", "media_attachments": [
    {"type": "image", "url": "https://gif.fxtwitter.com/tweet_video/HXNbE-kaYAEP6_o.webp"}]}


def test_page_gets_bbs_name_icon_and_links():
    page = bbtwitter.rebrand_page(PAGE)
    assert '<meta property="og:site_name" content="BBTwitter"/>' in page
    assert "assets.fxembed.com" not in page and "FxTwitter" not in page
    assert page.count("rel='icon'") == 1 and "https://bbtwitter.snek.page/icon.png" in page
    assert 'href="https://bbtwitter.snek.page/owoembed?text=' in page
    assert "href='https://bbtwitter.snek.page/users/linluyun_rin/statuses/6608666766545354'" in page
    assert '<meta property="og:title" content="鹿隱於雲 (@linluyun_rin)"/>' in page  # the rest is untouched


def test_oembed_names_bb_as_provider():
    data = json.loads(bbtwitter.rebrand_oembed(json.dumps(OEMBED)))
    assert (data["provider_name"], data["provider_url"]) == ("BBTwitter", "https://bbtwitter.snek.page")
    assert data["author_name"] == "💬 5   🔁 2.4K"


def test_status_keeps_fxtwitters_media_links():
    body = json.dumps(STATUS)
    assert bbtwitter.rebrand("/api/v1/statuses/6608", "application/json", body) == body  # gif.fxtwitter stays


def test_bbtwitter_leads_the_tweet_chain_with_fxtwitters_media_links():
    fixer = sites.chain("twitter")[0]
    assert (fixer.id, fixer.domain) == ("bbtwitter", bbtwitter.DOMAIN)
    m = sites.match("https://x.com/a/status/1")
    assert m is not None
    assert sites.fixed_url(m, fixer) == "https://bbtwitter.snek.page/a/status/1"
    assert sites.fixed_url(m, fixer, lang="en") == "https://bbtwitter.snek.page/a/status/1/en"
    second = sites.media_links(m, fixer, ["photo", "video"])[1]
    assert second == ("video", "https://d.fxtwitter.com/a/status/1/video/2")
    fixed = sites.match("https://bbtwitter.snek.page/a/status/1")  # someone posting BB's link themselves
    assert fixed is not None and fixed.canonical_key == "twitter:1"
    assert fixed.parts.get("already_fixed") == "1"


class FakeUpstream:
    """FxTwitter, answering from a table: path -> (status, content type, body, location). A list of answers
    is given out one per request, the last one repeating."""

    def __init__(self) -> None:
        self.asked: list[tuple[str, dict[str, str]]] = []
        self.app = web.Application()
        self.app.router.add_get("/{path:.*}", self.answer)
        self.table: dict[str, Answer | list[Answer]] = {}

    async def answer(self, request: web.Request) -> web.StreamResponse:
        self.asked.append((request.path_qs, dict(request.headers)))
        entry = self.table.get(request.path, (404, "text/plain", "nope", None))
        if isinstance(entry, list):
            entry = entry.pop(0) if len(entry) > 1 else entry[0]
        status, content_type, body, location = entry
        headers = {"Location": location} if location else {}
        return web.Response(status=status, text=body, content_type=content_type, headers=headers)


@pytest.fixture
async def bbx(monkeypatch):
    upstream = FakeUpstream()
    up = TestServer(upstream.app)
    await up.start_server()
    monkeypatch.setattr(bbtwitter, "UPSTREAM", str(up.make_url("")).rstrip("/"))
    monkeypatch.setattr(bbtwitter, "RETRY_DELAY", 0)
    async with TestClient(TestServer(web.Application())) as plain:  # just for its session
        server = bbtwitter.Server(plain.session)
        async with TestClient(TestServer(server.app)) as client:
            client.bb = server
            yield upstream, client
    await up.close()


async def test_relays_the_page_rebranded_and_passes_the_bots_user_agent(bbx):
    upstream, client = bbx
    upstream.table["/linluyun_rin/status/2122140096984215569"] = (200, "text/html", PAGE, None)
    path = "/linluyun_rin/status/2122140096984215569"
    resp = await client.get(path, headers={"User-Agent": "Discordbot/2.0"})
    assert resp.status == 200 and resp.content_type == "text/html"
    assert 'content="BBTwitter"' in await resp.text()
    assert upstream.asked[0][1]["User-Agent"] == "Discordbot/2.0"


async def test_relays_every_link_bb_posts(bbx):
    upstream, client = bbx
    m = sites.match("https://x.com/a/status/1")
    fixer = sites.get_fixer("bbtwitter")
    for media in ((), ("photo", "video"), ("video", "photo")):
        for lang in (None, "en", "zh-cn"):
            path = sites.media_links(m, fixer, media, lang)[0][1].removeprefix(bbtwitter.BASE)
            upstream.table[path] = (200, "text/html", PAGE, None)
            assert (await client.get(path)).status == 200, path


async def test_notes_when_discord_asks_for_a_tweets_page(bbx):
    _, client = bbx
    discord = {"User-Agent": "Mozilla/5.0 (compatible; Discordbot/2.0; +https://discordapp.com)"}
    await client.get("/a/status/1", headers={"User-Agent": "Firefox"})  # a person clicking the link
    await client.get("/api/v1/statuses/2", headers=discord)  # the post data, not the page
    assert client.bb.asked_at("1") is None and client.bb.asked_at("2") is None
    for path in ("/a/status/1", "/i/web/status/3", "/a/status/4/photo/1/en"):
        await client.get(path, headers=discord)
    assert all(client.bb.asked_at(tweet_id) for tweet_id in ("1", "3", "4"))


async def test_browsers_get_fxtwitters_redirect_to_x(bbx):
    upstream, client = bbx
    upstream.table["/a/status/1"] = (302, "text/plain", "", "https://x.com/a/status/1")
    resp = await client.get("/a/status/1", allow_redirects=False)
    assert resp.status == 302 and resp.headers["Location"] == "https://x.com/a/status/1"


async def test_relays_oembed_with_its_query(bbx):
    upstream, client = bbx
    upstream.table["/owoembed"] = (200, "application/json", json.dumps(OEMBED), None)
    resp = await client.get("/owoembed?text=hi&status=1&author=a")
    assert (await resp.json())["provider_name"] == "BBTwitter"
    assert upstream.asked[0][0] == "/owoembed?text=hi&status=1&author=a"


async def test_serves_the_icon_and_refuses_anything_not_tweet_shaped(bbx):
    upstream, client = bbx
    resp = await client.get("/icon.png")
    assert resp.status == 200 and resp.content_type == "image/png"
    for path in ("/", "/robots.txt", "/a/status/1/../../admin", "/http://evil.example/"):
        assert (await client.get(path)).status == 404
    assert upstream.asked == []  # never passed on


async def test_asks_again_when_fxtwitter_calls_a_post_unavailable(bbx):
    upstream, client = bbx
    upstream.table["/a/status/1"] = [(200, "text/html", UNAVAILABLE, None), (200, "text/html", PAGE, None)]
    resp = await client.get("/a/status/1", headers={"User-Agent": "Discordbot/2.0"})
    assert resp.status == 200 and 'content="BBTwitter"' in await resp.text()
    assert len(upstream.asked) == 2


# FxTwitter's API link for a post, plain and asked in English (2026-12): {"i":"2130968629131071762"} and
# {"i":"2130968629131071762","l":"en"}, as snowcodes.
PLAIN_CODE = "66086667665453555261586058546153555352595359585466"
EN_CODE = PLAIN_CODE + "686611666766041366"
JAPANESE = {"id": "2130968629131071762", "language": "ja", "content": "ミュンヘン市<br><br><b>💬 4</b>"}
TRANSLATED = {**JAPANESE, "content": (
    "<b>📑 Translated from Japanese</b><br><br>City of Munich<br><br>"
    "<blockquote><b>Original text</b><br>ミュンヘン市</blockquote><b>💬 4</b>"
)}


def test_reads_the_language_a_link_asks_for():
    assert bbtwitter.asked_language(f"/api/v1/statuses/{EN_CODE}") == "en"
    assert bbtwitter.asked_language(f"/api/v1/statuses/{PLAIN_CODE}") is None
    assert bbtwitter.asked_language("/api/v1/statuses/999") is None  # odd length: not a snowcode
    assert bbtwitter.asked_language("/api/v1/statuses/9999") is None  # past the alphabet


def test_spots_a_missing_translation():
    path = f"/api/v1/statuses/{EN_CODE}"
    assert bbtwitter.untranslated(path, "application/json", json.dumps(JAPANESE))
    assert not bbtwitter.untranslated(path, "application/json", json.dumps(TRANSLATED))
    plain = f"/api/v1/statuses/{PLAIN_CODE}"
    assert not bbtwitter.untranslated(plain, "application/json", json.dumps(JAPANESE))
    english = {**JAPANESE, "language": "en"}
    assert not bbtwitter.untranslated(path, "application/json", json.dumps(english))  # nothing to translate
    no_text = {**JAPANESE, "language": "zxx"}
    assert not bbtwitter.untranslated(path, "application/json", json.dumps(no_text))
    assert not bbtwitter.untranslated(path, "application/json", "not json")


async def test_asks_again_when_fxtwitter_leaves_out_the_translation(bbx):
    upstream, client = bbx
    path = f"/api/v1/statuses/{EN_CODE}"
    upstream.table[path] = [(200, "application/json", json.dumps(JAPANESE), None)] * 2 + [
        (200, "application/json", json.dumps(TRANSLATED), None)
    ]
    resp = await client.get(path, headers={"User-Agent": "Discordbot/2.0"})
    assert resp.status == 200 and (await resp.json())["content"].startswith("<b>📑")
    assert len(upstream.asked) == 3


async def test_passes_the_post_on_untranslated_when_fxtwitter_never_translates_it(bbx):
    upstream, client = bbx
    path = f"/api/v1/statuses/{EN_CODE}"
    upstream.table[path] = (200, "application/json", json.dumps(JAPANESE), None)
    resp = await client.get(path, headers={"User-Agent": "Discordbot/2.0"})
    assert resp.status == 200 and (await resp.json())["content"] == JAPANESE["content"]
    assert len(upstream.asked) == bbtwitter.TRIES


async def test_answers_502_when_fxtwitter_keeps_calling_a_post_unavailable(bbx):
    upstream, client = bbx
    upstream.table["/a/status/1"] = (200, "text/html", UNAVAILABLE, None)
    resp = await client.get("/a/status/1", headers={"User-Agent": "Discordbot/2.0"})
    assert resp.status == 502
    assert len(upstream.asked) == bbtwitter.TRIES

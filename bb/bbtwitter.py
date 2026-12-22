"""BBTwitter: FxTwitter's tweet previews under BB's name and icon.

Discord builds a tweet preview from the page at the link's address: the name and icon at the bottom come from
that page's og:site_name and favicon (and its oEmbed provider_name), and the post itself from a Mastodon-style
API on the same host (/api/v1/statuses/<id>). So BB answers on her own address (bbtwitter.snek.page, through
nginx on mc-server) and passes FxTwitter's answers along with four things changed: the site name, the icon,
the oEmbed provider, and the fxtwitter.com links that send Discord back for the post data, which now point
here. Everything else (video player, GIFs, polls, quotes, translation) is FxTwitter's own output.

Only tweet-shaped paths are passed on, so this is never an open proxy. Browsers get FxTwitter's redirect to
x.com, as they would on fxtwitter.com.

FxTwitter sometimes answers a post that exists with its "This post is unavailable :(" page (seen 2026-11 on
NSFW posts, about one fetch in five). Discord keeps whatever preview it gets first, so that page is asked for
again, and if it sticks BB answers 502: Discord shows no preview and BB moves on to the next fixer.

A translated link's post data comes back untranslated about one time in four (seen 2026-12, each fetch on its
own), and Discord would keep that untranslated preview for good. So that is asked for again too; if it sticks,
the untranslated post is passed on, since some posts have nothing FxTwitter can translate.

BB also notes when Discord asks for a tweet's page. Discord's previews sometimes run late (seen 2026-12, for
minutes at a time), and a page nobody asked for yet says nothing about the fixer: linkfix keeps waiting then.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections import OrderedDict
from pathlib import Path

import aiohttp
from aiohttp import web

from bb.links import sites
from bb.timeutil import now

log = logging.getLogger(__name__)

DOMAIN = "bbtwitter.snek.page"
BASE = f"https://{DOMAIN}"
UPSTREAM = "https://fxtwitter.com"
NAME = "BBTwitter"
PORT = 8091
ICON_PATH = "/icon.png"
ICON_FILE = Path(__file__).parent / "assets" / "bbtwitter.png"
TIMEOUT = aiohttp.ClientTimeout(total=10)
TRIES = 4
RETRY_DELAY = 0.5

# What Discord may ask for: a tweet page (with /photo/N or /video/N, a language, or both after it), the
# oEmbed file, the activity object and the Mastodon API status. Anything else is a 404.
_PASSED = re.compile(
    r"/(?:[A-Za-z0-9_]{1,15}|i(?:/web)?)/status(?:es)?/\d{1,20}(?:/[A-Za-z0-9_-]{1,10}){0,3}"
    r"|/owoembed"
    r"|/users/[A-Za-z0-9_]{1,15}/statuses/\d{1,80}"
    r"|/api/v1/statuses/\d{1,80}"
)
# A tweet's preview page, the first thing Discord asks for.
_PAGE = re.compile(r"/[^/]+(?:/web)?/status(?:es)?/(\d+)(?:/.*)?")
# Request headers worth passing on: FxTwitter answers bots (Discordbot) with the preview page and
# browsers with a redirect to x.com.
_FORWARDED = ("User-Agent", "Accept", "Accept-Language")
_SITE_NAME = re.compile(r'(<meta property="og:site_name" content=")[^"]*(")')
_ICONS = re.compile(r"<link href='[^']*' rel='icon'[^>]*>")
_ICON_LINK = f"<link href='{BASE}{ICON_PATH}' rel='icon' sizes='128x128' type='image/png'>"
_UNAVAILABLE = '<meta property="og:description" content="This post is unavailable :("/>'
# The post id in FxTwitter's API links is a "snowcode": the inside of a small JSON object, each character
# written as its two-digit place in this alphabet. Its "l" is the language a translated link asks for.
_SNOWCODE_CHARS = 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789{}[]":,.-_'
_API_STATUS = re.compile(r"/api/v1/statuses/(\d+)")
# How a translated post's text starts; the words after it are in the target language.
_TRANSLATED = "<b>📑"


def unavailable(content_type: str, body: str) -> bool:
    """Whether FxTwitter answered with its "This post is unavailable" page instead of the post."""
    return content_type.startswith("text/html") and _UNAVAILABLE in body


def asked_language(path: str) -> str | None:
    """The language a translated link's post data was asked in ("en"), or None."""
    found = _API_STATUS.fullmatch(path)
    code = found[1] if found else ""
    if not code or len(code) % 2:
        return None
    try:
        inside = "".join(_SNOWCODE_CHARS[int(code[i : i + 2])] for i in range(0, len(code), 2))
        data = json.loads(f"{{{inside}}}")
    except (IndexError, ValueError):
        return None
    lang = data.get("l") if isinstance(data, dict) else None
    return lang if isinstance(lang, str) else None


def untranslated(path: str, content_type: str, body: str) -> bool:
    """Whether FxTwitter left out the translation a translated link asked for, on a post that has one."""
    lang = asked_language(path)
    if lang is None or "json" not in content_type:
        return False
    try:
        data = json.loads(body)
    except ValueError:
        return False
    if not isinstance(data, dict) or not sites.other_language(data.get("language"), lang):
        return False
    content = data.get("content")
    return isinstance(content, str) and not content.startswith(_TRANSLATED)


def rebrand_page(html: str) -> str:
    """FxTwitter's preview page with BB's name and icon, its links back to fxtwitter.com pointing here."""
    html = _SITE_NAME.sub(rf"\g<1>{NAME}\g<2>", html)
    html, icons = _ICONS.subn("", html)
    if icons:
        html = html.replace("</head>", f"{_ICON_LINK}</head>", 1)
    return html.replace(f"{UPSTREAM}/", f"{BASE}/")


def rebrand_oembed(text: str) -> str:
    """FxTwitter's oEmbed answer with BB as the provider."""
    data = json.loads(text)
    if isinstance(data, dict):
        data["provider_name"] = NAME
        data["provider_url"] = BASE
    return json.dumps(data, ensure_ascii=False)


def rebrand(path: str, content_type: str, body: str) -> str:
    if path == "/owoembed":
        return rebrand_oembed(body)
    if content_type.startswith("text/html"):
        return rebrand_page(body)
    return body.replace(f"{UPSTREAM}/", f"{BASE}/")


class Server:
    """BB's web endpoint. Started by the bot after it connects, stopped when it closes."""

    def __init__(self, session: aiohttp.ClientSession, port: int = PORT) -> None:
        self.session = session
        self.port = port
        self.app = web.Application()
        self.app.router.add_get(ICON_PATH, self.icon)
        self.app.router.add_get("/{path:.*}", self.relay)
        self.runner: web.AppRunner | None = None
        self._asked: OrderedDict[str, float] = OrderedDict()  # tweet id -> when Discord last asked for it

    def asked_at(self, tweet_id: str) -> float | None:
        """When Discord last asked for this tweet's page, or None if it hasn't (lately)."""
        return self._asked.get(tweet_id)

    def _note_asked(self, request: web.Request) -> None:
        page = _PAGE.fullmatch(request.path)
        if page is None or "Discordbot" not in request.headers.get("User-Agent", ""):
            return
        self._asked[page[1]] = now()
        self._asked.move_to_end(page[1])
        while len(self._asked) > 256:
            self._asked.popitem(last=False)

    async def start(self) -> None:
        self.runner = web.AppRunner(self.app, access_log=None)
        await self.runner.setup()
        await web.TCPSite(self.runner, "0.0.0.0", self.port).start()
        log.info("BBTwitter listening on port %d for %s", self.port, BASE)

    async def stop(self) -> None:
        if self.runner is not None:
            await self.runner.cleanup()
            self.runner = None

    async def icon(self, request: web.Request) -> web.StreamResponse:
        return web.FileResponse(ICON_FILE, headers={"Cache-Control": "public, max-age=86400"})

    async def fetch(self, url: str, headers: dict[str, str]) -> tuple[int, str, str | None, str]:
        """FxTwitter's answer: status, content type, redirect target and body."""
        async with self.session.get(url, headers=headers, allow_redirects=False, timeout=TIMEOUT) as resp:
            return resp.status, resp.content_type, resp.headers.get("Location"), await resp.text()

    async def relay(self, request: web.Request) -> web.StreamResponse:
        path = request.path
        if not _PASSED.fullmatch(path):
            raise web.HTTPNotFound()
        self._note_asked(request)
        headers = {name: request.headers[name] for name in _FORWARDED if name in request.headers}
        url = f"{UPSTREAM}{path}" + (f"?{request.query_string}" if request.query_string else "")
        for attempt in range(1, TRIES + 1):
            try:
                status, content_type, location, body = await self.fetch(url, headers)
            except (aiohttp.ClientError, TimeoutError) as exc:
                log.warning("BBTwitter: %s failed upstream: %r", path, exc)
                raise web.HTTPBadGateway() from exc
            if unavailable(content_type, body):
                problem = "called it unavailable"
            elif untranslated(path, content_type, body):
                problem = "left out the translation"
            else:
                break
            log.info("BBTwitter: FxTwitter %s for %s (try %d of %d)", problem, path, attempt, TRIES)
            if attempt < TRIES:
                await asyncio.sleep(RETRY_DELAY)
        else:
            if unavailable(content_type, body):
                log.warning("BBTwitter: FxTwitter kept calling %s unavailable, answering 502", path)
                raise web.HTTPBadGateway()
            log.warning("BBTwitter: FxTwitter kept leaving out the translation for %s, passing it on", path)
        if location and 300 <= status < 400:
            return web.Response(status=status, headers={"Location": location})
        try:
            body = rebrand(path, content_type, body)
        except ValueError:
            log.warning("BBTwitter: %s answered with something that isn't what it should be", path)
        return web.Response(status=status, text=body, content_type=content_type, charset="utf-8")

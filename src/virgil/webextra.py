"""Two small servers alongside the web UI.

- A plain-HTTP server on port 80 that redirects to HTTPS. Typing a Virgil's
  address into a browser works.
- netaudio's web UI on a separate HTTPS port, passed through to netaudio on
  loopback. netaudio treats loopback callers as its owner, with full control
  over the Dante devices. This is behind Virgil's login: the
  session cookie a browser gets from Virgil's page is sent to every port on
  the same host. Since the cookie alone lets a request through, requests that
  another site's page made are refused (see from_elsewhere).
"""

from __future__ import annotations

import html
import logging
from collections.abc import Callable

import aiohttp
from aiohttp import web

from virgil.webauth import COOKIE

log = logging.getLogger("virgild.web")

HTTP_PORT = 80
HTTPS_PORT = 443
NETAUDIO_PROXY_PORT = 8742
NETAUDIO_URL = "http://localhost"
NETAUDIO_SOCKET = "/run/brcook-netaudio/api.sock"

# Headers that belong to one connection, not the request or response itself.
HOP_BY_HOP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailer",
    "transfer-encoding", "upgrade", "host", "content-length",
}


def redirect_app() -> web.Application:
    async def redirect(request: web.Request) -> web.Response:
        host = request.host.rsplit(":", 1)[0] if not request.host.startswith("[") else request.host.split("]")[0] + "]"
        raise web.HTTPMovedPermanently(f"https://{host}{request.path_qs}")

    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", redirect)
    return app


def _login_page(request: web.Request) -> web.Response:
    # The host comes from the request's Host header, so it's escaped before it goes into the page. (A browser
    # won't send a Host that could break out of the link, but nothing here should rely on that.)
    host = html.escape(request.host.rsplit(":", 1)[0], quote=True)
    page = (
        "<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width, initial-scale=1'>"
        "<title>Log in to Virgil</title><body style='font-family:system-ui,sans-serif;max-width:32rem;margin:3rem auto;"
        "padding:0 1rem'><h1>Log in to Virgil first</h1><p>netaudio can change Dante devices' settings. Log in to "
        "Virgil to use it.</p>"
        f"<p><a href='https://{host}/'>Open Virgil and log in</a>, then come back here.</p></body>"
    )
    return web.Response(text=page, content_type="text/html", status=401)


SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def from_elsewhere(request: web.Request) -> bool:
    """Whether another origin's page made this request, using the browser's cookie behind the person's back.

    Virgil's API asks for a header that only Virgil's page can send. netaudio's page can't be asked for
    that, and the session cookie's SameSite setting only keeps out other *sites*: a page on another port of
    this host, or on a neighbouring host name under the same domain, counts as the same site, and its requests
    carry the cookie. So this checks what the browser itself says about where a request came from:

    - Sec-Fetch-Site (every current browser sends it): "same-origin" is netaudio's page, and "none" is the
      person's doing (typing the address, a bookmark). Anything else is another origin's page, which may
      only open netaudio's page, as the link on Virgil's page does (a GET that navigates), and nothing more.
    - Origin, for browsers without Sec-Fetch-Site: on anything that could change something, it must be this
      very host and port.

    Requests from tools that aren't browsers (curl, scripts) carry neither header, and aren't affected: they
    hold the cookie because someone gave it to them.
    """
    site = request.headers.get("Sec-Fetch-Site")
    if site is not None and site not in ("same-origin", "none"):
        if not (request.method == "GET" and request.headers.get("Sec-Fetch-Mode") == "navigate"):
            return True
    origin = request.headers.get("Origin")
    return request.method not in SAFE_METHODS and origin is not None and origin != f"https://{request.host}"


def netaudio_app(logged_in: Callable[[str | None], bool], upstream: str = NETAUDIO_URL,
                 socket: str | None = NETAUDIO_SOCKET) -> web.Application:
    """netaudio's web UI and API, for logged-in Virgil users only, from netaudio's socket (or a URL, with socket
    None)."""
    session: aiohttp.ClientSession | None = None

    async def start(app: web.Application) -> None:
        nonlocal session
        # Pass responses through untouched, gzip and all, and never time out a live event stream.
        session = aiohttp.ClientSession(auto_decompress=False,
                                        connector=aiohttp.UnixConnector(path=socket) if socket else None,
                                        timeout=aiohttp.ClientTimeout(total=None, connect=5, sock_read=None))

    async def stop(app: web.Application) -> None:
        if session is not None:
            await session.close()

    async def proxy(request: web.Request) -> web.StreamResponse:
        if not logged_in(request.cookies.get(COOKIE)):
            return _login_page(request)
        if from_elsewhere(request):
            log.warning("Refused a request for netaudio's %s that another page made (%s)", request.path,
                        request.headers.get("Origin") or request.headers.get("Sec-Fetch-Site"))
            return web.Response(text="Refused: this request didn't come from netaudio's page.", status=403)
        headers = {k: v for k, v in request.headers.items() if k.lower() not in HOP_BY_HOP and k.lower() != "cookie"}
        headers["X-Forwarded-Proto"] = "https"
        body = await request.read() if request.can_read_body else None
        try:
            reply_context = session.request(request.method, upstream + request.path_qs, headers=headers, data=body,
                                            allow_redirects=False)
            reply = await reply_context.__aenter__()
        except (aiohttp.ClientConnectionError, TimeoutError) as error:
            log.warning("Couldn't reach netaudio for %s: %s", request.path, error)
            return web.Response(text="netaudio isn't running on this Virgil.", status=502)
        try:
            response = web.StreamResponse(status=reply.status, reason=reply.reason)
            for key, value in reply.headers.items():
                if key.lower() not in HOP_BY_HOP:
                    response.headers.add(key, value)
            await response.prepare(request)
            try:
                async for chunk in reply.content.iter_any():
                    await response.write(chunk)
                await response.write_eof()
            except (ConnectionResetError, aiohttp.ClientConnectionResetError):
                pass  # The browser went away, such as by closing a live event stream. Nothing to report.
            except (aiohttp.ClientPayloadError, aiohttp.ClientConnectionError) as error:
                log.info("netaudio stopped mid-reply for %s: %s", request.path, error)
            return response
        finally:
            await reply_context.__aexit__(None, None, None)

    async def protect(request: web.Request, response: web.StreamResponse) -> None:
        """Every reply, netaudio's or this proxy's: no page elsewhere may frame netaudio's UI (with Virgil's session
        cookie attached), and nothing is sniffed as another type. A second Content-Security-Policy is added rather
        than netaudio's replaced: browsers enforce both, and this one only forbids framing."""
        response.headers.add("Content-Security-Policy", "frame-ancestors 'none'")
        response.headers["X-Content-Type-Options"] = "nosniff"

    app = web.Application(client_max_size=4 * 1024 * 1024)
    app.on_startup.append(start)
    app.on_cleanup.append(stop)
    app.on_response_prepare.append(protect)
    app.router.add_route("*", "/{tail:.*}", proxy)
    return app

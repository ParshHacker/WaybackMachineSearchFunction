"""The companion page: three static files served at ``/``, ``/app.js`` and ``/style.css``.

The page itself lives in ``pastsearch/web/`` (``index.html``, ``app.js``, ``style.css``): plain
files with no build step, no framework and no request to any other site. This module reads them
from the installed package and serves them with a strict Content-Security-Policy. It serves no
other path (no directory listing, no ``StaticFiles``), and its routes are neither gated nor
metered: they hold no data. The page's own calls to ``/v1/...`` are gated like any other caller's.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from importlib import resources
from types import MappingProxyType

from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

__all__ = ["PAGE_CSP", "WEB_FILES", "read_web_file", "routes"]

# Path served -> (file name under pastsearch/web/, content type).
WEB_FILES: Mapping[str, tuple[str, str]] = MappingProxyType(
    {
        "/": ("index.html", "text/html; charset=utf-8"),
        "/app.js": ("app.js", "text/javascript; charset=utf-8"),
        "/style.css": ("style.css", "text/css; charset=utf-8"),
    }
)

# frame-src stays 'none' until click-to-load video players are built. That change adds the player
# origins (the official embedded players, loaded only when the person clicks) to frame-src here, in
# PAGE_CSP and in the meta tag of index.html, and nowhere else.
PAGE_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "font-src 'self'; connect-src 'self'; frame-src 'none'; object-src 'none'; "
    "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
)

_FILE_NAMES: frozenset[str] = frozenset(name for name, _ in WEB_FILES.values())


def read_web_file(name: str) -> bytes:
    """The bytes of one page file, read from the installed package.

    ``name`` must be one of the file names of ``WEB_FILES`` (``index.html``, ``app.js``,
    ``style.css``); anything else, a path included, raises ``ValueError``, so this function can
    never be made to read another file. Raises ``FileNotFoundError`` when the package was
    installed without its web files (the package-data entry is missing).
    """
    if not isinstance(name, str) or name not in _FILE_NAMES:
        raise ValueError(f"not a companion file: {name!r}")
    return resources.files("pastsearch").joinpath("web", name).read_bytes()


def _endpoint(body: bytes, content_type: str) -> Callable[[Request], Awaitable[Response]]:
    """A request handler that always answers ``body`` with the page's headers."""
    headers = {
        "content-security-policy": PAGE_CSP,
        "cache-control": "no-cache",
    }

    async def serve_file(request: Request) -> Response:
        return Response(body, media_type=content_type, headers=headers)

    return serve_file


def routes() -> list[Route]:
    """One GET route per ``WEB_FILES`` path, for the assembled app.

    The three files are read once, when this function is called, so a missing file fails at
    start rather than on a visitor's request. Each response carries the file's bytes, its content
    type, ``content-security-policy: PAGE_CSP`` and ``cache-control: no-cache``. HEAD is answered
    as Starlette answers it for GET routes. The routes never read the request, never call the
    API and never log anything.
    """
    made: list[Route] = []
    for path, (name, content_type) in WEB_FILES.items():
        made.append(
            Route(
                path,
                _endpoint(read_web_file(name), content_type),
                methods=["GET"],
                name=f"companion:{name}",
                include_in_schema=False,
            )
        )
    return made

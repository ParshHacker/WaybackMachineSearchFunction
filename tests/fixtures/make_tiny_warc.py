"""Write tests/fixtures/tiny.warc.gz: a tiny, real, gzipped WARC for the offline tests.

Run it from the repository root to regenerate the fixture:

    python tests/fixtures/make_tiny_warc.py

The output is deterministic apart from the gzip header's OS byte (record IDs
and dates are fixed), and the test suite checks that the committed file has the
same decompressed bytes as a fresh run. The pages use reserved example names.

Records, in order: one ``warcinfo``, then two ``response`` records:
a 2009 blog post with a dateline and a blogroll, and a 2010 home page. Like
every record pastsearch writes since schema 3, neither carries the question
that caused the fetch (no ``X-Pastsearch-Question`` header): questions live in
the store's ``asks`` table only.
"""

from __future__ import annotations

import sys
from io import BytesIO
from pathlib import Path

from warcio.statusandheaders import StatusAndHeaders
from warcio.warcwriter import WARCWriter

FIXTURE = Path(__file__).with_name("tiny.warc.gz")

BLOG_URL = "http://blog.example.com/2009/05/remembering-netscape.html"
BLOG_DATE = "2009-05-03T10:20:30Z"
BLOG_HTML = b"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Remembering Netscape Navigator</title>
<meta name="date" content="2009-05-01">
</head>
<body>
<div id="main">
<h1>Remembering Netscape Navigator</h1>
<p class="dateline">Posted on May 1, 2009</p>
<p>Fifteen years ago I installed Netscape Navigator from a floppy disk, and the web
became something I could browse instead of something I read about in magazines.
The throbber, the status bar, the slow progressive JPEGs: it all felt like the future.</p>
<p>Today most of my friends use Firefox, which grew out of the Mozilla code that
Netscape released in 1998. See <a href="http://www.example.org/mozilla-history">a short history</a>.</p>
</div>
<div class="sidebar blogroll">
<h2>Blogroll</h2>
<ul>
<li><a href="http://friend-one.example.net/">Friend one</a></li>
<li><a href="http://friend-two.example.net/blog/">Friend two</a></li>
</ul>
</div>
</body>
</html>
"""

HOME_URL = "http://www.example.org/"
HOME_DATE = "2010-02-01T00:00:00Z"
HOME_HTML = b"""<!DOCTYPE html>
<html><head><title>Example home page</title></head>
<body><h1>Welcome</h1><p>This is the home page of an example site, captured in 2010.</p>
<p><a href="/mozilla-history">Mozilla history</a></p></body></html>
"""

_INFO_ID = "<urn:uuid:00000000-0000-4000-8000-000000000001>"
_BLOG_ID = "<urn:uuid:00000000-0000-4000-8000-000000000002>"
_HOME_ID = "<urn:uuid:00000000-0000-4000-8000-000000000003>"


def _response(
    writer: WARCWriter, url: str, when: str, record_id: str, body: bytes, extra: dict[str, str]
) -> object:
    http_headers = StatusAndHeaders(
        "200 OK", [("Content-Type", "text/html; charset=utf-8")], protocol="HTTP/1.1"
    )
    warc_headers = {"WARC-Record-ID": record_id, "WARC-Date": when, **extra}
    return writer.create_warc_record(
        url,
        "response",
        payload=BytesIO(body),
        length=len(body),
        http_headers=http_headers,
        warc_headers_dict=warc_headers,
    )


def build(path: Path) -> list[int]:
    """Write the fixture to ``path``; returns the byte offset of every record."""
    buffer = BytesIO()
    writer = WARCWriter(buffer, gzip=True)
    offsets: list[int] = []

    info = writer.create_warcinfo_record(
        "tiny.warc.gz",
        {"software": "pastsearch test fixture", "format": "WARC File Format 1.0"},
    )
    info.rec_headers.replace_header("WARC-Record-ID", _INFO_ID)
    info.rec_headers.replace_header("WARC-Date", "2026-01-01T00:00:00Z")
    offsets.append(buffer.tell())
    writer.write_record(info)

    offsets.append(buffer.tell())
    writer.write_record(
        _response(
            writer,
            BLOG_URL,
            BLOG_DATE,
            _BLOG_ID,
            BLOG_HTML,
            {"X-Pastsearch-Source": "wayback"},
        )
    )

    offsets.append(buffer.tell())
    writer.write_record(
        _response(
            writer, HOME_URL, HOME_DATE, _HOME_ID, HOME_HTML, {"X-Pastsearch-Source": "wayback"}
        )
    )

    path.write_bytes(buffer.getvalue())
    return offsets


def main() -> int:
    offsets = build(FIXTURE)
    print(f"wrote {FIXTURE} ({FIXTURE.stat().st_size} bytes), record offsets {offsets}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""VEO is read and downloaded with plain `requests` (extractors/veo.py): no yt-dlp, no subprocess, no account sent
to VEO. The other platforms' paths stay as they were.

Offline: the network is faked at requests.adapters.HTTPAdapter.send (the layer under requests' own session code, so the
real session, headers and redirect handling run), and any socket use fails the test, so nothing here touches VEO or any
other host. yt-dlp is used only as the oracle for which file the old selector picked.
Run: python -m pytest tests -q
"""
import copy
import io
import json
import os
import random
import re
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

import pytest
import requests
import urllib3

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import multi_dl  # noqa: E402
from downloader import DownloadProgress  # noqa: E402
from extractors import extract, veo  # noqa: E402
from extractors.base import AuthRequiredError, ExtractionError, ExtractResult  # noqa: E402

SLUG = "20261024-match-lpfc-n1-g200809-u19-vb741915"
MATCH = f"https://app.veo.co/matches/{SLUG}/"
API_MATCH = f"https://app.veo.co/api/app/matches/{SLUG}"
API_VIDEOS = API_MATCH + "/videos"
CDN_480 = "https://c.veocdn.com/m1/standard/machine/aa11/video-480.mp4"
CDN_1080 = "https://c.veocdn.com/m1/standard/machine/bb22/video-1080.mp4"
CDN_PANO = "https://c.veocdn.com/m1/panorama/machine/cc33/video-2048.mp4"
SIGNED_1080 = CDN_1080 + "?Policy=PLANTPOLICYaaaa&Signature=PLANTSIGbbbb&Key-Pair-Id=PLANTKPcccc"
YT = "https://www.youtube.com/watch?v=abcdefghijk"
PY_YTDLP = [sys.executable, "-m", "yt_dlp"]
PROBE3_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
             "Chrome/157.0.0.0 Safari/537.36")
SIZE = 60000
DATA = bytes(range(256)) * (SIZE // 256 + 1)
DATA = DATA[:SIZE]


# ── the fake network ────────────────────────────────────────────────────────

class _Raw:
    """What requests keeps in Response.raw: bytes arrive in pieces; a fault raises once the pieces before it were delivered."""

    def __init__(self, body, fault_after=None):
        self.body, self.fault_after, self.pos, self.closed = body, fault_after, 0, False

    def read1(self, amt=None, decode_content=None):
        limit = len(self.body) if self.fault_after is None else min(self.fault_after, len(self.body))
        if self.pos >= limit:
            if self.fault_after is not None and self.fault_after < len(self.body):
                raise urllib3.exceptions.IncompleteRead(self.pos, len(self.body) - self.pos)
            return b""
        end = min(self.pos + (amt or 8192), limit, self.pos + 7000)    # small pieces, as a socket delivers them
        piece = self.body[self.pos:end]
        self.pos = end
        return piece

    def stream(self, amt=None, decode_content=None):
        while True:
            piece = self.read1(amt, decode_content)
            if not piece:
                return
            yield piece

    def read(self, amt=None, decode_content=None):
        return self.read1(amt, decode_content)

    def close(self):
        self.closed = True

    def release_conn(self):
        pass


def resp(status=200, body=b"", headers=None, fault_after=None, length=True):
    r = requests.Response()
    r.status_code = status
    r.headers = requests.structures.CaseInsensitiveDict(headers or {})
    if length and "Content-Length" not in r.headers:
        r.headers["Content-Length"] = str(len(body))
    r._content = False
    r.raw = _Raw(body, fault_after)
    return r


def js(obj, status=200, **headers):
    return resp(status, json.dumps(obj).encode(), {"Content-Type": "application/json", **headers})


def cloudfront_403():
    return resp(403, b'<!DOCTYPE HTML PUBLIC "-//W3C//DTD HTML 4.01 Transitional//EN"><HTML>Request blocked</HTML>',
                {"Server": "CloudFront", "X-Cache": "Error from cloudfront", "Content-Type": "text/html"})


class Net:
    """Replaces HTTPAdapter.send. `routes` maps a URL (query cut) to a response, a list of responses (one per call) or a function."""

    def __init__(self):
        self.routes = {}
        self.calls = []        # (url, headers, adapter class, kwargs)

    def send(self, adapter, request, **kw):
        url = request.url
        self.calls.append({"url": url, "headers": dict(request.headers), "adapter": type(adapter), "kw": kw,
                           "method": request.method})
        key = url.split("?")[0]
        route = self.routes.get(key, self.routes.get(url))
        if route is None:
            raise AssertionError(f"unexpected request to {key}")
        if callable(route):
            route = route(request, len([c for c in self.calls if c["url"].split("?")[0] == key]))
        elif isinstance(route, list):
            n = len([c for c in self.calls if c["url"].split("?")[0] == key])
            route = route[min(n, len(route)) - 1]
        if isinstance(route, Exception):
            raise route
        route.url = url
        route.request = request
        return route

    def to(self, host_part):
        return [c for c in self.calls if host_part in c["url"]]


PROXY_ENV = ("VEO_PROXY", "VEO_PROXY_FILES", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
             "http_proxy", "https_proxy", "all_proxy", "no_proxy")


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("network use in an offline test")
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(time, "sleep", lambda s: None)
    for var in ("YT_DLP_COOKIES_FILE", "YOUTUBE_COOKIES_FILE", "YT_DLP_COOKIES_FROM_BROWSER",
                "BGUTIL_BASE_URL", "YT_DLP_PLAYER_CLIENT", "YT_DLP_YOUTUBE_FORMATS"):
        monkeypatch.delenv(var, raising=False)
    for var in PROXY_ENV:
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def net(monkeypatch):
    n = Net()
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", lambda self, request, **kw: n.send(self, request, **kw))
    return n


def api_row(rt, height, mime="video/mp4", n=None):
    """One entry of VEO's /videos answer."""
    ext = mime.split("/")[1]
    return {"mime_type": mime, "url": f"https://c.veocdn.com/m1/{rt}/video-{height}{'-' + str(n) if n is not None else ''}.{ext}",
            "height": height, "width": int(height * 16 / 9), "render_type": rt, "bit_rate": 5000}


def match_json(**kw):
    return {"title": "Match - LPFC N1 G2008/09 U19", "thumbnail": "https://c.veocdn.com/m1/thumbnail.jpg",
            "duration": 5400, "is_accessible": True, "privacy": "public", "processing_status": "done",
            "expiration_status": "ok", **kw}


def serve(net, rows=None, meta=None, file_route=None):
    rows = [api_row("standard", 1080)] if rows is None else rows
    net.routes[API_MATCH] = js(meta if meta is not None else match_json())
    net.routes[API_VIDEOS] = js(rows)
    for r in rows:
        if file_route is not None:
            net.routes[r["url"]] = file_route
    return rows


def file_server(headers=None, drop_first_at=None, ignore_range=False, short_to=None, no_length=False):
    """A c.veocdn.com stand-in for one file of SIZE bytes."""
    def route(request, n):
        rng = request.headers.get("Range")
        h = {"Server": "AmazonS3", "Content-Type": "video/mp4", "Accept-Ranges": "bytes", **(headers or {})}
        if rng and not ignore_range:
            a = int(rng[6:].split("-")[0])
            body = DATA[a:]
            h["Content-Range"] = f"bytes {a}-{SIZE - 1}/{SIZE}"
            if short_to is not None:
                body = DATA[a:short_to] if a < short_to else b""
                return resp(206, body, {**h, "Content-Length": str(SIZE - a)})
            return resp(206, body, h)
        if short_to is not None:
            return resp(200, DATA[:short_to], {**h, "Content-Length": str(SIZE)})
        if drop_first_at is not None and n == 1:
            return resp(200, DATA, h, fault_after=drop_first_at)
        if no_length:
            return resp(200, DATA, h, length=False)
        return resp(200, DATA, h)
    return route


# ── STEP 2: the module and the two JSON calls ───────────────────────────────

def test_veo_module_has_no_ytdlp_and_no_subprocess():
    text = (ROOT / "extractors" / "veo.py").read_text(encoding="utf-8")
    assert re.findall(r"yt_dlp|yt-dlp|subprocess", text) == []
    assert "ssl_context" not in text and ".mount(" not in text and "Authorization" not in text


def test_api_requests_use_default_requests_tls_and_the_measured_headers(net):
    serve(net)
    r = extract(MATCH)
    assert [c["url"] for c in net.calls] == [API_MATCH, API_VIDEOS]
    for c in net.calls:
        assert c["adapter"] is requests.adapters.HTTPAdapter     # the default adapter, no custom TLS context
        assert "ssl_context" not in c["kw"] and c["method"] == "GET"
        h = {k.lower(): v for k, v in c["headers"].items()}
        assert h["user-agent"] == PROBE3_UA and h["accept"] == "application/json"
        assert not {"authorization", "referer", "cookie"} & set(h)
    assert r.platform == "veo" and r.title == "Match - LPFC N1 G2008_09 U19" and r.duration == 5400
    assert [f["url"] for f in r.video_files] == ["https://c.veocdn.com/m1/standard/video-1080.mp4"]


def test_the_cdn_request_uses_the_measured_headers_only(net, tmp_path):
    rows = serve(net, file_route=file_server())
    p = veo.download_file(extract(MATCH), str(tmp_path / "o.mp4"), "1080p")
    assert p.status == "done"
    (c,) = net.to("c.veocdn.com")
    h = {k.lower(): v for k, v in c["headers"].items()}
    assert h["user-agent"] == PROBE3_UA
    assert not {"authorization", "referer", "cookie", "range"} & set(h)


def test_cloudfront_403_reports_the_status_and_never_says_private(net):
    net.routes[API_MATCH] = cloudfront_403()
    with pytest.raises(ExtractionError) as e:
        extract(MATCH)
    assert not isinstance(e.value, AuthRequiredError)
    msg = str(e.value)
    assert msg.startswith("VEO match API answered HTTP 403 (CloudFront, Error from cloudfront)")
    assert "private" not in msg.lower() and "authentication" not in msg.lower()
    assert len(net.calls) == 1


def test_cloudfront_403_on_the_video_list_reports_the_status(net):
    net.routes[API_MATCH] = js(match_json())
    net.routes[API_VIDEOS] = cloudfront_403()
    with pytest.raises(ExtractionError) as e:
        extract(MATCH)
    assert str(e.value).startswith("VEO video list answered HTTP 403 (CloudFront")
    assert "private" not in str(e.value).lower()


@pytest.mark.parametrize("meta,videos_status,expect", [
    ({"is_accessible": False, "privacy": "private"}, 200, "auth"),
    ({"is_accessible": True, "privacy": "private"}, 403, "auth"),
    ({"is_accessible": False, "privacy": "public"}, 200, "not-accessible"),
    ({"is_accessible": False, "privacy": None}, 200, "not-accessible"),
    ({"is_accessible": True, "privacy": "public"}, 403, "http403"),
    ({"is_accessible": True}, 403, "http403"),
])
def test_private_only_when_the_match_json_says_so(net, meta, videos_status, expect):
    net.routes[API_MATCH] = js(match_json(**meta))
    net.routes[API_VIDEOS] = (js([api_row("standard", 1080)]) if videos_status == 200 else cloudfront_403())
    with pytest.raises(ExtractionError) as e:
        extract(MATCH)
    shown = f"(privacy={meta.get('privacy')}, is_accessible={meta.get('is_accessible')})"
    if expect == "auth":
        assert isinstance(e.value, AuthRequiredError) and e.value.platform == "VEO"
        assert str(e.value).startswith("VEO requires authentication.")
        assert f"VEO says this match is not public {shown}." in str(e.value)
        assert "VEO login, which this importer does not do." in str(e.value)
    elif expect == "not-accessible":
        assert not isinstance(e.value, AuthRequiredError)
        assert str(e.value).startswith(f"VEO marks this match as not accessible {shown}.")
        assert "not public" not in str(e.value) and "login" not in str(e.value)
        assert e.value.status == "not-accessible"
    else:
        assert not isinstance(e.value, AuthRequiredError)
        assert str(e.value).startswith("VEO video list answered HTTP 403")


def test_a_match_answer_that_is_not_json_fails_closed(net):
    net.routes[API_MATCH] = resp(200, b"<html>hello</html>", {"Content-Type": "text/html"})
    with pytest.raises(ExtractionError) as e:
        extract(MATCH)
    assert str(e.value) == "VEO match API answered 200 but not JSON"
    net.routes[API_MATCH] = js(["a", "list"])
    with pytest.raises(ExtractionError) as e:
        extract(MATCH)
    assert str(e.value) == "VEO match API answered 200 but not JSON"


NONE_OF_THEM = "file(s) for this match, none of them one this importer downloads (an https mp4 or webm file on veocdn.com): "


@pytest.mark.parametrize("rows,said", [
    ([], "VEO lists no video file for this match"),
    ([api_row("standard", 480, "image/jpeg"), api_row("panorama", 2048, "video/mp2t")],
     "VEO lists 2 " + NONE_OF_THEM + "2 of type image/jpeg, video/mp2t"),
    ([{"mime_type": "video/mp4", "url": "https://cdn.example.test/v.mp4", "height": 1080, "render_type": "standard"}],
     "VEO lists 1 " + NONE_OF_THEM + "1 not on an https veocdn.com link: cdn.example.test"),
    ([{"mime_type": "video/mp4", "url": "http://c.veocdn.com/v.mp4", "height": 1080, "render_type": "standard"}],
     "VEO lists 1 " + NONE_OF_THEM + "1 not on an https veocdn.com link: c.veocdn.com (http)"),
    ([{"mime_type": "video/mp4", "height": 1080, "render_type": "standard"}],
     "VEO lists 1 " + NONE_OF_THEM + "1 without a link"),
    ([{"mime_type": "video/mp4", "url": "https://c.veocdn.com.evil.test/v.mp4", "height": 1080}],
     "VEO lists 1 " + NONE_OF_THEM + "1 not on an https veocdn.com link: c.veocdn.com.evil.test"),
    ([{"mime_type": "video/x-mp4-fragmented", "url": "https://c.veocdn.com/m1/v.mp4", "height": 1080},
      {"mime_type": "video/mp4", "url": "https://cdn.example.test/a.mp4?sig=SECRET", "height": 720}, "junk"],
     "VEO lists 3 " + NONE_OF_THEM + "1 of type video/x-mp4-fragmented; 1 not on an https veocdn.com link: "
     "cdn.example.test; 1 without a link"),
    ([{"mime_type": "https://c.veocdn.com/m1/standard/video-1080.mp4?Signature=SECRET", "url": "https://c.veocdn.com/m1/v.mp4"}],
     "VEO lists 1 " + NONE_OF_THEM + "1 of type unrecognised"),
    ([{"mime_type": "video/mp4", "url": f"https://h{i}.example.test/a.mp4?sig=SECRET", "height": 720} for i in range(5)],
     "VEO lists 5 " + NONE_OF_THEM + "5 not on an https veocdn.com link: h0.example.test, h1.example.test, "
     "h2.example.test and 2 more"),
])
def test_no_downloadable_file_fails_closed_and_says_what_was_left_out(net, rows, said):
    serve(net, rows=rows, meta=match_json(processing_status="processing", expiration_status="expired"))
    with pytest.raises(ExtractionError) as e:
        extract(MATCH)
    assert str(e.value) == said + " (processing_status=processing, expiration_status=expired)"
    assert "SECRET" not in str(e.value) and "/a.mp4" not in str(e.value)
    assert not net.to("veocdn.com") and not net.to("example.test")


@pytest.mark.parametrize("mime", ["video/mp4; codecs=avc1", "VIDEO/MP4", " video/mp4 ", "video/webm;codecs=vp9"])
def test_media_type_parameters_and_case_are_read_like_the_old_tool(monkeypatch, mime):
    row = {"mime_type": mime, "url": "https://c.veocdn.com/m1/standard/video-1080.mp4", "height": 1080,
           "width": 1920, "render_type": "standard", "bit_rate": 5000}
    assert veo.eligible_rows([row]) == [row]
    assert veo.pick_file([row], "1080p", True) is row
    plain = dict(row, mime_type=mime.partition(";")[0].strip().lower(), url=row["url"] + "?plain")
    assert veo.pick_file([plain, row], "best", True) is row        # same ext as the plain row: list order decides, as before
    formats = ytdlp_veo_formats(monkeypatch, [row], lambda url: True)
    assert [f["ext"] for f in formats] == [veo._MIME_EXT[veo._mime(row)]]


@pytest.mark.parametrize("webm", ["Video/WebM; codecs=vp9", "VIDEO/WEBM", "video/webm;codecs=vp8"])
@pytest.mark.parametrize("ffmpeg", [True, False])
def test_a_decorated_webm_type_still_counts_as_webm_in_the_pick(monkeypatch, webm, ffmpeg):
    mp4 = api_row("standard", 1080)
    other = dict(api_row("standard", 1080, "video/webm"), mime_type=webm)
    formats = ytdlp_veo_formats(monkeypatch, [mp4, other], lambda url: True)
    for quality in QUALITIES:
        want = ytdlp_pick_url(formats, fmt_for(quality, ffmpeg))
        assert want == mp4["url"]                      # yt-dlp prefers mp4 over webm at the same size
        assert veo.pick_file([mp4, other], quality, ffmpeg)["url"] == want


def decorate(rows, rng):
    """The same rows with media types written the ways VEO might: case, spaces, parameters."""
    forms = [lambda m: m, str.upper, str.title, lambda m: f" {m} ", lambda m: m + "; codecs=avc1",
             lambda m: m.upper() + ";"]
    return [dict(r, mime_type=rng.choice(forms)(r["mime_type"])) for r in rows]


def test_pick_equals_ytdlp_selector_with_decorated_media_types():
    yt_dlp = pytest.importorskip("yt_dlp")
    from yt_dlp.utils import mimetype2ext
    rng = random.Random(20261120)
    compared, bad = 0, []
    for rows in [decorate(r, rng) for r in list(SHAPES.values()) + random_sets()]:
        eligible = veo.eligible_rows(rows)
        formats = [dict(f, ext=mimetype2ext(r["mime_type"])) for f, r in zip(veo_formats(
            [dict(r, mime_type=veo._mime(r)) for r in eligible]), eligible)]
        for quality in QUALITIES:
            for ffmpeg in (True, False):
                want = ytdlp_pick_url(formats, fmt_for(quality, ffmpeg))
                got = veo.pick_file(rows, quality, ffmpeg)["url"]
                compared += 1
                if got != want:
                    bad.append((quality, ffmpeg, [r["mime_type"] for r in eligible], got, want))
    print(f"oracle yt-dlp {yt_dlp.version.__version__}, decorated types: compared {compared}, differing {len(bad)}")
    assert compared == 3696
    assert bad == []


def test_unreachable_api_is_an_extraction_error_without_the_url(net):
    net.routes[API_MATCH] = requests.exceptions.ConnectionError(f"HTTPSConnectionPool(host='app.veo.co'): {API_MATCH}")
    with pytest.raises(ExtractionError) as e:
        extract(MATCH)
    assert str(e.value) == "Could not reach VEO's match API: ConnectionError"
    assert len(net.calls) == 2    # one retry, on a connection error


def test_a_timeout_is_one_retry_then_an_extraction_error(net):
    net.routes[API_MATCH] = requests.exceptions.ReadTimeout("read timed out")
    with pytest.raises(ExtractionError) as e:
        extract(MATCH)
    assert str(e.value) == "Could not reach VEO's match API: ReadTimeout"
    assert len(net.calls) == 2
    assert all(c["kw"]["timeout"] == (15, 30) for c in net.calls)


def test_a_4xx_is_never_retried_and_a_5xx_once(net):
    net.routes[API_MATCH] = cloudfront_403()
    with pytest.raises(ExtractionError):
        extract(MATCH)
    assert len(net.calls) == 1
    net.calls.clear()
    net.routes[API_MATCH] = resp(500, b"oops", {"Server": "nginx"})
    with pytest.raises(ExtractionError) as e:
        extract(MATCH)
    assert str(e.value).startswith("VEO match API answered HTTP 500")
    assert len(net.calls) == 2
    net.calls.clear()
    net.routes[API_MATCH] = [resp(502, b"bad"), js(match_json())]
    net.routes[API_VIDEOS] = js([api_row("standard", 1080)])
    assert extract(MATCH).video_files
    assert len(net.to("/api/app/matches/%s" % SLUG)) == 3


@pytest.mark.parametrize("url", [
    "https://app.veo.co/clubs/abc/", "https://app.veo.co/", "https://veo.co/matches/abc",
    "https://app.veo.co.evil.test/matches/abc", "https://live.veo.co/watch/1"])
def test_other_veo_links_are_not_match_links(net, url):
    with pytest.raises(ExtractionError) as e:
        extract(url)
    assert "not a VEO match link" in str(e.value)
    assert net.calls == []


def test_a_cdn_link_is_one_file_downloaded_as_is(net, tmp_path):
    url = "https://c.veocdn.com/m1/standard/video.mp4"
    net.routes[url] = file_server()
    r = extract(url)
    assert [f["url"] for f in r.video_files] == [url]
    p = veo.download_file(r, str(tmp_path / "o.mp4"), "1080p")
    assert p.status == "done" and (tmp_path / "o.mp4").read_bytes() == DATA


def test_veo_ignores_session_token_and_cookies(net):
    serve(net)
    extract(MATCH, cookies={"a": "b"}, session_token="PLANTPW_9f3a")
    for c in net.calls:
        assert "PLANTPW_9f3a" not in json.dumps(c["headers"]) and "Cookie" not in c["headers"]


# ── STEP 3: which file ──────────────────────────────────────────────────────

FFMPEG_FMT = {
    "720p": "bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<=720]+bestaudio/best[height<=720]/best/b",
    "480p": "bestvideo[height<=480][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<=480]+bestaudio/best[height<=480]/best/b",
    "1080p": "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<=1080]+bestaudio/best[height<=1080]/best/b",
    "best": "bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo+bestaudio/best/b",
}
NO_FFMPEG_FMT = {
    "720p": "best[height<=720][ext=mp4]/best[height<=720]/best",
    "480p": "best[height<=480][ext=mp4]/best[height<=480]/best",
    "1080p": "best[height<=720][ext=mp4]/best[height<=720]/best",
    "best": "best[ext=mp4]/best",
}
QUALITIES = ["1080p", "720p", "480p", "best", "worst", "4k"]


def fmt_for(quality, ffmpeg):
    return (FFMPEG_FMT if ffmpeg else NO_FFMPEG_FMT)[quality if quality in ("1080p", "720p", "480p") else "best"]


def with_ffmpeg(monkeypatch, present):
    monkeypatch.setattr(shutil, "which", lambda name, *a, **k: "ffmpeg" if present else None)


def veo_formats(rows):
    """The format list yt-dlp's Veo extractor builds from the rows it keeps (same fields, same order)."""
    ext = {"video/mp4": "mp4", "video/webm": "webm", "image/jpeg": "jpg"}
    out = []
    for r in rows:
        if r["mime_type"] == "video/mp2t":
            continue
        h = r.get("height")
        out.append({"url": r["url"], "format_id": f"{r['render_type']}-{h}p" if r.get("render_type") and h else None,
                    "ext": ext[r["mime_type"]], "width": r.get("width"), "height": h,
                    "vbr": (r["bit_rate"] // 1000) if r.get("bit_rate") is not None else None})
    return out


SHAPES = {
    "standard-first": [api_row("standard", 1080), api_row("standard", 480), api_row("panorama", 2048)],
    "panorama-first": [api_row("panorama", 2048), api_row("standard", 1080), api_row("standard", 480)],
    "standard-only": [api_row("standard", 1080), api_row("standard", 480)],
    "panorama-only": [api_row("panorama", 2048)],
    "mixed-heights": [api_row("standard", 720), api_row("panorama", 1440), api_row("standard", 1080),
                      api_row("standard", 360), api_row("panorama", 2048), api_row("standard", 480)],
    "nothing-under-480": [api_row("standard", 1080)],
    "thumbnail-and-config": [api_row("standard", 480, "image/jpeg"), api_row("panorama", 2048, "video/mp2t"),
                             api_row("standard", 1080), api_row("standard", 480)],
    "mp4-and-webm": [api_row("standard", 1080, "video/webm"), api_row("standard", 1080), api_row("standard", 720, "video/webm")],
}


def random_sets(count=300, seed=20261119):
    rng = random.Random(seed)
    out = []
    for i in range(count):
        rows = []
        for j in range(rng.randint(1, 6)):
            rt, h, mime = rng.choice(["standard", "panorama"]), rng.choice([360, 480, 720, 1080, 1440, 2048]), \
                rng.choice(["video/mp4", "video/webm"])
            rows.append({"mime_type": mime, "url": f"https://c.veocdn.com/m{i}/{rt}/r{j}-{h}.{mime.split('/')[1]}",
                         "height": h, "width": rng.choice([int(h * 16 / 9), None]), "render_type": rt,
                         "bit_rate": rng.choice([None, 0, 999, 1500, 5000, 2500000, 5000])})
        out.append(rows)
    return out


_YDL = {}


def ytdlp_pick_url(formats, fmt):
    """The file yt-dlp's own selector chooses for this -f from this format list (its own sorting included)."""
    yt_dlp = pytest.importorskip("yt_dlp")
    if fmt not in _YDL:
        _YDL[fmt] = yt_dlp.YoutubeDL({"format": fmt, "quiet": True, "no_warnings": True, "simulate": True})
    info = {"id": "m", "title": "Match", "extractor": "Veo", "extractor_key": "Veo", "webpage_url": MATCH,
            "formats": copy.deepcopy(formats)}
    return _YDL[fmt].process_ie_result(info, download=False)["url"]


def test_pick_equals_ytdlp_selector(monkeypatch):
    yt_dlp = pytest.importorskip("yt_dlp")
    sets = list(SHAPES.values()) + random_sets()
    compared, bad = 0, []
    for rows in sets:
        eligible = veo.eligible_rows(rows)
        formats = veo_formats(eligible)
        for quality in QUALITIES:
            for ffmpeg in (True, False):
                want = ytdlp_pick_url(formats, fmt_for(quality, ffmpeg))
                got = veo.pick_file(rows, quality, ffmpeg)["url"]
                compared += 1
                if got != want:
                    bad.append((quality, ffmpeg, [(r["render_type"], r["height"], r["mime_type"][6:], r["bit_rate"]) for r in eligible],
                                got, want))
    print(f"oracle yt-dlp {yt_dlp.version.__version__}: compared {compared}, differing {len(bad)}")
    assert compared == 3696
    assert bad == []


def test_pick_file_returns_a_row_of_the_list_it_was_given():
    rows = SHAPES["standard-first"]
    assert veo.pick_file(rows, "1080p", True) is rows[0]
    assert veo.pick_file(rows, "480p", True) is rows[1]
    assert veo.pick_file(rows, "best", True) is rows[2]
    assert veo.pick_file(rows, "1080p", False) is rows[1]    # without ffmpeg 1080p becomes <=720: the old quirk


JUNK = [
    {"mime_type": "image/jpeg", "url": "https://c.veocdn.com/m1/thumb-4000.jpg", "height": 4000, "render_type": "standard"},
    {"mime_type": "video/mp2t", "url": "https://c.veocdn.com/m1/pano.m3u8", "height": 4000, "render_type": "panorama"},
    {"mime_type": "video/mp4", "url": "https://cdn.example.test/other-2160.mp4", "height": 2160, "render_type": "standard"},
    {"mime_type": "video/mp4", "url": "http://c.veocdn.com/m1/plain-2160.mp4", "height": 2160, "render_type": "standard"},
    {"mime_type": "video/mp4", "height": 2160, "render_type": "standard"},
    {"mime_type": "video/mp4", "url": "https://c.veocdn.com.evil.test/m1/x.mp4", "height": 2160, "render_type": "standard"},
    "not a row", None,
]


@pytest.mark.parametrize("quality", QUALITIES)
@pytest.mark.parametrize("ffmpeg", [True, False])
def test_junk_rows_are_never_picked(quality, ffmpeg):
    assert veo.pick_file(JUNK, quality, ffmpeg) is None
    good = api_row("standard", 480)
    assert veo.pick_file(JUNK + [good], quality, ffmpeg) is good
    assert veo.pick_file([good] + JUNK, quality, ffmpeg) is good


def ytdlp_veo_formats(monkeypatch, rows, valid):
    """The format list yt-dlp's own Veo extractor builds for these rows, with its own panorama check answered by `valid`."""
    yt_dlp = pytest.importorskip("yt_dlp")
    from yt_dlp.extractor.veo import VeoIE
    meta = {"title": "t"}
    monkeypatch.setattr(VeoIE, "_download_json", lambda self, url, vid, *a, **k: rows if url.endswith("/videos") else meta)
    monkeypatch.setattr(VeoIE, "_is_valid_url", lambda self, url, vid, item="video", headers={}: valid(url))
    with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True}) as ydl:
        return VeoIE(ydl)._real_extract(MATCH)["formats"]


@pytest.mark.parametrize("shape", ["standard-first", "panorama-first", "panorama-only", "mixed-heights",
                                   "thumbnail-and-config", "standard-only"])
@pytest.mark.parametrize("pano_status", [404, 403, 200])
@pytest.mark.parametrize("quality", QUALITIES)
@pytest.mark.parametrize("ffmpeg", [True, False])
def test_invalid_panorama_is_skipped_like_ytdlp(monkeypatch, net, shape, pano_status, quality, ffmpeg):
    rows = SHAPES[shape]
    pano_urls = {r["url"] for r in rows if r.get("render_type") == "panorama" and r["mime_type"] != "video/mp2t"}
    formats = ytdlp_veo_formats(monkeypatch, rows, lambda url: not (url in pano_urls and pano_status >= 400))
    for r in rows:
        net.routes[r["url"]] = resp(pano_status if r["url"] in pano_urls else 200, b"x",
                                    {"Content-Type": "video/mp4"})
    ours = {r["url"] for r in veo.eligible_rows(rows)}
    kept = [f for f in formats if f["url"] in ours]     # yt-dlp also keeps image rows; this importer never does
    want = ytdlp_pick_url(kept, fmt_for(quality, ffmpeg)) if kept else None
    got = veo.choose_file(rows, quality, ffmpeg)
    assert (got["url"] if got else None) == want
    asked = [c["url"] for c in net.to("veocdn.com")]
    assert len(asked) == len(set(asked)) and set(asked) <= pano_urls    # only panorama files are asked for, once each
    assert all(c["method"] == "GET" for c in net.to("veocdn.com"))


def test_an_invalid_picked_panorama_costs_exactly_one_request(net):
    rows = [api_row("standard", 1080), api_row("standard", 480), api_row("panorama", 2048)]
    for r in rows:
        net.routes[r["url"]] = resp(404 if r["render_type"] == "panorama" else 200, b"x")
    assert veo.choose_file(rows, "best", True) is rows[0]
    assert len(net.to("veocdn.com")) == 1
    net.calls.clear()
    assert veo.choose_file(rows, "1080p", True) is rows[0]      # a panorama is not the pick: not asked at all
    assert net.calls == []


# ── STEP 4: the download ────────────────────────────────────────────────────

def one_file(net, route, rows=None):
    rows = serve(net, rows=rows, file_route=route)
    return extract(MATCH), rows


def test_download_writes_the_file_and_logs_no_url(net, tmp_path, caplog):
    caplog.set_level("INFO")
    r, _ = one_file(net, file_server())
    seen = []
    p = veo.download_file(r, str(tmp_path / "o.mp4"), "1080p", progress_callback=lambda pr: seen.append(pr.percent))
    assert p.status == "done" and p.percent == 100.0 and (tmp_path / "o.mp4").read_bytes() == DATA
    assert not (tmp_path / "o.mp4.part").exists()
    assert seen and seen[-1] == 100.0
    lines = [m for m in caplog.messages if m.startswith("VEO:")]
    assert lines == ["VEO: picked standard-1080p 1920x1080 from 1 file(s), downloading from c.veocdn.com",
                     f"VEO: downloaded {SIZE} of {SIZE} bytes"]
    assert "/m1/" not in " ".join(caplog.messages) and "Signature" not in " ".join(caplog.messages)


def test_download_resumes_after_a_dropped_connection(net, tmp_path):
    r, _ = one_file(net, file_server(drop_first_at=20000))
    p = veo.download_file(r, str(tmp_path / "o.mp4"), "1080p")
    assert p.status == "done", p.error
    assert (tmp_path / "o.mp4").read_bytes() == DATA
    ranges = [c["headers"].get("Range") for c in net.to("c.veocdn.com")]
    assert ranges == [None, "bytes=20000-"]
    assert not (tmp_path / "o.mp4.part").exists()


def test_download_restarts_when_range_is_ignored(net, tmp_path):
    def route(request, n):
        if n == 1:
            return resp(200, DATA, {"Server": "AmazonS3"}, fault_after=20000)
        return resp(200, DATA, {"Server": "AmazonS3"})      # a Range request answered 200: the whole file again
    r, _ = one_file(net, route)
    p = veo.download_file(r, str(tmp_path / "o.mp4"), "1080p")
    assert p.status == "done", p.error
    assert (tmp_path / "o.mp4").read_bytes() == DATA
    assert [c["headers"].get("Range") for c in net.to("c.veocdn.com")] == [None, "bytes=20000-"]


def test_download_fails_closed_without_a_size(net, tmp_path):
    r, _ = one_file(net, file_server(no_length=True))
    p = veo.download_file(r, str(tmp_path / "o.mp4"), "1080p")
    assert p.status == "error" and "did not say how large the file is" in p.error
    assert not (tmp_path / "o.mp4").exists() and not (tmp_path / "o.mp4.part").exists()
    assert len(net.to("c.veocdn.com")) == 1


def test_download_fails_on_a_short_file_and_leaves_no_part_file(net, tmp_path):
    r, _ = one_file(net, file_server(short_to=40000))
    p = veo.download_file(r, str(tmp_path / "o.mp4"), "1080p")
    assert p.status == "error"
    assert "of 60000 bytes" in p.error
    assert not (tmp_path / "o.mp4").exists() and not (tmp_path / "o.mp4.part").exists()
    assert len(net.to("c.veocdn.com")) == 5      # 5 attempts, no more


def test_download_gives_up_after_five_attempts_with_growing_pauses(net, tmp_path, monkeypatch):
    pauses = []
    monkeypatch.setattr(time, "sleep", lambda s: pauses.append(s))
    r, _ = one_file(net, lambda request, n: requests.exceptions.ConnectionError("reset"))
    p = veo.download_file(r, str(tmp_path / "o.mp4"), "1080p")
    assert p.status == "error" and "could not reach c.veocdn.com: ConnectionError" in p.error
    assert len(net.to("c.veocdn.com")) == 5 and pauses == [2, 4, 8, 16]


@pytest.mark.parametrize("code", [403, 404, 416])
def test_cdn_refusal_names_the_host_only(net, tmp_path, code):
    rows = [dict(api_row("standard", 1080), url=SIGNED_1080)]
    body = b'<?xml version="1.0"?><Error><Code>AccessDenied</Code></Error>'
    r, _ = one_file(net, resp(code, body, {"Server": "AmazonS3"}), rows=rows)
    p = veo.download_file(r, str(tmp_path / "o.mp4"), "1080p")
    assert p.status == "error"
    assert p.error == f"c.veocdn.com answered HTTP {code}"
    assert "Signature" not in p.error and "/m1/" not in p.error and "PLANT" not in p.error
    assert len(net.to("c.veocdn.com")) == 1      # a 4xx is not retried
    assert not (tmp_path / "o.mp4.part").exists()


def test_a_5xx_from_the_cdn_is_retried(net, tmp_path):
    r, _ = one_file(net, lambda request, n: resp(503, b"slow down") if n == 1 else file_server()(request, n))
    p = veo.download_file(r, str(tmp_path / "o.mp4"), "1080p")
    assert p.status == "done" and (tmp_path / "o.mp4").read_bytes() == DATA


def test_a_resume_that_does_not_continue_the_file_fails(net, tmp_path):
    def route(request, n):
        if n == 1:
            return resp(200, DATA, {"Server": "AmazonS3"}, fault_after=20000)
        return resp(206, DATA[5:], {"Content-Range": f"bytes 5-{SIZE - 1}/{SIZE}"})
    r, _ = one_file(net, route)
    p = veo.download_file(r, str(tmp_path / "o.mp4"), "1080p")
    assert p.status == "error" and "does not continue the file" in p.error
    assert not (tmp_path / "o.mp4.part").exists()


def test_download_picks_the_file_the_quality_names(net, tmp_path, monkeypatch):
    with_ffmpeg(monkeypatch, True)
    rows = [api_row("standard", 1080), api_row("standard", 480)]
    r, _ = one_file(net, file_server(), rows=rows)
    assert veo.download_file(r, str(tmp_path / "a.mp4"), "480p").status == "done"
    assert [c["url"] for c in net.to("c.veocdn.com")] == [rows[1]["url"]]


def test_a_result_with_no_files_ends_in_error_without_raising(net, tmp_path):
    p = veo.download_file(ExtractResult(title="t", platform="veo", video_files=[]), str(tmp_path / "o.mp4"), "1080p")
    assert p.status == "error" and "no downloadable video file" in p.error


# ── the self-check ──────────────────────────────────────────────────────────

def test_self_check_ok_reads_one_kib_with_a_range(net, capsys):
    serve(net, file_route=file_server())
    assert veo.check(MATCH) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[-1] == "RESULT OK" and len(out) <= 8
    cdn = net.to("c.veocdn.com")
    assert len(net.to("app.veo.co")) == 2 and len(cdn) == 1 and cdn[0]["headers"]["Range"] == "bytes=0-1023"
    assert not [l for l in out if "/m1/" in l or "Signature" in l]


def test_self_check_names_the_refusal(net, capsys):
    net.routes[API_MATCH] = cloudfront_403()
    assert veo.check(MATCH) == 1
    out = capsys.readouterr().out.splitlines()
    assert out[-1] == "RESULT FAIL match-api 403" and any("HTTP 403" in l for l in out)


@pytest.mark.parametrize("meta,said,result", [
    ({"privacy": "public", "is_accessible": False},
     "VEO marks this match as not accessible (privacy=public, is_accessible=False).", "RESULT FAIL match-api not-accessible"),
    ({"privacy": None, "is_accessible": False},
     "VEO marks this match as not accessible (privacy=None, is_accessible=False).", "RESULT FAIL match-api not-accessible"),
    ({"privacy": "private", "is_accessible": False},
     "VEO requires authentication. / VEO says this match is not public (privacy=private, is_accessible=False).",
     "RESULT FAIL match-api private"),
])
def test_self_check_prints_the_whole_reason_and_its_own_result(net, capsys, meta, said, result):
    serve(net, meta=match_json(**meta))
    assert veo.check(MATCH) == 1
    out = capsys.readouterr().out.splitlines()
    assert out[-1] == result
    assert any(l.startswith(said) for l in out), out


def test_self_check_does_not_cut_the_left_out_list(net, capsys):
    rows = [{"mime_type": "video/x-mp4-fragmented", "url": "https://c.veocdn.com/m1/v.mp4", "height": 1080},
            {"mime_type": "video/mp4", "url": "https://cdn.example.test/a.mp4?sig=SECRET", "height": 720}, "junk"]
    serve(net, rows=rows, meta=match_json(processing_status="processing", expiration_status="expired"))
    assert veo.check(MATCH) == 1
    out = capsys.readouterr().out.splitlines()
    assert out[-1] == "RESULT FAIL video-list 200"
    assert any(l.endswith("1 without a link (processing_status=processing, expiration_status=expired)") for l in out), out
    assert not [l for l in out if "SECRET" in l or "/a.mp4" in l]


# ── the other platforms are untouched ───────────────────────────────────────

class Ytdlp:
    """Stands in for `python -m yt_dlp`. Records every command; runs nothing."""

    def __init__(self, info=None):
        self.info = info
        self.info_cmds = []
        self.download_cmds = []
        self.rc = 0

    def run(self, cmd, *a, **k):
        assert list(cmd[:3]) == PY_YTDLP, f"unexpected command: {list(cmd)[:3]}"
        self.info_cmds.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(self.info), stderr="")

    def popen(self, cmd, *a, **k):
        assert list(cmd[:3]) == PY_YTDLP, f"unexpected command: {list(cmd)[:3]}"
        self.download_cmds.append(list(cmd))
        with open(cmd[cmd.index("-o") + 1], "wb") as f:
            f.write(b"\0" * 4096)
        proc = type("Proc", (), {})()
        proc.stdout = iter(["[download]  50.0% of 1.00GiB at 5.00MiB/s ETA 00:10",
                            "[download] 100% of 1.00GiB"])
        proc.returncode = self.rc
        proc.wait = lambda: self.rc
        return proc


def fake_ytdlp(monkeypatch, **kw):
    y = Ytdlp(**kw)
    monkeypatch.setattr(subprocess, "run", y.run)
    monkeypatch.setattr(subprocess, "Popen", y.popen)
    return y


def header_values(cmd):
    return [cmd[i + 1] for i, a in enumerate(cmd) if a == "--add-header"]


def api_job(monkeypatch, tmp_path, url, platform):
    import api_service as api
    monkeypatch.setattr(api, "JOBS_FILE", str(tmp_path / "jobs.json"))
    monkeypatch.setattr(api, "DOWNLOAD_DIR", str(tmp_path))
    monkeypatch.setattr(api, "NORMALIZE_VIDEO", False)
    monkeypatch.setattr(api, "S3_BUCKET", "")
    monkeypatch.setattr(api, "SPORTSREELZ_UPLOAD_URL", "")
    job = {"job_id": "6662f930", "video_url": url, "platform": platform, "user_id": "u1",
           "quality": "1080p", "title": None, "status": "queued", "percent": 0.0,
           "created_at": 0, "updated_at": 0}
    monkeypatch.setitem(api.jobs, "6662f930", job)
    return api, job


@pytest.mark.parametrize("quality", QUALITIES)
@pytest.mark.parametrize("ffmpeg", [True, False])
def test_the_format_selector_is_the_one_the_page_url_download_used(monkeypatch, tmp_path, quality, ffmpeg):
    # Pins the -f strings the picker oracle above uses to what multi_dl really builds (fed a non-VEO result).
    with_ffmpeg(monkeypatch, ffmpeg)
    y = fake_ytdlp(monkeypatch, info={})
    r = ExtractResult(title="t", platform="hudl", use_ytdlp=True, source_url="https://fan.hudl.com/watch?b=1")
    p = multi_dl.download_with_ytdlp(r, str(tmp_path / "out.mp4"), quality)
    assert p.status == "done"
    cmd = y.download_cmds[0]
    assert cmd[cmd.index("-f") + 1] == fmt_for(quality, ffmpeg)


def test_youtube_still_downloads_by_page_url_with_its_own_arguments(monkeypatch, tmp_path):
    y = fake_ytdlp(monkeypatch, info={"title": "Some video", "duration": 60})
    r = extract(YT)
    assert r.platform == "youtube"
    assert r.source_url == YT and r.direct_url is None
    assert r.headers["Referer"] == "https://www.youtube.com/"
    assert "Chrome/133.0.0.0" in r.headers["User-Agent"]
    p = multi_dl.download_with_ytdlp(r, str(tmp_path / "out.mp4"), "1080p")
    assert p.status == "done"
    cmd = y.download_cmds[0]
    assert cmd[-1] == YT
    assert "--extractor-args" in cmd
    assert any(a.startswith("youtube:player_client=") for a in cmd)
    assert "Referer:https://www.youtube.com/" in header_values(cmd)


def test_yt_dlp_result_with_a_page_url_and_a_file_url_still_downloads_the_page_url(monkeypatch, tmp_path):
    # HUDL's direct-stream branch (extractors/hudl.py _parse_hudl_streams) builds
    # this shape; multi_dl's rule "source_url wins when present" is unchanged.
    y = fake_ytdlp(monkeypatch, info={})
    r = ExtractResult(title="t", platform="hudl", direct_url="https://vcloud.hudl.com/x.mp4",
                      use_ytdlp=True, source_url="https://fan.hudl.com/watch?b=1",
                      headers={"X-Test": "1"})
    p = multi_dl.download_with_ytdlp(r, str(tmp_path / "out.mp4"), "1080p")
    assert p.status == "done"
    cmd = y.download_cmds[0]
    assert cmd[-1] == "https://fan.hudl.com/watch?b=1"
    assert header_values(cmd) == ["X-Test:1"]


@pytest.mark.parametrize("platform,url", [
    ("hudl", "https://fan.hudl.com/usa/nc/x/watch?b=1"),
    ("trace", "https://app.traceup.com/watch/1"),
    ("pixellot", "https://pixellot.tv/watch/1"),
])
def test_stream_platforms_still_use_their_own_downloader_not_yt_dlp(monkeypatch, tmp_path, platform, url):
    y = fake_ytdlp(monkeypatch, info={})
    api, job = api_job(monkeypatch, tmp_path, url, platform)
    m3u8 = "https://cdn.example.test/master.m3u8"
    seen = {}
    monkeypatch.setattr(api, "extract", lambda u, cookies=None, session_token=None: ExtractResult(
        title="t", platform=platform, m3u8_url=m3u8, headers={"Referer": "https://r.example.test/"}))
    monkeypatch.setattr(api, "fetch_and_select", lambda u, h, b, q: (u, None, None))

    class FakeDl:
        def __init__(self, ffmpeg_path):
            pass

        def download(self, u, out, headers, cb):
            seen["url"], seen["headers"] = u, headers
            with open(out, "wb") as f:
                f.write(b"\0" * 4096)
            p = DownloadProgress()
            p.status = "done"
            return p

    monkeypatch.setattr(api, "HudlDownloader", FakeDl)
    api._process_job("6662f930")
    assert job["status"] == "done", job.get("error")
    assert seen == {"url": m3u8, "headers": {"Referer": "https://r.example.test/"}}
    assert y.info_cmds == [] and y.download_cmds == []


# ── STEP 5: the wiring ──────────────────────────────────────────────────────

def test_whole_job_done_two_api_calls_no_ytdlp(monkeypatch, net, tmp_path):
    y = fake_ytdlp(monkeypatch, info={})
    serve(net, file_route=file_server())
    api, job = api_job(monkeypatch, tmp_path, MATCH, "veo")
    api._process_job("6662f930")
    assert job["status"] == "done", job.get("error")
    assert job["title"] == "Match - LPFC N1 G2008_09 U19" or job["title"].startswith("Match - LPFC N1")
    assert len(net.to("app.veo.co")) == 2
    assert y.info_cmds == [] and y.download_cmds == []
    assert not any("Authorization" in c["headers"] for c in net.calls)
    assert (tmp_path / "6662f930").is_dir()
    assert [p.read_bytes() for p in (tmp_path / "6662f930").glob("*.mp4")] == [DATA]


def test_hudl_direct_url_with_use_ytdlp_still_goes_to_ytdlp(monkeypatch, tmp_path):
    y = fake_ytdlp(monkeypatch, info={})
    api, job = api_job(monkeypatch, tmp_path, "https://fan.hudl.com/usa/nc/x/watch?b=1", "hudl")
    monkeypatch.setattr(api, "extract", lambda u, cookies=None, session_token=None: ExtractResult(
        title="t", platform="hudl", direct_url="https://vcloud.hudl.com/x.mp4", use_ytdlp=True,
        source_url="https://fan.hudl.com/watch?b=1"))
    api._process_job("6662f930")
    assert job["status"] == "done", job.get("error")
    assert len(y.download_cmds) == 1 and y.download_cmds[0][-1] == "https://fan.hudl.com/watch?b=1"


def test_cli_download_single_veo_uses_the_plain_download(monkeypatch, net, tmp_path):
    y = fake_ytdlp(monkeypatch, info={})
    serve(net, file_route=file_server())
    ok = multi_dl.download_single(MATCH, str(tmp_path), "1080p", ffmpeg_path="ffmpeg")
    assert ok is True
    assert y.info_cmds == [] and y.download_cmds == []
    assert [p.read_bytes() for p in tmp_path.glob("*.mp4")] == [DATA]


# ── STEP 6: the password never leaves the request ───────────────────────────

PLANT = "PLANTPW_9f3a"


def test_platform_password_never_leaves_the_request(monkeypatch, net, tmp_path, caplog):
    from concurrent.futures import ThreadPoolExecutor
    y = fake_ytdlp(monkeypatch, info={})
    serve(net, file_route=file_server())
    api, _ = api_job(monkeypatch, tmp_path, MATCH, "veo")
    api.jobs.clear()
    ex = ThreadPoolExecutor(max_workers=1)
    monkeypatch.setattr(api, "executor", ex)
    caplog.set_level("DEBUG")
    req = api.ImportRequest(user_id="u1", video_url=MATCH, platform="veo", platform_email="plant@example.invalid",
                            platform_password=PLANT, quality="1080p")
    try:
        api.start_import(req).send(None)      # no await inside, and an event loop needs sockets this file forbids
    except StopIteration as done:
        resp_ = done.value
    ex.shutdown(wait=True)
    job = api.jobs[resp_.job_id]
    assert job["status"] == "done", job.get("error")
    api._persist_jobs()
    saved = (tmp_path / "jobs.json").read_bytes().decode("utf-8", "replace")
    outgoing = json.dumps([[c["url"], c["headers"]] for c in net.calls])
    argvs = json.dumps(y.info_cmds + y.download_cmds)
    for where, text in [("headers", outgoing), ("argv", argvs), ("jobs.json", saved), ("log", " ".join(caplog.messages)),
                        ("job", json.dumps(job)), ("paths", " ".join(str(p) for p in tmp_path.rglob("*")))]:
        assert PLANT not in text and "plant@example" not in text, where
    assert not any("Authorization" in c["headers"] for c in net.calls)


# ── VEO_PROXY: only VEO's own requests go through the proxy ─────────────────

PROXY_PW = "PLANTPROXYPW_7c1"
PROXY = f"http://plantuser:{PROXY_PW}@proxy.example.test:8080"
OTHER = "http://other.invalid:1"
PROXY_BAD = "VEO_PROXY is set but is not a proxy address of the form http://user:password@host:port"
FILES_BAD = "VEO_PROXY_FILES must be yes or no"
PROXY_PIECES = (PROXY_PW, "plantuser", "proxy.example.test", ":8080")
PANO_ROWS = [api_row("panorama", 2048), api_row("standard", 480)]     # "best" picks the panorama: one probe, one stream


def machine_proxies(monkeypatch):
    """What a server's own environment could say: every one of these must lose to VEO_PROXY for VEO hosts."""
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.setenv(var, OTHER)
    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setenv("no_proxy", "*")


def run_flow(net, tmp_path, rows=None):
    """Both API calls, the panorama probe and the file stream, the way a job makes them."""
    serve(net, rows=PANO_ROWS if rows is None else rows, file_route=file_server())
    r = extract(MATCH)
    p = veo.download_file(r, str(tmp_path / "o.mp4"), "best")
    assert p.status == "done", p.error


def test_proxy_s1_unset_or_empty_leaves_every_request_as_before(net, tmp_path, monkeypatch):
    sent = []
    real = requests.request
    monkeypatch.setattr(requests, "request", lambda *a, **k: sent.append(k) or real(*a, **k))
    monkeypatch.setenv("VEO_PROXY_FILES", "garbage")      # means nothing without a proxy
    monkeypatch.setenv("HTTPS_PROXY", OTHER)              # the machine's own setting is not touched
    for value in (None, "", "   "):
        if value is not None:
            monkeypatch.setenv("VEO_PROXY", value)
        net.calls.clear()
        sent.clear()
        run_flow(net, tmp_path)
        assert len(net.calls) == 4 and len(sent) == 4
        assert all("proxies" not in k for k in sent)
        assert all(c["kw"]["proxies"].get("https") == OTHER for c in net.calls)
        assert veo._proxies_for(API_MATCH) is None and veo._proxies_for(CDN_480) is None
        assert veo._route_line() == "route: api=direct files=direct"


def test_proxy_s2_veo_requests_go_through_the_proxy(net, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("VEO_PROXY", PROXY)
    run_flow(net, tmp_path)
    api, cdn = net.to("app.veo.co"), net.to("c.veocdn.com")
    assert len(api) == 2 and len(cdn) == 2        # match, list | the panorama probe, the file
    for c in api + cdn:
        assert c["kw"]["proxies"]["https"] == PROXY and c["kw"]["proxies"]["http"] == PROXY
    net.calls.clear()
    serve(net, file_route=file_server())
    assert veo.check(MATCH) == 0
    assert [c["kw"]["proxies"]["https"] for c in net.calls] == [PROXY] * 3        # match, list, the 1 KiB read
    assert "route: api=proxy files=proxy" in capsys.readouterr().out
    net.calls.clear()
    net.routes["https://x1.veocdn.com/a/b.mp4"] = file_server()                    # any *.veocdn.com host is VEO's
    assert veo.download_file(extract("https://x1.veocdn.com/a/b.mp4"), str(tmp_path / "p.mp4")).status == "done"
    assert [c["kw"]["proxies"]["https"] for c in net.calls] == [PROXY]
    # the host decides, from the request's own URL; any other host is refused and nothing is sent
    net.calls.clear()
    for url in ("https://example.test/x", "https://app.veo.co.evil.test/api", "https://evilveocdn.com/a.mp4",
                "https://c.veocdn.com.evil.test/a.mp4", "https://veo.co/x", "not a url"):
        with pytest.raises(ExtractionError) as e:
            veo._http_get(url, {})
        assert e.value.stage == "proxy-route" and not any(p in str(e.value) for p in PROXY_PIECES)
    assert net.calls == []
    monkeypatch.setattr(veo, "API_URL", "https://veo-probe.invalid/api/app/matches/")
    assert veo._proxies_for("https://veo-probe.invalid/api/app/matches/x")["https"] == PROXY
    with pytest.raises(ExtractionError):
        veo._proxies_for(API_MATCH)


# n.com and o.co are suffixes of the VEO host they hide: a check that compares hosts by suffix lets them through
BACKSLASH_LINKS = ["https://evil.invalid\\@c.veocdn.com/x.mp4", "https://evil.invalid\\@app.veo.co/api/app/matches/x",
                   "https://n.com\\@c.veocdn.com/x.mp4", "https://o.co\\@app.veo.co/api/app/matches/x"]


def test_proxy_s2b_a_link_the_two_parsers_read_differently_is_never_sent(net, tmp_path, monkeypatch):
    """urlsplit reads c.veocdn.com, requests connects to evil.invalid: with or without VEO_PROXY nothing may be sent."""
    for url in BACKSLASH_LINKS:
        assert veo.urlsplit(url).hostname in ("c.veocdn.com", "app.veo.co")
        assert urllib3.util.parse_url(url).host == url.split("//")[1].split("\\")[0]
        assert veo._agreed_host(url) == "" and veo._host_kind(url) is None and not veo._host_ok(url)
    for proxy in (PROXY, None):
        if proxy:
            monkeypatch.setenv("VEO_PROXY", proxy)
        for url in BACKSLASH_LINKS:
            net.calls.clear()
            with pytest.raises(ExtractionError) as e:
                extract(url)
            assert e.value.stage == "link" and not any(p in str(e.value) for p in PROXY_PIECES)
            p = veo.download_file(ExtractResult(title="t", platform="veo", video_files=[{"url": url, "mime_type": "video/mp4", "render_type": "standard"}]),
                                  str(tmp_path / "o.mp4"))
            assert p.status == "error"
            assert net.calls == []
    monkeypatch.setenv("VEO_PROXY", PROXY)
    with pytest.raises(ExtractionError) as e:
        veo._http_get(BACKSLASH_LINKS[0], {})
    assert e.value.stage == "proxy-route" and net.calls == []


BAD_LINKS = ["https://[c.veocdn.com/x.mp4", "https://[::1/x.mp4"]      # urlsplit itself raises ValueError on these


def test_proxy_r1_a_link_urlsplit_cannot_parse_is_refused_not_raised(net, tmp_path, monkeypatch, capsys):
    """One malformed row in VEO's list must not fail the job, with or without VEO_PROXY (as 652998d)."""
    good = api_row("standard", 1080)
    for proxy in (None, PROXY):
        if proxy:
            monkeypatch.setenv("VEO_PROXY", proxy)
        for bad in BAD_LINKS:
            with pytest.raises(ValueError):
                urlsplit(bad)
            assert veo._agreed_host(bad) == "" and veo._host_kind(bad) is None and veo._host_ok(bad) is False
            brow = {"url": bad, "mime_type": "video/mp4", "render_type": "standard", "height": 2160, "width": 3840}
            assert veo.eligible_rows([brow, good]) == [good]
            assert veo.choose_file([brow, good], "best", True) == good
            net.calls.clear()
            serve(net, rows=[good], file_route=file_server())
            p = veo.download_file(ExtractResult(title="t", platform="veo", video_files=[brow, good]), str(tmp_path / "o.mp4"))
            assert p.status == "done", p.error
            assert all(c["url"] == good["url"] for c in net.to("veocdn"))
            net.calls.clear()
            with pytest.raises(ExtractionError) as e:
                veo.VeoExtractor().extract(bad)      # extractors.extract() itself raises on such a link before VEO is asked, as before
            assert e.value.stage == "link" and net.calls == []
            assert veo.check(bad) == 1
            assert capsys.readouterr().out.splitlines()[-1] == "RESULT FAIL link -"
    with pytest.raises(ExtractionError) as e:                  # the routing function refuses it too (VEO_PROXY is still set)
        veo._http_get(BAD_LINKS[0], {})
    assert e.value.stage == "proxy-route" and net.calls == []


def test_proxy_l1_an_environment_proxy_never_carries_a_veo_request(net, tmp_path, monkeypatch, capsys):
    """What the route line says is what happens: files=direct means no proxy at all, ALL_PROXY or not."""
    monkeypatch.setenv("VEO_PROXY", PROXY)
    monkeypatch.setenv("VEO_PROXY_FILES", "no")
    for env in ({"ALL_PROXY": OTHER}, {"all_proxy": OTHER}, {"HTTPS_PROXY": OTHER}, {"HTTP_PROXY": OTHER, "NO_PROXY": "app.veo.co"}):
        for var in PROXY_ENV:
            monkeypatch.delenv(var, raising=False)
        monkeypatch.setenv("VEO_PROXY", PROXY)
        monkeypatch.setenv("VEO_PROXY_FILES", "no")
        for k, v in env.items():
            monkeypatch.setenv(k, v)
        net.calls.clear()
        run_flow(net, tmp_path)
        api_calls, cdn_calls = net.to("app.veo.co"), net.to("c.veocdn.com")
        assert len(api_calls) == 2 and len(cdn_calls) == 2, env
        for c in api_calls:
            assert requests.utils.select_proxy(c["url"], c["kw"]["proxies"]) == PROXY, env
        for c in cdn_calls:
            assert requests.utils.select_proxy(c["url"], c["kw"]["proxies"]) is None, env
        net.calls.clear()
        serve(net, file_route=file_server())
        assert veo.check(MATCH) == 0
        assert "route: api=proxy files=direct" in capsys.readouterr().out
        assert requests.utils.select_proxy(CDN_1080, net.to("c.veocdn.com")[0]["kw"]["proxies"]) is None
    monkeypatch.delenv("VEO_PROXY_FILES")      # files=yes: the proxy, never the machine's one
    for k, v in {"ALL_PROXY": OTHER}.items():
        monkeypatch.setenv(k, v)
    net.calls.clear()
    run_flow(net, tmp_path)
    assert {requests.utils.select_proxy(c["url"], c["kw"]["proxies"]) for c in net.calls} == {PROXY}


def test_proxy_l2_a_redirect_off_VEO_hosts_is_refused(net, tmp_path, monkeypatch):
    monkeypatch.setenv("VEO_PROXY", PROXY)
    net.routes[API_MATCH] = resp(302, b"", {"Location": "http://not-veo.invalid/steal"})
    with pytest.raises(ExtractionError) as e:
        extract(MATCH)
    assert e.value.stage == "proxy-route" and not any(p in str(e.value) for p in PROXY_PIECES)
    assert [c["url"] for c in net.calls] == [API_MATCH]                       # the hop off VEO's hosts was never sent
    for target in ("https://veocdn.com.evil.test/a.mp4", "https://evil.invalid\\@c.veocdn.com/a.mp4", "//example.test/a.mp4"):
        net.calls.clear()
        net.routes[CDN_480] = resp(307, b"", {"Location": target})
        with pytest.raises(ExtractionError) as e:
            veo._http_get(CDN_480, {}, stream=True)
        assert e.value.stage == "proxy-route" and [c["url"] for c in net.calls] == [CDN_480]
    # a redirect between VEO's own hosts is followed, every hop through the proxy, and a loop ends
    net.calls.clear()
    net.routes[CDN_480] = resp(302, b"", {"Location": "https://x1.veocdn.com/a/b.mp4"})
    net.routes["https://x1.veocdn.com/a/b.mp4"] = file_server()
    r = veo._http_get(CDN_480, {}, stream=True)
    assert r.status_code == 200 and [c["url"] for c in net.calls] == [CDN_480, "https://x1.veocdn.com/a/b.mp4"]
    assert [c["kw"]["proxies"]["https"] for c in net.calls] == [PROXY, PROXY]
    r.close()
    net.calls.clear()
    net.routes[CDN_480] = lambda request, n: resp(302, b"", {"Location": "/again"}) if n == 1 else resp(302, b"", {"Location": CDN_480})
    net.routes["https://c.veocdn.com/again"] = resp(302, b"", {"Location": CDN_480})
    with pytest.raises(requests.exceptions.TooManyRedirects):
        veo._http_get(CDN_480, {}, stream=True)
    assert len(net.calls) == veo._MAX_REDIRECTS + 1


def test_proxy_l3_a_failure_carries_no_proxy_address_in_its_traceback(net, tmp_path, monkeypatch):
    import traceback
    monkeypatch.setenv("VEO_PROXY", PROXY)
    leaky = f"HTTPSConnectionPool(host='app.veo.co'): proxy {PROXY} 407 Proxy Authentication Required"

    def text(exc):
        return "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))

    FURL = api_row("standard", 1080)["url"]
    net.routes[API_MATCH] = requests.exceptions.ProxyError(leaky)
    with pytest.raises(ExtractionError) as e:
        extract(MATCH)
    assert e.value.__cause__ is None and e.value.__suppress_context__ and "through VEO_PROXY" in str(e.value)
    assert not any(p in text(e.value) for p in PROXY_PIECES)
    serve(net, file_route=requests.exceptions.ProxyError(leaky))
    state = {"have": 0, "total": None}
    with pytest.raises(veo._Retry) as e:
        veo._stream_to(FURL, str(tmp_path / "o.part"), DownloadProgress(), None, state)
    assert e.value.__cause__ is None and e.value.__suppress_context__ and not any(p in text(e.value) for p in PROXY_PIECES)
    net.routes[FURL] = resp(200, DATA, {"Content-Length": str(SIZE)}, fault_after=100)
    net.routes[FURL].raw.read1 = lambda amt=None, decode_content=None: (_ for _ in ()).throw(requests.exceptions.ProxyError(leaky))
    with pytest.raises(veo._Retry) as e:
        veo._stream_to(FURL, str(tmp_path / "o.part"), DownloadProgress(), None, {"have": 0, "total": None})
    assert e.value.__cause__ is None and e.value.__suppress_context__ and not any(p in text(e.value) for p in PROXY_PIECES)


def test_proxy_r4_the_self_check_reports_a_file_read_redirected_off_VEO(net, monkeypatch, capsys):
    """check() ends with a RESULT line, not a traceback, when the 1 KiB read is sent off VEO's hosts (as the API-host redirect does)."""
    monkeypatch.setenv("VEO_PROXY", PROXY)
    serve(net, file_route=resp(302, b"", {"Location": "https://evil.invalid/steal.mp4"}))
    assert veo.check(MATCH) == 1
    out = capsys.readouterr().out.splitlines()
    assert out[-1] == "RESULT FAIL proxy-route -"
    assert "this request is not to a VEO host, so it was not sent" in out[-2]
    assert not any(piece in "\n".join(out) for piece in PROXY_PIECES)
    assert not net.to("evil.invalid")                      # the hop off VEO's hosts was never sent
    net.calls.clear()
    net.routes[API_MATCH] = resp(302, b"", {"Location": "https://evil.invalid/api"})
    assert veo.check(MATCH) == 1
    assert capsys.readouterr().out.splitlines()[-1] == "RESULT FAIL proxy-route -"


def test_proxy_r6_a_redirect_hop_that_is_not_https_is_refused_before_it_is_sent(net, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("VEO_PROXY", PROXY)
    for target in ("http://c.veocdn.com/a/b.mp4", "ftp://c.veocdn.com/a/b.mp4", "HTTP://x1.veocdn.com/a/b.mp4"):
        net.calls.clear()
        net.routes[CDN_480] = resp(302, b"", {"Location": target})
        net.routes[target] = file_server()                  # reachable if it were sent
        with pytest.raises(ExtractionError) as e:
            veo._http_get(CDN_480, {}, stream=True)
        assert e.value.stage == "proxy-route" and not any(p in str(e.value) for p in PROXY_PIECES)
        assert [c["url"] for c in net.calls] == [CDN_480], target
    net.calls.clear()
    net.routes[API_MATCH] = resp(301, b"", {"Location": "http://app.veo.co/api/app/matches/x"})
    with pytest.raises(ExtractionError) as e:
        extract(MATCH)
    assert e.value.stage == "proxy-route" and [c["url"] for c in net.calls] == [API_MATCH]
    serve(net, file_route=resp(307, b"", {"Location": "http://c.veocdn.com/a.mp4"}))
    net.calls.clear()
    assert veo.check(MATCH) == 1
    assert capsys.readouterr().out.splitlines()[-1] == "RESULT FAIL proxy-route -"
    assert not [c for c in net.calls if c["url"].startswith("http://")]
    net.calls.clear()                                       # an https hop, relative or scheme-relative, is still followed
    for target, final in (("/again/b.mp4", "https://c.veocdn.com/again/b.mp4"), ("//x2.veocdn.com/a.mp4", "https://x2.veocdn.com/a.mp4")):
        net.routes[CDN_480] = resp(302, b"", {"Location": target})
        net.routes[final] = file_server()
        r = veo._http_get(CDN_480, {}, stream=True)
        assert r.status_code == 200 and net.calls[-1]["url"] == final
        r.close()


def test_proxy_r7_a_redirect_target_is_read_the_way_requests_reads_it(net, monkeypatch):
    """A UTF-8 Location arrives as latin-1 text; requests decodes it as UTF-8 and the hop loop must too. An empty Location is no redirect."""
    sent = ("/gate/x" + chr(0xe9) + ".mp4").encode("utf-8").decode("latin-1")      # what http.client hands over for a UTF-8 header
    want = "https://c.veocdn.com/gate/x%C3%A9.mp4"
    net.routes[CDN_480] = resp(302, b"", {"Location": sent})
    net.routes[want] = file_server()
    seen = {}
    for label in ("requests", "hop loop"):
        net.calls.clear()
        if label == "hop loop":
            monkeypatch.setenv("VEO_PROXY", PROXY)
        r = veo._http_get(CDN_480, {}, stream=True)
        seen[label] = (r.status_code, [c["url"] for c in net.calls])
        r.close()
    assert seen["hop loop"] == seen["requests"] == (200, [CDN_480, want])
    for target in ("https://evil.invalid/x" + chr(0xc3) + chr(0xa9), "http://c.veocdn.com/x" + chr(0xc3) + chr(0xa9)):   # every hop is still checked
        net.calls.clear()
        net.routes[CDN_480] = resp(302, b"", {"Location": target})
        with pytest.raises(ExtractionError) as e:
            veo._http_get(CDN_480, {}, stream=True)
        assert e.value.stage == "proxy-route" and [c["url"] for c in net.calls] == [CDN_480]
    for headers in ({"Location": ""}, {}):                        # no target: that answer comes back, as requests returns it
        net.routes[CDN_480] = resp(302, b"", headers)
        seen = {}
        for label in ("requests", "hop loop"):
            net.calls.clear()
            if label == "requests":
                monkeypatch.delenv("VEO_PROXY")
            else:
                monkeypatch.setenv("VEO_PROXY", PROXY)
            r = veo._http_get(CDN_480, {}, stream=True)
            seen[label] = (r.status_code, [c["url"] for c in net.calls])
            r.close()
        assert seen["hop loop"] == seen["requests"] == (302, [CDN_480]), headers


def test_proxy_r8_every_hop_takes_the_route_of_its_own_host(net, monkeypatch):
    """With VEO_PROXY_FILES=no a hop to the API host goes through the proxy and a hop to the file host goes direct, whichever host the request started on."""
    monkeypatch.setenv("VEO_PROXY", PROXY)
    monkeypatch.setenv("VEO_PROXY_FILES", "no")
    to_api, to_file = API_VIDEOS, "https://x1.veocdn.com/a/b.mp4"
    for start, hop in ((CDN_480, to_api), (API_MATCH, to_file)):
        net.calls.clear()
        net.routes[start] = resp(302, b"", {"Location": hop})
        net.routes[hop] = file_server()
        veo._http_get(start, {}, stream=True).close()
        assert [c["url"] for c in net.calls] == [start, hop]
        assert [requests.utils.select_proxy(c["url"], c["kw"]["proxies"]) for c in net.calls] ==             [None if start == CDN_480 else PROXY, PROXY if hop == to_api else None]


def test_proxy_r5_the_CA_bundle_is_read_from_the_environment_like_requests_does(net, tmp_path, monkeypatch):
    monkeypatch.setenv("VEO_PROXY", PROXY)
    monkeypatch.setenv("HTTPS_PROXY", OTHER)                # nothing else from the environment may count
    net.routes[CDN_1080] = file_server()
    oracle = requests.Session()
    for env, want in (({}, True), ({"REQUESTS_CA_BUNDLE": "/ca/req.pem"}, "/ca/req.pem"), ({"CURL_CA_BUNDLE": "/ca/curl.pem"}, "/ca/curl.pem"),
                      ({"REQUESTS_CA_BUNDLE": "/ca/req.pem", "CURL_CA_BUNDLE": "/ca/curl.pem"}, "/ca/req.pem"),
                      ({"REQUESTS_CA_BUNDLE": "", "CURL_CA_BUNDLE": "/ca/curl.pem"}, "/ca/curl.pem")):
        for var in ("REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE"):
            monkeypatch.delenv(var, raising=False)
        for k, v in env.items():
            monkeypatch.setenv(k, v)
        net.calls.clear()
        r = veo._http_get(CDN_1080, {}, stream=True)
        r.close()
        assert requests.utils.select_proxy(CDN_1080, net.calls[0]["kw"]["proxies"]) == PROXY
        assert net.calls[0]["kw"]["verify"] == want == oracle.merge_environment_settings(CDN_1080, {}, None, True, None)["verify"], env
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", "/ca/req.pem")  # with VEO_PROXY unset the request is exactly as before: no verify argument
    monkeypatch.delenv("VEO_PROXY")
    sent = []
    real = requests.request
    monkeypatch.setattr(requests, "request", lambda *a, **k: sent.append(k) or real(*a, **k))
    veo._http_get(CDN_1080, {}, stream=True).close()
    assert len(sent) == 1 and "verify" not in sent[0] and "proxies" not in sent[0]


def test_proxy_s3_files_follow_VEO_PROXY_FILES(net, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("VEO_PROXY", PROXY)
    machine_proxies(monkeypatch)
    for value in (None, "", "yes"):
        if value is not None:
            monkeypatch.setenv("VEO_PROXY_FILES", value)
        net.calls.clear()
        run_flow(net, tmp_path)
        assert all(c["kw"]["proxies"]["https"] == PROXY for c in net.calls)
        assert veo._route_line() == "route: api=proxy files=proxy"
    monkeypatch.setenv("VEO_PROXY_FILES", "no")
    monkeypatch.delenv("NO_PROXY", raising=False)      # so the machine's HTTPS_PROXY would apply to a request that carries no proxies of its own
    monkeypatch.delenv("no_proxy", raising=False)
    net.calls.clear()
    run_flow(net, tmp_path)
    assert all(c["kw"]["proxies"]["https"] == PROXY for c in net.to("app.veo.co")) and len(net.to("app.veo.co")) == 2
    cdn = net.to("c.veocdn.com")
    assert len(cdn) == 2
    for c in cdn:        # direct for real: neither VEO_PROXY nor the machine's own HTTPS_PROXY / ALL_PROXY
        assert not c["kw"]["proxies"].get("https") and not c["kw"]["proxies"].get("http")
    net.calls.clear()
    serve(net, file_route=file_server())
    assert veo.check(MATCH) == 0
    assert "route: api=proxy files=direct" in capsys.readouterr().out
    for bad in ("maybe", "NO", "Yes", "true", "1", "nox"):
        monkeypatch.setenv("VEO_PROXY_FILES", bad)
        net.calls.clear()
        with pytest.raises(ExtractionError) as e:
            extract(MATCH)
        assert str(e.value) == FILES_BAD and e.value.stage == "proxy-config"
        assert net.calls == []


BAD_PROXIES = ["socks5://plantuser:PLANTPROXYPW_7c1@proxy.example.test:1080", "plantuser:PLANTPROXYPW_7c1@proxy.example.test:8080",
               "http://plantuser:PLANTPROXYPW_7c1@proxy.example.test", "http://plantuser:PLANTPROXYPW_7c1@proxy.example.test:port",
               "http://plantuser:PLANTPROXYPW_7c1@proxy.example.test:99999", "ftp://plantuser:PLANTPROXYPW_7c1@proxy.example.test:21",
               "http://plantuser:PLANTPROXYPW_7c1@:8080", "http://plantuser:PLANTPROXYPW_7c1@proxy.example.test:8080/some/path",
               "http://plantuser:PLANTPROXYPW_7c1@proxy.example.test:8080?x=1", "PLANTPROXYPW_7c1", "http://[::1"]


@pytest.mark.parametrize("bad", BAD_PROXIES)
def test_proxy_s4_a_bad_address_is_an_error_never_a_direct_request(net, tmp_path, monkeypatch, capsys, bad):
    monkeypatch.setenv("VEO_PROXY", bad)
    serve(net, file_route=file_server())
    with pytest.raises(ExtractionError) as e:
        extract(MATCH)
    assert str(e.value) == PROXY_BAD and e.value.stage == "proxy-config"
    p = veo.download_file(ExtractResult(title="t", platform="veo", video_files=[api_row("standard", 1080)]),
                          str(tmp_path / "o.mp4"), "1080p")
    assert p.status == "error" and p.error == PROXY_BAD
    assert veo.check(MATCH) == 1
    out = capsys.readouterr().out
    assert out.splitlines()[-1] == "RESULT FAIL proxy-config -" and PROXY_BAD in out
    assert not any(piece in out + p.error for piece in PROXY_PIECES)
    assert net.calls == []


def test_proxy_s5_env_cannot_redirect_or_bypass_veo_requests(net, tmp_path, monkeypatch):
    monkeypatch.setenv("VEO_PROXY", PROXY)
    machine_proxies(monkeypatch)
    run_flow(net, tmp_path)
    calls = net.to("app.veo.co") + net.to("c.veocdn.com")
    assert len(calls) == 4
    for c in calls:
        assert c["kw"]["proxies"]["https"] == PROXY
        assert requests.utils.select_proxy(c["url"], c["kw"]["proxies"]) == PROXY        # what the adapter would use


def test_proxy_s6_the_proxy_address_never_appears_anywhere(monkeypatch, net, tmp_path, caplog, capsys):
    monkeypatch.setenv("VEO_PROXY", PROXY)
    caplog.set_level("DEBUG")
    leaky = f"HTTPSConnectionPool(host='app.veo.co'): proxy {PROXY} 407 Proxy Authentication Required"
    api, job = api_job(monkeypatch, tmp_path, MATCH, "veo")
    texts = []
    for refusal in (requests.exceptions.ProxyError(leaky), requests.exceptions.ConnectTimeout(leaky),
                    requests.exceptions.ConnectionError(leaky)):
        net.calls.clear()
        net.routes[API_MATCH] = refusal
        api._process_job("6662f930")
        assert job["status"] == "error"
        assert job["error"] == f"Could not reach VEO's match API through VEO_PROXY: {type(refusal).__name__}"
        assert len(net.calls) == 2
        texts += [json.dumps(job)]
        assert veo.check(MATCH) == 1
        out = capsys.readouterr().out
        assert "through VEO_PROXY" in out and out.splitlines()[-1] == "RESULT FAIL match-api unreachable"
        texts.append(out)
    # the file host refusing the tunnel
    serve(net, file_route=requests.exceptions.ProxyError(leaky))
    r = extract(MATCH)
    p = veo.download_file(r, str(tmp_path / "o.mp4"), "1080p")
    assert p.status == "error"
    texts += [p.error, json.dumps(p.__dict__, default=str)]
    assert veo.check(MATCH) == 1
    texts.append(capsys.readouterr().out)
    # a bad address, through the whole job
    monkeypatch.setenv("VEO_PROXY", "socks5://plantuser:PLANTPROXYPW_7c1@proxy.example.test:1080")
    api._process_job("6662f930")
    assert job["error"] == PROXY_BAD
    api._persist_jobs()
    texts += [(tmp_path / "jobs.json").read_bytes().decode("utf-8", "replace"), json.dumps(job), " ".join(caplog.messages),
              " ".join(str(c["headers"]) for c in net.calls)]
    for text in texts:
        assert not any(piece in text for piece in PROXY_PIECES), text[:200]


@pytest.mark.parametrize("env,line", [
    ({"VEO_PROXY": PROXY}, "route: api=proxy files=proxy"),
    ({"VEO_PROXY": PROXY, "VEO_PROXY_FILES": "no"}, "route: api=proxy files=direct"),
    ({}, "route: api=direct files=direct"),
])
def test_proxy_s7_the_self_check_names_its_route(net, monkeypatch, capsys, env, line):
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    serve(net, file_route=file_server())
    assert veo.check(MATCH) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith("VEO check:") and out[1] == line and out[-1] == "RESULT OK"
    assert not any(piece in "\n".join(out) for piece in PROXY_PIECES)
    monkeypatch.setenv("VEO_PROXY", "nonsense")
    assert veo.check(MATCH) == 1
    assert capsys.readouterr().out.splitlines()[-1] == "RESULT FAIL proxy-config -"


def test_proxy_s8_only_veo_py_knows_the_setting_and_no_proxy_variable_is_set(net, tmp_path, monkeypatch):
    skip = {"tests", ".git", "__pycache__", ".pytest_cache"}
    readers = [str(p.relative_to(ROOT)).replace("\\", "/") for p in ROOT.rglob("*.py")
               if not skip & set(p.relative_to(ROOT).parts) and "VEO_PROXY" in p.read_text(encoding="utf-8", errors="replace")]
    assert readers == ["extractors/veo.py"]
    tail = "_PRO" + "XY"      # split so this very file does not read as a writer
    writers = re.compile(rf"environ\[.(HTTPS?|ALL|NO){tail}|put" + "env" + rf"|setdefault\(.(HTTPS?|ALL){tail}|environ\.update")
    assert [p.name for p in ROOT.rglob("*.py") if not skip & set(p.relative_to(ROOT).parts)
            and writers.search(p.read_text(encoding="utf-8", errors="replace"))] == []
    monkeypatch.setenv("VEO_PROXY", PROXY)
    before = dict(os.environ)
    run_flow(net, tmp_path)
    assert dict(os.environ) == before
    assert not any(v in os.environ for v in PROXY_ENV if v != "VEO_PROXY")


def test_proxy_s9_the_suite_does_not_depend_on_the_machine():
    if os.environ.get("VEO_S9_INNER"):
        assert not [v for v in PROXY_ENV if v in os.environ]      # the autouse fixture removed all of them
        return
    env = dict(os.environ, VEO_S9_INNER="1", PYTHONDONTWRITEBYTECODE="1")
    env.update({v: "http://machine.invalid:9" for v in PROXY_ENV})
    env["NO_PROXY"] = env["no_proxy"] = "*"
    done = subprocess.run([sys.executable, "-m", "pytest", str(Path(__file__)), "-q", "-p", "no:cacheprovider",
                           "-k", "test_proxy_s9 or test_proxy_s1_ or test_api_requests_use_default"],
                          cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=300)
    assert done.returncode == 0, done.stdout[-1500:]
    assert " passed" in done.stdout and "failed" not in done.stdout

"""Unit + integration tests for Svidious.

Standard library only. A fake yt-dlp executable returns canned JSON, so
no network and no real yt-dlp are needed. Run from the project root:

    python3 -m unittest discover -s tests -v
"""

import gzip
import http.client
import json
import os
import re
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import app as svidious  # noqa: E402

VIDEO_ID = "dQw4w9WgXcQ"
VIDEO_ID_2 = "abcdefghijk"  # 11 chars
CHANNEL_ID = "UC" + "a" * 22
CHANNEL_ID_2 = "UC" + "b" * 22
EVIL_TITLE = '<script>alert("x")</script> テスト動画'


def write_fake_ytdlp(directory: str, stream_url: str) -> str:
    search = {
        "entries": [
            {"id": VIDEO_ID, "title": EVIL_TITLE, "channel": "テストch",
             "channel_id": CHANNEL_ID, "duration": 212,
             "view_count": 1234567, "upload_date": "20260101"},
            {"id": "not-valid!", "title": "壊れたエントリ"},
            {"id": VIDEO_ID_2, "title": "2本目", "uploader": "別ch",
             "uploader_id": CHANNEL_ID_2, "duration": 61},
        ]
    }
    channel = {
        "title": "テストチャンネル - Videos",
        "channel": "テストチャンネル",
        "entries": [
            {"id": VIDEO_ID, "title": "チャンネルの動画",
             "channel": "テストチャンネル", "channel_id": CHANNEL_ID,
             "duration": 90, "view_count": 42},
        ],
    }
    watch = {
        "id": VIDEO_ID,
        "title": EVIL_TITLE,
        "channel": "テストch",
        "channel_id": CHANNEL_ID,
        "view_count": 1234567,
        "upload_date": "20260101",
        "duration": 212,
        "description": "説明 <b>太字ではない</b> & そのまま表示",
        "formats": [
            {"format_id": "18", "url": stream_url, "ext": "mp4",
             "height": 360, "vcodec": "avc1", "acodec": "mp4a", "tbr": 600},
            {"format_id": "22", "url": stream_url, "ext": "mp4",
             "height": 720, "vcodec": "avc1", "acodec": "mp4a", "tbr": 2000},
            {"format_id": "137", "url": stream_url, "ext": "mp4",
             "height": 1080, "vcodec": "avc1", "acodec": "none"},
            {"format_id": "140", "url": stream_url, "ext": "m4a",
             "vcodec": "none", "acodec": "mp4a"},
            {"format_id": "999", "url": "https://evil.example.com/x.mp4",
             "ext": "mp4", "height": 360, "vcodec": "avc1",
             "acodec": "mp4a"},
        ],
    }
    script = f"""#!/usr/bin/env python3
import json, sys
args = sys.argv[1:]
if any(a.startswith("ytsearch") for a in args):
    print(json.dumps({search!r}))
elif any("/channel/" in a for a in args):
    print(json.dumps({channel!r}))
else:
    print(json.dumps({watch!r}))
"""
    path = os.path.join(directory, "fake-yt-dlp")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(script)
    os.chmod(path, 0o755)
    return path


class StubUpstream(BaseHTTPRequestHandler):
    """Tiny googlevideo stand-in with Range support; records requests."""
    body = b"0123456789abcdef"
    seen_ranges = []

    def log_message(self, *args):
        pass

    def do_GET(self):
        range_header = self.headers.get("Range")
        type(self).seen_ranges.append(range_header)
        data = self.body
        status = 200
        extra = []
        if range_header and range_header.startswith("bytes="):
            start_s, _, end_s = range_header[6:].partition("-")
            start = int(start_s or 0)
            end = int(end_s) if end_s else len(data) - 1
            end = min(end, len(data) - 1)
            extra.append(("Content-Range",
                          f"bytes {start}-{end}/{len(data)}"))
            data = data[start:end + 1]
            status = 206
        self.send_response(status)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Accept-Ranges", "bytes")
        for name, value in extra:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)


class UnitTests(unittest.TestCase):
    def test_video_id_validation(self):
        self.assertTrue(svidious.is_valid_video_id(VIDEO_ID))
        for bad in ["", "short", "waytoolongvideoid", "abc def1234",
                    "../../etc/p", None, 123]:
            self.assertFalse(svidious.is_valid_video_id(bad), bad)

    def test_channel_id_validation(self):
        self.assertTrue(svidious.is_valid_channel_id(CHANNEL_ID))
        for bad in ["", "@handle", "UCshort", "XX" + "a" * 22, None]:
            self.assertFalse(svidious.is_valid_channel_id(bad), bad)

    def test_format_selection_progressive_and_max_height(self):
        formats = [
            {"format_id": "18", "url": "https://x/18", "ext": "mp4",
             "height": 360, "vcodec": "avc1", "acodec": "mp4a", "tbr": 600},
            {"format_id": "22", "url": "https://x/22", "ext": "mp4",
             "height": 720, "vcodec": "avc1", "acodec": "mp4a", "tbr": 2000},
            {"format_id": "37", "url": "https://x/37", "ext": "mp4",
             "height": 1080, "vcodec": "avc1", "acodec": "mp4a"},
            {"format_id": "137", "url": "https://x/137", "ext": "mp4",
             "height": 720, "vcodec": "avc1", "acodec": "none"},
            {"format_id": "140", "url": "https://x/140", "ext": "m4a",
             "vcodec": "none", "acodec": "mp4a"},
            {"format_id": "hls", "url": "https://x/hls.m3u8", "ext": "mp4",
             "height": 720, "vcodec": "avc1", "acodec": "mp4a",
             "protocol": "m3u8_native"},
        ]
        picked = svidious.select_progressive_formats(formats, 720)
        self.assertEqual([f["format_id"] for f in picked], ["22", "18"])
        picked_360 = svidious.select_progressive_formats(formats, 360)
        self.assertEqual([f["format_id"] for f in picked_360], ["18"])

    def test_search_parsing_filters_invalid(self):
        data = {"entries": [
            {"id": VIDEO_ID, "title": "ok", "channel": "ch",
             "channel_id": CHANNEL_ID},
            {"id": "bad", "title": "ng"},
            "garbage",
        ]}
        entries = svidious.parse_entries(data)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["channel_id"], CHANNEL_ID)

    def test_watch_metadata_parsing(self):
        info = svidious.parse_watch_metadata({
            "id": VIDEO_ID, "title": "t", "channel": "ch",
            "channel_id": CHANNEL_ID, "upload_date": "20261215",
            "formats": [{"format_id": "18", "url": "https://x/18",
                         "ext": "mp4", "height": 360,
                         "vcodec": "avc1", "acodec": "mp4a"}],
        }, VIDEO_ID, 720)
        self.assertEqual(info["date"], "2026/12/15")
        self.assertEqual(info["formats"][0]["format_id"], "18")
        self.assertIn("18", info["all_formats"])

    def test_html_escaping(self):
        page = svidious.layout(EVIL_TITLE, svidious.video_card({
            "id": VIDEO_ID, "title": EVIL_TITLE, "channel": "<ch>",
            "channel_id": CHANNEL_ID, "duration": 1,
            "view_count": 1, "date": "", "is_live": False}))
        self.assertNotIn("<script>alert", page)
        self.assertIn("&lt;script&gt;", page)

    def test_subscription_cookie_round_trip(self):
        encoded = svidious.encode_subscriptions(
            [CHANNEL_ID, "bad-id", CHANNEL_ID, CHANNEL_ID_2])
        self.assertEqual(encoded, f"{CHANNEL_ID},{CHANNEL_ID_2}")
        header = f"other=1; {svidious.COOKIE_NAME}={encoded}; x=y"
        self.assertEqual(svidious.decode_subscriptions(header),
                         [CHANNEL_ID, CHANNEL_ID_2])
        self.assertEqual(svidious.decode_subscriptions(None), [])
        self.assertEqual(
            svidious.decode_subscriptions(
                f"{svidious.COOKIE_NAME}=../../etc," + CHANNEL_ID),
            [CHANNEL_ID])

    def test_rss_parsing(self):
        xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns:yt="http://www.youtube.com/xml/schemas/2015"
      xmlns="http://www.w3.org/2005/Atom">
 <entry>
  <yt:videoId>{VIDEO_ID}</yt:videoId>
  <yt:channelId>{CHANNEL_ID}</yt:channelId>
  <title>新着動画</title>
  <author><name>テストch</name></author>
  <published>2026-12-15T00:00:00+00:00</published>
 </entry>
 <entry><yt:videoId>bad</yt:videoId><title>壊れた</title></entry>
</feed>""".encode("utf-8")
        items = svidious.parse_rss(xml, CHANNEL_ID)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["title"], "新着動画")
        self.assertEqual(items[0]["date"], "2026/12/15")
        with self.assertRaises(ValueError):
            svidious.parse_rss(b"<not xml", CHANNEL_ID)

    def test_stream_url_allowlist(self):
        ok = svidious.is_allowed_stream_url
        self.assertTrue(ok("https://rr1---sn.googlevideo.com/videoplayback?x=1"))
        self.assertTrue(ok("https://www.youtube.com/some"))
        self.assertFalse(ok("https://evil.example.com/x"))
        self.assertFalse(ok("https://googlevideo.com.evil.example.com/x"))
        self.assertFalse(ok("http://rr1.googlevideo.com/x"))
        self.assertFalse(ok("https://user:pass@rr1.googlevideo.com/x"))
        self.assertFalse(ok("file:///etc/passwd"))
        self.assertTrue(ok("http://127.0.0.1:9999/x",
                           frozenset({"127.0.0.1"})))

    def test_cache_bounded_and_expiring(self):
        cache = svidious.TTLCache(ttl=60, max_entries=2)
        cache.set("a", 1)
        cache.set("b", 2)
        cache.set("c", 3)
        self.assertIsNone(cache.get("a"))
        self.assertEqual(cache.get("c"), 3)
        short = svidious.TTLCache(ttl=0.05, max_entries=10)
        short.set("x", 1)
        time.sleep(0.07)
        self.assertIsNone(short.get("x"))

    def test_cloud_env_defaults_and_pot_provider(self):
        env = {
            "RAILWAY_ENVIRONMENT_NAME": "production",
            "PORT": "12345",
            "POT_PROVIDER_URL": "http://127.0.0.1:4416/",
        }
        with patch.dict(os.environ, env, clear=True):
            config = svidious.Config.from_env()
        self.assertEqual(config.host, "0.0.0.0")
        self.assertEqual(config.port, 12345)
        self.assertTrue(config.cookie_secure)
        self.assertTrue(config.direct_thumbnails)
        self.assertEqual(config.max_concurrent_ytdlp, 1)
        self.assertEqual(config.pot_provider_url, "http://127.0.0.1:4416")
        self.assertEqual(
            config.ytdlp_player_clients,
            ["android_vr", "mweb", "web_embedded", "tv"])

    def test_ytdlp_command_is_fail_fast_and_uses_pot_provider(self):
        app = svidious.App(svidious.Config(
            ytdlp_js_runtime="node",
            pot_provider_url="http://127.0.0.1:4416"))
        captured = {}

        class Proc:
            returncode = 0
            stdout = "{}"
            stderr = ""

        def fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["kwargs"] = kwargs
            return Proc()

        with patch.object(svidious.subprocess, "run", fake_run):
            self.assertEqual(app.run_ytdlp(
                ["https://www.youtube.com/watch?v=" + VIDEO_ID],
                youtube_args="player_client=mweb;fetch_pot=always"), {})
        cmd = captured["cmd"]
        self.assertIn("--no-cache-dir", cmd)
        self.assertEqual(cmd[cmd.index("--retries") + 1], "1")
        self.assertEqual(cmd[cmd.index("--extractor-retries") + 1], "1")
        self.assertIn("node", cmd)
        self.assertTrue(any(
            arg.startswith("youtubepot-bgutilhttp:base_url=")
            for arg in cmd))
        self.assertTrue(any("fetch_pot=always" in arg for arg in cmd))
        self.assertNotIn("--no-warnings", cmd)

    def test_search_single_flight_and_thumbnail_cache(self):
        app = svidious.App(svidious.Config())
        calls = []
        calls_lock = threading.Lock()

        def fake_run(args, **kwargs):
            with calls_lock:
                calls.append(args)
            time.sleep(0.05)
            return {"entries": [{
                "id": VIDEO_ID, "title": "t", "channel_id": CHANNEL_ID}]}

        app.run_ytdlp = fake_run
        results = []
        threads = [threading.Thread(
            target=lambda: results.append(app.search("same")))
            for _ in range(5)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(results), 5)

        thumb_calls = []
        app.thumbnail_fetcher = lambda vid: (
            thumb_calls.append(vid) or (b"jpeg", "image/jpeg"))
        self.assertEqual(app.thumbnail(VIDEO_ID), (b"jpeg", "image/jpeg"))
        self.assertEqual(app.thumbnail(VIDEO_ID), (b"jpeg", "image/jpeg"))
        self.assertEqual(thumb_calls, [VIDEO_ID])

    def test_home_feed_fetches_rss_in_parallel(self):
        app = svidious.App(svidious.Config())
        active = 0
        max_active = 0
        lock = threading.Lock()

        def fetcher(channel_id):
            nonlocal active, max_active
            with lock:
                active += 1
                max_active = max(max_active, active)
            time.sleep(0.05)
            with lock:
                active -= 1
            return []

        app.rss_fetcher = fetcher
        videos, failed = app.home_feed([CHANNEL_ID, CHANNEL_ID_2])
        self.assertEqual((videos, failed), ([], 0))
        self.assertEqual(max_active, 2)

    def test_missing_ytdlp_friendly_error(self):
        app = svidious.App(svidious.Config(
            ytdlp_bin="/nonexistent/yt-dlp-xyz"))
        with self.assertRaises(svidious.AppError) as ctx:
            app.search("test")
        self.assertEqual(ctx.exception.status, 503)
        self.assertIn("yt-dlp", ctx.exception.title)


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        StubUpstream.seen_ranges = []
        self.stub = ThreadingHTTPServer(("127.0.0.1", 0), StubUpstream)
        threading.Thread(target=self.stub.serve_forever, daemon=True).start()
        stub_port = self.stub.server_address[1]
        self.tmp = tempfile.TemporaryDirectory()
        fake = write_fake_ytdlp(
            self.tmp.name, f"http://127.0.0.1:{stub_port}/videoplayback")
        config = svidious.Config(
            host="127.0.0.1", port=0, ytdlp_bin=fake,
            extra_allowed_stream_hosts=frozenset({"127.0.0.1"}))
        self.app = svidious.App(config)
        self.server = svidious.make_server(config, self.app)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.port = self.server.server_address[1]

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.stub.shutdown()
        self.stub.server_close()
        self.tmp.cleanup()

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request(method, path, body=body, headers=headers or {})
        response = conn.getresponse()
        data = response.read()
        result = (response.status, dict(response.getheaders()), data)
        conn.close()
        return result

    def test_healthz_and_home(self):
        status, _, body = self.request("GET", "/healthz")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"status": "ok"})
        status, headers, body = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("Svidious", body.decode())
        self.assertIn("Content-Security-Policy", headers)

    def test_search_page_escapes_and_lists(self):
        status, _, body = self.request("GET", "/search?q=test")
        text = body.decode()
        self.assertEqual(status, 200)
        self.assertIn("&lt;script&gt;", text)
        self.assertNotIn("<script>alert", text)
        self.assertIn(f"/watch?v={VIDEO_ID}", text)
        self.assertIn("2本目", text)

    def test_watch_page_player_and_qualities(self):
        status, _, body = self.request("GET", f"/watch?v={VIDEO_ID}")
        text = body.decode()
        self.assertEqual(status, 200)
        self.assertIn("<video controls", text)
        self.assertIn(f"/stream?v={VIDEO_ID}&amp;format=22", text)
        self.assertIn("720p", text)
        self.assertIn("DASH", text)
        self.assertIn("&lt;b&gt;太字ではない&lt;/b&gt;", text)
        self.assertIn("チャンネル登録", text)

    def test_channel_page(self):
        status, _, body = self.request("GET", f"/channel?id={CHANNEL_ID}")
        text = body.decode()
        self.assertEqual(status, 200)
        self.assertIn("テストチャンネル", text)
        self.assertIn("チャンネルの動画", text)

    def test_subscribe_unsubscribe_cookie_flow(self):
        status, headers, _ = self.request(
            "POST", "/subscribe", body=f"channel_id={CHANNEL_ID}",
            headers={"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(status, 303)
        cookie = headers.get("Set-Cookie", "")
        self.assertIn(CHANNEL_ID, cookie)
        self.assertIn("SameSite=Lax", cookie)
        cookie_pair = cookie.split(";")[0]

        # Channel page now offers unsubscribe.
        status, _, body = self.request(
            "GET", f"/channel?id={CHANNEL_ID}",
            headers={"Cookie": cookie_pair})
        self.assertIn("登録解除", body.decode())

        # Home feed comes from (stubbed) RSS.
        self.app.rss_fetcher = lambda cid: [{
            "id": VIDEO_ID, "title": "RSSの新着", "channel": "テストch",
            "channel_id": cid, "duration": None, "view_count": None,
            "date": "2026/12/15", "timestamp": 1.0, "is_live": False}]
        status, _, body = self.request(
            "GET", "/", headers={"Cookie": cookie_pair})
        self.assertEqual(status, 200)
        self.assertIn("RSSの新着", body.decode())

        # Unsubscribe clears it again.
        status, headers, _ = self.request(
            "POST", "/unsubscribe", body=f"channel_id={CHANNEL_ID}",
            headers={"Content-Type": "application/x-www-form-urlencoded",
                     "Cookie": cookie_pair})
        self.assertEqual(status, 303)
        self.assertNotIn(CHANNEL_ID, headers.get("Set-Cookie", ""))

    def test_stream_range_forwarding(self):
        status, headers, body = self.request(
            "GET", f"/stream?v={VIDEO_ID}&format=22",
            headers={"Range": "bytes=2-5"})
        self.assertEqual(status, 206)
        self.assertEqual(body, b"2345")
        self.assertEqual(headers.get("Content-Range"), "bytes 2-5/16")
        self.assertIn("bytes=2-5", StubUpstream.seen_ranges)

    def test_stream_rejects_arbitrary_urls(self):
        # Format whose metadata URL is on a non-allowlisted host: 403.
        status, _, _ = self.request(
            "GET", f"/stream?v={VIDEO_ID}&format=999")
        self.assertEqual(status, 403)
        # Client-supplied url param is ignored; unknown format: 404.
        status, _, _ = self.request(
            "GET",
            f"/stream?v={VIDEO_ID}&format=nope"
            "&url=https://evil.example.com/x.mp4")
        self.assertEqual(status, 404)
        # Even with a valid format, the url param cannot redirect us.
        status, _, body = self.request(
            "GET",
            f"/stream?v={VIDEO_ID}&format=18"
            "&url=https://evil.example.com/x.mp4")
        self.assertEqual(status, 200)
        self.assertEqual(body, StubUpstream.body)

    def test_direct_thumbnails_and_gzip(self):
        self.app.config.direct_thumbnails = True
        status, headers, body = self.request(
            "GET", "/search?q=test",
            headers={"Accept-Encoding": "gzip"})
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Encoding"), "gzip")
        self.assertIn("https://i.ytimg.com", headers.get("Content-Security-Policy", ""))
        text = gzip.decompress(body).decode()
        self.assertIn(f"https://i.ytimg.com/vi/{VIDEO_ID}/hqdefault.jpg", text)
        self.assertNotIn(f"/thumb?v={VIDEO_ID}", text)

    def test_thumb_and_invalid_ids(self):
        self.app.thumbnail_fetcher = lambda vid: (b"\xff\xd8jpeg",
                                                  "image/jpeg")
        status, headers, body = self.request("GET", f"/thumb?v={VIDEO_ID}")
        self.assertEqual(status, 200)
        self.assertEqual(body, b"\xff\xd8jpeg")
        self.assertIn("max-age=86400", headers.get("Cache-Control", ""))
        for path in ["/thumb?v=bad", "/watch?v=../../etc",
                     "/channel?id=@handle",
                     f"/stream?v={VIDEO_ID}&format=../x"]:
            status, _, _ = self.request("GET", path)
            self.assertEqual(status, 400, path)
        status, _, _ = self.request("GET", "/no-such-page")
        self.assertEqual(status, 404)


class PlayerClientFallbackTests(unittest.TestCase):
    """Watch extraction falls back across player clients (Render/403)."""

    def _app_with(self, behavior):
        app = svidious.App(svidious.Config(
            ytdlp_player_clients=["tv", "ios"]))
        calls = []

        def fake_run(args, extra_args=None, timeout=None, youtube_args=""):
            match = re.search(r"player_client=([^;]+)", youtube_args)
            client = match.group(1) if match else "default"
            if client == "default":
                client = None
            calls.append(client)
            return behavior(client)

        app.run_ytdlp = fake_run
        return app, calls

    def _meta(self, formats):
        return {"id": VIDEO_ID, "title": "t", "formats": formats}

    def _playable(self):
        return [{"format_id": "18", "url": "https://x.googlevideo.com/v",
                 "ext": "mp4", "height": 360,
                 "vcodec": "avc1", "acodec": "mp4a", "protocol": "https"}]

    def test_fast_client_first_and_default_last(self):
        def behavior(client):
            if client == "tv":
                raise svidious.AppError(
                    502, "blocked", "403", kind="blocked")
            return self._meta(self._playable())

        app, calls = self._app_with(behavior)
        info = app.watch(VIDEO_ID)
        self.assertEqual(calls, ["tv", "ios"])
        self.assertEqual(info["formats"][0]["format_id"], "18")
        # The winner is preferred for the next video, so the blocked
        # first client is not retried before it.
        app.watch(VIDEO_ID_2)
        self.assertEqual(calls, ["tv", "ios", "ios"])

    def test_falls_back_when_no_playable_format(self):
        dash_only = [{"format_id": "137", "url": "https://x.googlevideo.com/v",
                      "ext": "mp4", "height": 1080,
                      "vcodec": "avc1", "acodec": "none",
                      "protocol": "https"}]

        def behavior(client):
            return self._meta(
                dash_only if client is not None else self._playable())

        app, calls = self._app_with(behavior)
        info = app.watch(VIDEO_ID)
        self.assertEqual(calls, ["tv", "ios", None])
        self.assertTrue(info["formats"])

    def test_all_blocked_reports_tried_clients_and_negative_cache(self):
        def behavior(client):
            raise svidious.AppError(
                502, "blocked", "403", kind="blocked")

        app, calls = self._app_with(behavior)
        with self.assertRaises(svidious.AppError) as ctx:
            app.watch(VIDEO_ID)
        self.assertIn("player_client: tv, ios, default",
                      ctx.exception.message)
        self.assertEqual(ctx.exception.retry_path,
                         f"/watch?v={VIDEO_ID}&refresh=1")
        self.assertEqual(calls, ["tv", "ios", None])
        # A reload within the negative-cache TTL must not repeat the
        # whole multi-client failure; explicit refresh bypasses it.
        with self.assertRaises(svidious.AppError):
            app.watch(VIDEO_ID)
        self.assertEqual(calls, ["tv", "ios", None])
        with self.assertRaises(svidious.AppError):
            app.watch(VIDEO_ID, refresh=True)
        self.assertEqual(calls, ["tv", "ios", None, "tv", "ios", None])



class EmbedFallbackTests(unittest.TestCase):
    """Official-embed fallback when extraction is blocked."""

    def _serve(self, embed_fallback, watch):
        config = svidious.Config(host="127.0.0.1", port=0,
                                 embed_fallback=embed_fallback)
        app = svidious.App(config)
        app.watch = watch
        server = svidious.make_server(config, app)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server.server_address[1]

    def _get(self, port, path):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.request("GET", path)
        response = conn.getresponse()
        result = (response.status, dict(response.getheaders()),
                  response.read().decode())
        conn.close()
        return result

    @staticmethod
    def _blocked(video_id, **kwargs):
        raise svidious.AppError(502, "動画情報を取得できませんでした",
                                "403 (試した player_client: android_vr, mweb)")

    def test_blocked_extraction_falls_back_to_embed(self):
        port = self._serve(True, self._blocked)
        status, headers, text = self._get(port, f"/watch?v={VIDEO_ID}")
        self.assertEqual(status, 200)
        self.assertIn(
            f"https://www.youtube-nocookie.com/embed/{VIDEO_ID}", text)
        self.assertIn('referrerpolicy="strict-origin-when-cross-origin"',
                      text)
        self.assertIn("frame-src https://www.youtube-nocookie.com",
                      headers.get("Content-Security-Policy", ""))

    def test_embed_can_be_disabled(self):
        port = self._serve(False, self._blocked)
        status, headers, text = self._get(port, f"/watch?v={VIDEO_ID}")
        self.assertEqual(status, 502)
        self.assertNotIn("youtube-nocookie", text)
        self.assertIn("frame-src 'none'",
                      headers.get("Content-Security-Policy", ""))

    def test_embed_fallback_is_on_by_default(self):
        # A cloud redeploy must play again with no manual env-var step.
        with patch.dict(os.environ, {}, clear=True):
            self.assertTrue(svidious.Config.from_env().embed_fallback)
        with patch.dict(os.environ, {"EMBED_FALLBACK": "0"}, clear=True):
            self.assertFalse(svidious.Config.from_env().embed_fallback)

    def test_not_found_does_not_fall_back(self):
        def missing(video_id, **kwargs):
            raise svidious.AppError(404, "動画が見つかりません", "")

        port = self._serve(True, missing)
        status, _, text = self._get(port, f"/watch?v={VIDEO_ID}")
        self.assertEqual(status, 404)
        self.assertNotIn("youtube-nocookie", text)

    def test_no_progressive_format_falls_back_to_embed(self):
        def dash_only(video_id, **kwargs):
            return {"id": video_id, "title": "t", "channel": "",
                    "channel_id": "", "view_count": None, "date": "",
                    "duration": None, "description": "", "formats": [],
                    "all_formats": {}}

        port = self._serve(True, dash_only)
        status, _, text = self._get(port, f"/watch?v={VIDEO_ID}")
        self.assertEqual(status, 200)
        self.assertIn("youtube-nocookie.com/embed/", text)


if __name__ == "__main__":
    unittest.main()

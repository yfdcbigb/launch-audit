#!/usr/bin/env python3
"""Unit tests for launch_audit.py. Run: python3 -m unittest -v test_launch_audit.py"""
import contextlib
import io
import json
import os
import subprocess
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import launch_audit as la  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "launch_audit.py")

PERFECT_HTML = """<!doctype html><html><head>
<title>Perfect App — ship faster</title>
<meta name="description" content="Perfect App helps indie founders ship landing pages faster with fewer launch bugs.">
<link rel="canonical" href="/">
<meta property="og:title" content="Perfect App">
<meta property="og:description" content="Ship faster.">
<meta property="og:image" content="https://example.com/og.png">
<meta name="twitter:card" content="summary_large_image">
<script type="application/ld+json">{"@context":"https://schema.org","@type":"SoftwareApplication","name":"Perfect App"}</script>
</head><body><h1>Perfect App</h1><video src="/demo.mp4" controls></video></body></html>"""

BROKEN_HTML = """<!doctype html><html><head>
<title>Broken</title>
<meta name="robots" content="noindex, nofollow">
</head><body><div id="root"></div></body></html>"""

ROBOTS_OK = "User-agent: *\nAllow: /\n\nUser-agent: GPTBot\nDisallow: /\n"
ROBOTS_BLOCK = "User-agent: *\nDisallow: /\n"
SITEMAP_OK = '<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><url><loc>https://example.com/</loc></url></urlset>'

# route table per site "mode", selected by Host header prefix is not possible, so use path prefixes.
SITES = {}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        path = self.path
        routes = self.server.routes
        if path in routes:
            status, ctype, body, extra = routes[path]
            data = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)
        else:
            data = b"not found"
            self.send_response(404)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)


def perfect_routes():
    return {
        "/": (200, "text/html; charset=utf-8", PERFECT_HTML, {}),
        "/robots.txt": (200, "text/plain", ROBOTS_OK, {}),
        "/sitemap.xml": (200, "application/xml", SITEMAP_OK, {}),
    }


class ServerCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.httpd.routes = {}
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = "http://127.0.0.1:%d" % cls.httpd.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def set_routes(self, routes):
        self.httpd.routes = routes

    def check(self, result, cid):
        return next(c for c in result["checks"] if c["id"] == cid)


class TestPerfect(ServerCase):
    def test_perfect_site_scores_100(self):
        self.set_routes(perfect_routes())
        r = la.audit(self.base + "/")
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["score"], 100, [(c["id"], c["points"], c["detail"]) for c in r["checks"]])
        self.assertEqual(len(r["checks"]), 7)
        self.assertTrue(all(c["status"] == "pass" for c in r["checks"]))
        self.assertTrue(all(c["fixes"] == [] for c in r["checks"]))
        self.assertEqual(r["grade"], "Launch-ready")

    def test_scheme_optional(self):
        self.set_routes(perfect_routes())
        r = la.audit(self.base.replace("http://", "http://") + "/")
        self.assertTrue(r["ok"])
        self.assertEqual(la.normalize_url("example.com"), "https://example.com/")


class TestBroken(ServerCase):
    def test_broken_site_flags_all_seven(self):
        self.set_routes({"/": (200, "text/html", BROKEN_HTML, {"X-Robots-Tag": "noindex"})})
        r = la.audit(self.base + "/")
        self.assertTrue(r["ok"])
        for cid in ("indexable", "robots_txt", "sitemap", "canonical", "social_cards", "structured_data", "product_video"):
            c = self.check(r, cid)
            self.assertNotEqual(c["status"], "pass", cid)
            self.assertTrue(c["fixes"], cid)
        self.assertEqual(self.check(r, "indexable")["points"], 0)
        self.assertLess(r["score"], 40)
        self.assertEqual(r["grade"], "Leaking the launch")

    def test_x_robots_header_only(self):
        routes = perfect_routes()
        routes["/"] = (200, "text/html", PERFECT_HTML, {"X-Robots-Tag": "googlebot: noindex"})
        self.set_routes(routes)
        r = la.audit(self.base + "/")
        self.assertEqual(self.check(r, "indexable")["status"], "fail")
        self.assertEqual(r["score"], 80)

    def test_meta_googlebot_noindex(self):
        routes = perfect_routes()
        routes["/"] = (200, "text/html", PERFECT_HTML.replace("</head>", '<meta name="googlebot" content="none"></head>'), {})
        self.set_routes(routes)
        r = la.audit(self.base + "/")
        self.assertEqual(self.check(r, "indexable")["status"], "fail")

    def test_robots_star_disallow_root(self):
        routes = perfect_routes()
        routes["/robots.txt"] = (200, "text/plain", ROBOTS_BLOCK, {})
        self.set_routes(routes)
        r = la.audit(self.base + "/")
        self.assertEqual(self.check(r, "robots_txt")["status"], "fail")
        self.assertEqual(r["score"], 85)

    def test_robots_403(self):
        routes = perfect_routes()
        routes["/robots.txt"] = (403, "text/plain", "forbidden", {})
        self.set_routes(routes)
        r = la.audit(self.base + "/")
        c = self.check(r, "robots_txt")
        self.assertEqual(c["status"], "warn")
        self.assertIn("403", c["detail"])

    def test_robots_html_soft_404(self):
        routes = perfect_routes()
        routes["/robots.txt"] = (200, "text/html", "<!doctype html><html><body>App</body></html>", {})
        self.set_routes(routes)
        r = la.audit(self.base + "/")
        self.assertEqual(self.check(r, "robots_txt")["status"], "warn")

    def test_sitemap_soft_404(self):
        routes = perfect_routes()
        routes["/sitemap.xml"] = (200, "text/html", "<!doctype html><html><body>Not found</body></html>", {})
        self.set_routes(routes)
        r = la.audit(self.base + "/")
        c = self.check(r, "sitemap")
        self.assertEqual(c["status"], "fail")
        self.assertIn("soft 404", c["detail"])

    def test_sitemap_from_robots_directive(self):
        routes = perfect_routes()
        del routes["/sitemap.xml"]
        routes["/robots.txt"] = (200, "text/plain", "User-agent: *\nAllow: /\nSitemap: /sitemap-index.xml\n", {})
        routes["/sitemap-index.xml"] = (200, "application/xml", '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"></sitemapindex>', {})
        self.set_routes(routes)
        r = la.audit(self.base + "/")
        c = self.check(r, "sitemap")
        self.assertEqual(c["status"], "pass")
        self.assertIn("sitemap-index.xml", c["url"])

    def test_missing_og_image_fails_social(self):
        routes = perfect_routes()
        routes["/"] = (200, "text/html", PERFECT_HTML.replace('<meta property="og:image" content="https://example.com/og.png">', ""), {})
        self.set_routes(routes)
        r = la.audit(self.base + "/")
        c = self.check(r, "social_cards")
        self.assertEqual(c["status"], "fail")
        self.assertEqual(c["missing"], ["og:image"])
        self.assertIn("og:image", c["fixes"][0])

    def test_invalid_jsonld_warns(self):
        routes = perfect_routes()
        routes["/"] = (200, "text/html", PERFECT_HTML.replace('"name":"Perfect App"}', '"name":"Perfect App",}'), {})
        self.set_routes(routes)
        r = la.audit(self.base + "/")
        c = self.check(r, "structured_data")
        self.assertEqual(c["status"], "warn")
        self.assertEqual(c["invalid"], 1)

    def test_jsonld_graph_types(self):
        routes = perfect_routes()
        routes["/"] = (200, "text/html", PERFECT_HTML.replace('{"@context":"https://schema.org","@type":"SoftwareApplication","name":"Perfect App"}', '{"@context":"https://schema.org","@graph":[{"@type":"Organization"},{"@type":"WebSite"}]}'), {})
        self.set_routes(routes)
        r = la.audit(self.base + "/")
        c = self.check(r, "structured_data")
        self.assertEqual(c["status"], "pass")
        self.assertEqual(sorted(c["types"]), ["Organization", "WebSite"])

    def test_youtube_iframe_counts_as_video(self):
        routes = perfect_routes()
        routes["/"] = (200, "text/html", PERFECT_HTML.replace('<video src="/demo.mp4" controls></video>', '<iframe src="https://www.youtube.com/embed/abc123"></iframe>'), {})
        self.set_routes(routes)
        r = la.audit(self.base + "/")
        c = self.check(r, "product_video")
        self.assertEqual(c["status"], "pass")
        self.assertEqual(c["found"], ["YouTube embed"])

    def test_unreachable_host(self):
        r = la.audit("http://127.0.0.1:9/", timeout=2)
        self.assertFalse(r["ok"])
        self.assertIn("error", r)

    def test_bad_scheme(self):
        r = la.audit("ftp://example.com/")
        self.assertFalse(r["ok"])


class TestRobotsParsing(unittest.TestCase):
    def test_star_group_only(self):
        p = la.parse_robots("User-agent: GPTBot\nDisallow: /\n\nUser-agent: *\nDisallow: /admin\n")
        self.assertFalse(p["star_blocks_root"])
        self.assertEqual(p["agents_blocked_individually"], ["gptbot"])

    def test_star_blocked(self):
        self.assertTrue(la.parse_robots("User-agent: *\nDisallow: /\n")["star_blocks_root"])

    def test_allow_overrides_disallow(self):
        self.assertFalse(la.parse_robots("User-agent: *\nDisallow: /\nAllow: /\n")["star_blocks_root"])

    def test_empty_disallow_allows(self):
        self.assertFalse(la.parse_robots("User-agent: *\nDisallow:\n")["star_blocks_root"])

    def test_grouped_agents_and_comments(self):
        p = la.parse_robots("# comment\nUser-agent: bingbot\nUser-agent: *\nDisallow: / # all\nSitemap: https://x.test/sitemap.xml\n")
        self.assertTrue(p["star_blocks_root"])
        self.assertEqual(p["sitemaps"], ["https://x.test/sitemap.xml"])

    def test_bom(self):
        self.assertTrue(la.parse_robots("\ufeffUser-agent: *\nDisallow: /\n")["star_blocks_root"])


class TestCli(ServerCase):
    def run_cli(self, *args):
        return subprocess.run([sys.executable, SCRIPT, *args], capture_output=True, text=True, timeout=60)

    def test_json_output(self):
        self.set_routes(perfect_routes())
        p = self.run_cli(self.base + "/", "--json")
        self.assertEqual(p.returncode, 0, p.stderr)
        data = json.loads(p.stdout)
        self.assertEqual(data["score"], 100)
        self.assertEqual([c["id"] for c in data["checks"]],
                         ["indexable", "robots_txt", "sitemap", "canonical", "social_cards", "structured_data", "product_video"])

    def test_fail_below_exit_code(self):
        self.set_routes({"/": (200, "text/html", BROKEN_HTML, {})})
        p = self.run_cli(self.base + "/", "--fail-below", "80", "--no-color")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("Copy-paste fixes", p.stdout)
        p2 = self.run_cli(self.base + "/", "--fail-below", "0", "--no-color")
        self.assertEqual(p2.returncode, 0)

    def test_fetch_error_exit_2(self):
        p = self.run_cli("http://127.0.0.1:9/", "--timeout", "2", "--json")
        self.assertEqual(p.returncode, 2)
        self.assertFalse(json.loads(p.stdout)["ok"])

    def test_multiple_urls_json_list(self):
        self.set_routes(perfect_routes())
        p = self.run_cli(self.base + "/", self.base + "/", "--json")
        self.assertEqual(p.returncode, 0)
        self.assertEqual(len(json.loads(p.stdout)), 2)

    def test_version(self):
        p = self.run_cli("--version")
        self.assertEqual(p.returncode, 0)
        self.assertIn(la.__version__, p.stdout)



# --------------------------------------------------------------------------- Round 24: hosted players, interactive demos, modal triggers

def _videos(html):
    return la.parse_html(html).videos


class VideoDetectionR24(unittest.TestCase):
    def test_mux_player_element_inline(self):
        v = _videos('<body><mux-player playback-id="abc123" stream-type="on-demand"></mux-player></body>')
        self.assertIn("Mux player (inline)", v)

    def test_mux_stream_and_image_hosts(self):
        self.assertIn("Mux player (inline)", _videos('<video><source src="https://stream.mux.com/abc123.m3u8"></video>'))
        self.assertTrue(any(x.startswith("Mux player") for x in _videos('<img src="https://image.mux.com/abc123/thumbnail.jpg">')))
        self.assertTrue(any(x.startswith("Mux player") for x in _videos('<a href="https://www.mux.com/video/abc123">Demo</a>')))

    def test_systemspal_style_mux_dialog_is_modal(self):
        html = ('<button class="btn" type="button" data-demo-open>Watch Demo</button>'
                '<dialog class="demo-dialog" id="demo-dialog" aria-label="Demo video"><div class="demo-frame"></div></dialog>'
                "<script>(function(){var d=document.getElementById('demo-dialog');var f=d.querySelector('.demo-frame'),"
                "src='https://player.mux.com/tEzsWnh49devl401Ke6R9O201Wi9vKLNWt6nae84ezHZ8?autoplay=true';"
                "document.querySelectorAll('[data-demo-open]').forEach(function(b){b.addEventListener('click',function(){"
                "f.innerHTML='<iframe src=\"'+src+'\"></iframe>';});});})();</script>")
        v = _videos(html)
        self.assertIn("Mux player (modal / click-to-play)", v)
        self.assertIn('"Watch Demo" button/link trigger (modal / click-to-play)', v)

    def test_wistia_embed(self):
        v = _videos('<div class="wistia_embed wistia_async_abc123">&nbsp;</div><script src="https://fast.wistia.com/embed/medias/abc123.jsonp"></script>')
        self.assertTrue(any(x.startswith("Wistia embed") for x in v), v)
        v2 = _videos('<script src="https://fast.wistia.net/assets/external/E-v1.js"></script><div class="wistia_embed wistia_async_zz"></div>')
        self.assertTrue(any(x.startswith("Wistia") for x in v2), v2)

    def test_cloudflare_stream(self):
        self.assertIn("Cloudflare Stream embed (inline)", _videos('<iframe src="https://customer-abc.cloudflarestream.com/xyz/iframe"></iframe>'))
        self.assertIn("Cloudflare Stream embed (inline)", _videos('<iframe src="https://iframe.videodelivery.net/xyz"></iframe>'))

    def test_vidyard_arcade_supademo_storylane(self):
        self.assertIn("Vidyard embed (inline)", _videos('<iframe src="https://play.vidyard.com/abc.html"></iframe>'))
        self.assertIn("Arcade interactive demo (inline)", _videos('<iframe src="https://demo.arcade.software/abc?embed"></iframe>'))
        self.assertIn("Supademo interactive demo (inline)", _videos('<iframe src="https://app.supademo.com/embed/abc"></iframe>'))
        self.assertIn("Storylane interactive demo (inline)", _videos('<iframe src="https://app.storylane.io/demo/abc"></iframe>'))

    def test_watch_demo_link_trigger_without_modal(self):
        v = _videos('<a class="btn" href="/demo">Watch the demo</a>')
        self.assertEqual(v, ['"Watch the demo" button/link trigger (click-to-play)'])

    def test_watch_video_button_with_nested_icon_and_modal(self):
        v = _videos('<button type="button" aria-haspopup="dialog"><svg><path d="M0 0"/></svg> Watch Video</button><div class="video-modal" hidden></div>')
        self.assertEqual(v, ['"Watch Video" button/link trigger (modal / click-to-play)'])

    def test_watch_demo_text_outside_clickable_is_ignored(self):
        self.assertEqual(_videos('<p>Watch demo videos from our customers below.</p><script>var t="Watch Demo";</script>'), [])

    def test_plain_page_and_youtube_channel_link_have_no_video(self):
        self.assertEqual(_videos('<a href="https://www.youtube.com/@somebrand">YouTube</a><dialog class="project-dialog"></dialog><button data-demo-mode="chat">Live chat</button>'), [])

    def test_existing_youtube_label_unchanged(self):
        self.assertEqual(_videos('<iframe src="https://www.youtube.com/embed/abc123"></iframe>'), ["YouTube embed"])

class VideoDetectionR24Server(ServerCase):
    def test_mux_modal_demo_passes_product_video(self):
        routes = perfect_routes()
        routes["/"] = (200, "text/html", PERFECT_HTML.replace(
            '<video src="/demo.mp4" controls></video>',
            '<button type="button" data-demo-open>Watch Demo</button><dialog id="demo-dialog"></dialog>'
            "<script>var src='https://player.mux.com/abc?autoplay=true';</script>"), {})
        self.set_routes(routes)
        r = la.audit(self.base + "/")
        c = self.check(r, "product_video")
        self.assertEqual(c["status"], "pass")
        self.assertEqual(c["points"], 10)
        self.assertIn("Mux player (modal / click-to-play)", c["found"])
        self.assertEqual(r["score"], 100)

    def test_cloudflare_stream_passes_product_video(self):
        routes = perfect_routes()
        routes["/"] = (200, "text/html", PERFECT_HTML.replace(
            '<video src="/demo.mp4" controls></video>',
            '<iframe src="https://customer-x.cloudflarestream.com/abc/iframe"></iframe>'), {})
        self.set_routes(routes)
        c = self.check(la.audit(self.base + "/"), "product_video")
        self.assertEqual(c["status"], "pass")
        self.assertEqual(c["found"], ["Cloudflare Stream embed (inline)"])

    def test_wistia_passes_product_video(self):
        routes = perfect_routes()
        routes["/"] = (200, "text/html", PERFECT_HTML.replace(
            '<video src="/demo.mp4" controls></video>',
            '<div class="wistia_embed wistia_async_abc123"></div>'), {})
        self.set_routes(routes)
        c = self.check(la.audit(self.base + "/"), "product_video")
        self.assertEqual(c["status"], "pass")


if __name__ == "__main__":
    unittest.main()

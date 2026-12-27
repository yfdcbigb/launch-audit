#!/usr/bin/env python3
"""launch-audit: check a landing page for the 7 launch killers, from the terminal or CI.

Zero dependencies, Python 3.8+.

Checks (100 points total):
  1. indexable        (20)  no accidental noindex in meta robots / googlebot or X-Robots-Tag
  2. robots_txt       (15)  /robots.txt reachable and User-agent: * not disallowed from /
  3. sitemap          (15)  /sitemap.xml (or a Sitemap: URL from robots.txt) is a real XML sitemap
  4. canonical        (10)  <link rel="canonical">
  5. social_cards     (20)  og:title, og:description, og:image, twitter:card
  6. structured_data  (10)  JSON-LD (<script type="application/ld+json">)
  7. product_video    (10)  <video>, YouTube / Vimeo / Loom / Wistia / Mux / Cloudflare Stream /
                            Vidyard embed, Arcade / Supademo / Storylane demo, or a "Watch Demo" trigger

Usage:
  launch-audit https://example.com
  launch-audit example.com --json
  launch-audit https://example.com --fail-below 80
"""
from __future__ import annotations

import argparse
import concurrent.futures
import gzip
import json
import os
import re
import socket
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from html.parser import HTMLParser

__version__ = "0.1.0"

USER_AGENT = "Mozilla/5.0 (compatible; launch-audit/%s; +https://launchboost-48h.dafen5285.workers.dev/audit)" % __version__
MAX_HTML = 3 * 1024 * 1024
MAX_SMALL = 512 * 1024

BROWSER_AUDIT = "https://launchboost-48h.dafen5285.workers.dev/audit"
SERVICE_HOME = "https://launchboost-48h.dafen5285.workers.dev/"


# --------------------------------------------------------------------------- fetch

class _Redirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _decode(raw: bytes, headers) -> str:
    enc = (headers.get("Content-Encoding") or "").lower()
    try:
        if "gzip" in enc:
            raw = gzip.decompress(raw)
        elif "deflate" in enc:
            try:
                raw = zlib.decompress(raw)
            except zlib.error:
                raw = zlib.decompress(raw, -zlib.MAX_WBITS)
    except Exception:
        pass
    ctype = headers.get("Content-Type") or ""
    m = re.search(r"charset=([\w\-]+)", ctype, re.I)
    charset = m.group(1) if m else None
    if not charset:
        m = re.search(rb"<meta[^>]+charset=[\"']?([\w\-]+)", raw[:4096], re.I)
        if m:
            charset = m.group(1).decode("ascii", "ignore")
    try:
        return raw.decode(charset or "utf-8", "replace")
    except LookupError:
        return raw.decode("utf-8", "replace")


def fetch(url: str, timeout: float, limit: int) -> dict:
    """GET url. Never raises: returns a dict with status/headers/body/error."""
    out = {"url": url, "status": None, "headers": {}, "body": "", "final_url": url, "error": None, "truncated": False}
    req = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,text/plain;q=0.8,*/*;q=0.7",
        "Accept-Encoding": "gzip, deflate",
        "Accept-Language": "en-US,en;q=0.9",
    })
    resp = None
    try:
        resp = urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        resp = e
    except urllib.error.URLError as e:
        reason = getattr(e, "reason", e)
        if isinstance(reason, ssl.SSLError):
            out["error"] = "TLS error: %s" % reason
        elif isinstance(reason, socket.timeout):
            out["error"] = "timed out after %ss" % timeout
        else:
            out["error"] = str(reason)
        return out
    except (socket.timeout, TimeoutError):
        out["error"] = "timed out after %ss" % timeout
        return out
    except Exception as e:  # malformed URL, connection reset, etc.
        out["error"] = "%s: %s" % (type(e).__name__, e)
        return out
    try:
        out["status"] = getattr(resp, "status", None) or getattr(resp, "code", None)
        hdrs = resp.headers
        out["headers"] = {k.lower(): v for k, v in hdrs.items()} if hdrs else {}
        out["final_url"] = resp.geturl() or url
        raw = resp.read(limit + 1)
        if len(raw) > limit:
            raw = raw[:limit]
            out["truncated"] = True
        out["body"] = _decode(raw, hdrs) if hdrs else raw.decode("utf-8", "replace")
    except (socket.timeout, TimeoutError):
        out["error"] = "timed out while reading body"
    except Exception as e:
        out["error"] = "%s: %s" % (type(e).__name__, e)
    finally:
        try:
            resp.close()
        except Exception:
            pass
    return out


def normalize_url(raw: str) -> str:
    raw = (raw or "").strip()
    if not raw:
        raise ValueError("empty URL")
    if not re.match(r"^https?://", raw, re.I):
        if "://" in raw:
            raise ValueError("only http:// and https:// URLs are supported")
        raw = "https://" + raw
    p = urllib.parse.urlsplit(raw)
    if not p.hostname:
        raise ValueError("could not find a hostname in %r" % raw)
    return urllib.parse.urlunsplit((p.scheme.lower(), p.netloc, p.path or "/", p.query, ""))


def looks_like_html(body: str, ctype: str) -> bool:
    if re.search(r"text/html|application/xhtml", ctype or "", re.I):
        return True
    head = (body or "")[:2000]
    return bool(re.match(r"\s*(<!doctype html|<html)", head, re.I) or re.search(r"<html[\s>]", head, re.I))


# --------------------------------------------------------------------------- parse

class HeadParser(HTMLParser):
    """Collects head metadata, JSON-LD blocks and video/embed hints from a page."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title = None
        self._in_title = False
        self.metas = []          # list of (key, content)
        self.canonical = None
        self.jsonld = []
        self._in_jsonld = False
        self._jsonld_buf = []
        self.videos = []
        self.base_href = None

    def handle_starttag(self, tag, attrs):
        a = {}
        for k, v in attrs:
            if k and k.lower() not in a:
                a[k.lower()] = v if v is not None else ""
        if tag == "title" and self.title is None:
            self._in_title = True
            self.title = ""
        elif tag == "base" and a.get("href") and not self.base_href:
            self.base_href = a["href"]
        elif tag == "meta":
            key = (a.get("property") or a.get("name") or a.get("itemprop") or "").strip().lower()
            if key:
                self.metas.append((key, (a.get("content") or "").strip()))
        elif tag == "link":
            rels = (a.get("rel") or "").lower().split()
            if "canonical" in rels and a.get("href") and not self.canonical:
                self.canonical = a["href"].strip()
        elif tag == "script":
            if (a.get("type") or "").strip().lower() == "application/ld+json":
                self._in_jsonld = True
                self._jsonld_buf = []
        elif tag == "video":
            self._add_video("<video> element")
        elif tag == "source":
            if (a.get("type") or "").lower().startswith("video/"):
                self._add_video("<video> element")
        if tag in ("iframe", "embed", "lite-youtube", "lite-vimeo"):
            src = a.get("src") or a.get("data-src") or a.get("videoid") or ""
            if tag == "lite-youtube":
                self._add_video("YouTube embed")
            elif tag == "lite-vimeo":
                self._add_video("Vimeo embed")
            self._check_embed(src)
        if tag in ("a", "div", "button") :
            for key in ("data-video", "data-youtube", "data-loom", "href"):
                v = a.get(key)
                if v and key != "href":
                    self._check_embed(v)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False
        elif tag == "script" and self._in_jsonld:
            self._in_jsonld = False
            self.jsonld.append("".join(self._jsonld_buf))

    def handle_data(self, data):
        if self._in_title:
            self.title = (self.title or "") + data
        if self._in_jsonld:
            self._jsonld_buf.append(data)

    def _add_video(self, label):
        if label not in self.videos:
            self.videos.append(label)

    def _check_embed(self, src):
        s = (src or "").lower()
        if not s:
            return
        if re.search(r"(youtube\.com/(embed|watch|shorts)|youtube-nocookie\.com/embed|youtu\.be/)", s):
            self._add_video("YouTube embed")
        elif re.search(r"(player\.)?vimeo\.com/", s):
            self._add_video("Vimeo embed")
        elif "loom.com/(embed|share)" in s or re.search(r"loom\.com/(embed|share)/", s):
            self._add_video("Loom embed")
        elif re.search(r"wistia\.(com|net)/", s) or "wistia_embed" in s:
            self._add_video("Wistia embed")
        elif re.search(r"\.(mp4|webm|mov)(\?|#|$)", s):
            self._add_video("linked video file")

    def meta(self, key):
        for k, v in self.metas:
            if k == key and v:
                return v
        return None

    def meta_all(self, key):
        return [v for k, v in self.metas if k == key]


# --------------------------------------------------------------------------- video / demo detection (Round 24)
# Hosted players and interactive demos, matched anywhere in the raw HTML (including inline <script>
# strings, because click-to-play dialogs often keep the player URL in JavaScript until the click).
VIDEO_PROVIDERS = [
    ("Mux player", re.compile(r"<mux-player\b|(?:stream|image|player)\.mux\.com/|(?:^|[^a-z0-9.-])(?:www\.)?mux\.com/(?:video|embed)/", re.I)),
    ("Wistia embed", re.compile(r"wistia\.(?:com|net)/|wistia_embed|fast\.wistia", re.I)),
    ("Cloudflare Stream embed", re.compile(r"cloudflarestream\.com/|videodelivery\.net/", re.I)),
    ("Vidyard embed", re.compile(r"vidyard\.com/", re.I)),
    ("Arcade interactive demo", re.compile(r"arcade\.software/", re.I)),
    ("Supademo interactive demo", re.compile(r"supademo\.com/", re.I)),
    ("Storylane interactive demo", re.compile(r"storylane\.io/", re.I)),
]
# Markup that puts a player straight into the page (inline), as opposed to a URL kept in a script.
INLINE_PLAYER_TAG = re.compile(
    r"<(?:video|mux-player|iframe|embed|lite-youtube|lite-vimeo)\b[^>]*>|wistia_embed|class\s*=\s*[\"'][^\"']*wistia_async",
    re.I)
DEMO_TRIGGER_TEXT = re.compile(r"\bwatch\s+(?:the\s+|our\s+|a\s+)?(?:demo|video)\b", re.I)
CLICKABLE_TAG = re.compile(r"<(button|a)\b([^>]*)>(.*?)</\1\s*>|<(input)\b([^>]*\btype\s*=\s*[\"']?(?:button|submit)[^>]*)>", re.I | re.S)
MODAL_MARKUP = re.compile(r"<dialog\b|aria-modal\s*=\s*[\"']?true|\bdata-(?:video-|demo-)?(?:modal|lightbox)\b|\b(?:class|id)\s*=\s*[\"'][^\"']*\b(?:modal|lightbox|video-dialog|demo-dialog)\b", re.I)
SCRIPT_BLOCK = re.compile(r"<script\b[^>]*>.*?</script\s*>", re.I | re.S)


def _strip_tags(fragment):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", fragment or "")).strip()


def find_demo_triggers(html):
    """Returns the visible labels of clickable 'Watch Demo' / 'Watch Video' buttons or links."""
    labels = []
    markup = SCRIPT_BLOCK.sub(" ", html or "")
    for m in CLICKABLE_TAG.finditer(markup):
        if m.group(4):  # <input type=button|submit value=...>
            attrs = m.group(5) or ""
            vm = re.search(r"\bvalue\s*=\s*[\"']([^\"']*)[\"']", attrs, re.I)
            text = vm.group(1).strip() if vm else ""
        else:
            attrs = m.group(2) or ""
            text = _strip_tags(m.group(3))
            if not text:
                am = re.search(r"\baria-label\s*=\s*[\"']([^\"']*)[\"']", attrs, re.I)
                text = am.group(1).strip() if am else ""
        if text and len(text) <= 60 and DEMO_TRIGGER_TEXT.search(text):
            labels.append(text)
    return labels


def detect_video_demos(html, videos):
    """Adds hosted players, interactive demos and click-to-play demo triggers to ``videos``.

    Each provider label says how the demo is shown:
      "<provider> (inline)"                  player markup is in the page itself
      "<provider> (modal / click-to-play)"   player URL only appears in script/dialog markup that a click loads
    """
    html = html or ""
    markup = SCRIPT_BLOCK.sub(" ", html)
    has_modal = bool(MODAL_MARKUP.search(markup))
    triggers = find_demo_triggers(html)
    provider_added = False
    for label, rx in VIDEO_PROVIDERS:
        if label in videos or not rx.search(html):
            continue
        if INLINE_PLAYER_TAG.search(markup) and rx.search(markup):
            mode = "inline"
        elif has_modal or triggers:
            mode = "modal / click-to-play"
        else:
            mode = "loaded by script"
        videos.append("%s (%s)" % (label, mode))
        provider_added = True
    if triggers:
        kind = "modal / click-to-play" if (has_modal or provider_added and any("click-to-play" in v for v in videos)) else "click-to-play"
        lab = '"%s" button/link trigger (%s)' % (triggers[0][:40], kind)
        if lab not in videos:
            videos.append(lab)
    return videos


def parse_html(html: str) -> HeadParser:
    p = HeadParser()
    try:
        p.feed(html or "")
        p.close()
    except Exception:
        pass
    if p._in_jsonld:  # unclosed script tag
        p.jsonld.append("".join(p._jsonld_buf))
    if p.title is not None:
        p.title = re.sub(r"\s+", " ", p.title).strip()
    detect_video_demos(html, p.videos)
    return p


def parse_robots(text: str) -> dict:
    """Parse robots.txt into groups. Returns star-group rules and Sitemap: URLs."""
    groups = []          # list of {"agents": [...], "rules": [(kind, path)]}
    sitemaps = []
    cur = None
    last_was_agent = False
    for raw in (text or "").lstrip("\ufeff").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line or ":" not in line:
            continue
        field, value = line.split(":", 1)
        field = field.strip().lower()
        value = value.strip()
        if field == "user-agent":
            if cur is None or not last_was_agent:
                cur = {"agents": [], "rules": []}
                groups.append(cur)
            cur["agents"].append(value.lower())
            last_was_agent = True
            continue
        last_was_agent = False
        if field in ("allow", "disallow"):
            if cur is not None:
                cur["rules"].append((field, value))
        elif field == "sitemap" and value:
            sitemaps.append(value)
    star_rules = []
    for g in groups:
        if "*" in g["agents"]:
            star_rules.extend(g["rules"])
    blocked_agents = []
    for g in groups:
        if "*" in g["agents"]:
            continue
        if any(k == "disallow" and v == "/" for k, v in g["rules"]) and not any(k == "allow" and v == "/" for k, v in g["rules"]):
            blocked_agents.extend(a for a in g["agents"] if a not in blocked_agents)
    return {
        "star_rules": star_rules,
        "star_blocks_root": root_blocked(star_rules),
        "agents_blocked_individually": blocked_agents,
        "sitemaps": sitemaps,
        "groups": len(groups),
    }


def root_blocked(rules) -> bool:
    """Is '/' disallowed for this group? Longest-match rule wins; Allow wins ties (Google semantics)."""
    best = None  # (length, kind)
    for kind, path in rules:
        if not path:
            continue  # empty Disallow means allow all
        if path in ("/", "/*", "/$"):
            plen = 1
        elif path.startswith("/") and set(path) <= set("/*$"):
            plen = 1  # patterns like /*, /$ that still match root
        else:
            continue
        if best is None or plen > best[0] or (plen == best[0] and kind == "allow"):
            best = (plen, kind)
    return bool(best and best[1] == "disallow")


def jsonld_types(blocks) -> list:
    types = []
    valid = 0
    invalid = 0
    for b in blocks:
        txt = (b or "").strip()
        if not txt:
            invalid += 1
            continue
        try:
            data = json.loads(txt)
        except Exception:
            # Some CMSs HTML-escape or wrap JSON-LD in CDATA/comments.
            cleaned = re.sub(r"^\s*(//\s*)?<!\[CDATA\[|\]\]>\s*$", "", txt).strip()
            cleaned = re.sub(r"^\s*<!--|-->\s*$", "", cleaned).strip()
            try:
                data = json.loads(cleaned)
            except Exception:
                invalid += 1
                continue
        valid += 1
        stack = [data]
        while stack:
            d = stack.pop()
            if isinstance(d, list):
                stack.extend(d)
            elif isinstance(d, dict):
                t = d.get("@type")
                if isinstance(t, str) and t not in types:
                    types.append(t)
                elif isinstance(t, list):
                    types.extend(x for x in t if isinstance(x, str) and x not in types)
                if "@graph" in d:
                    stack.append(d["@graph"])
    return {"valid": valid, "invalid": invalid, "types": types}


# --------------------------------------------------------------------------- fixes

def fixes_for(check_id: str, ctx: dict) -> list:
    url = ctx["final_url"]
    origin = ctx["origin"]
    title = ctx.get("title") or "Your Product — one-line value proposition"
    desc = ctx.get("description") or "One or two sentences describing what your product does and who it is for."
    host = urllib.parse.urlsplit(url).hostname or "example.com"
    if check_id == "indexable":
        return [
            "Remove the noindex directive. Delete this from <head> if present:\n"
            '  <meta name="robots" content="noindex">\n'
            "and make sure your server/CDN does not send:\n"
            "  X-Robots-Tag: noindex\n"
            "If you want to be explicit that indexing is allowed, use:\n"
            '  <meta name="robots" content="index, follow">',
        ]
    if check_id == "robots_txt":
        return [
            "Serve a plain-text file at %s/robots.txt (HTTP 200, Content-Type: text/plain):\n"
            "  User-agent: *\n"
            "  Allow: /\n"
            "  Sitemap: %s/sitemap.xml" % (origin, origin),
        ]
    if check_id == "sitemap":
        return [
            "Create %s/sitemap.xml (Content-Type: application/xml):\n"
            '  <?xml version="1.0" encoding="UTF-8"?>\n'
            '  <urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
            "    <url><loc>%s/</loc></url>\n"
            "  </urlset>\n"
            "Then add it to robots.txt:\n"
            "  Sitemap: %s/sitemap.xml\n"
            "and submit it in Google Search Console." % (origin, origin, origin),
        ]
    if check_id == "canonical":
        return [
            "Add to <head>:\n"
            '  <link rel="canonical" href="%s">' % url,
        ]
    if check_id == "social_cards":
        missing = ctx.get("social_missing") or []
        lines = ["Add the missing tags to <head> (og:image should be an absolute URL, ideally 1200x630):"]
        snippets = {
            "og:title": '  <meta property="og:title" content="%s">' % _esc(title),
            "og:description": '  <meta property="og:description" content="%s">' % _esc(desc),
            "og:image": '  <meta property="og:image" content="%s/og-image.png">' % origin,
            "twitter:card": '  <meta name="twitter:card" content="summary_large_image">',
        }
        for k in ("og:title", "og:description", "og:image", "twitter:card"):
            if k in missing or (k == "og:image" and ctx.get("card_without_image")):
                lines.append(snippets[k])
        if len(lines) == 1:
            lines += [snippets[k] for k in snippets]
        lines.append("Preview the result at https://www.opengraph.xyz/ or by pasting the URL into Slack/X.")
        return ["\n".join(lines)]
    if check_id == "structured_data":
        obj = {
            "@context": "https://schema.org",
            "@type": "SoftwareApplication",
            "name": title.split(" — ")[0].split(" | ")[0][:80],
            "url": origin + "/",
            "description": desc,
            "applicationCategory": "BusinessApplication",
            "operatingSystem": "Web",
        }
        body = json.dumps(obj, indent=2, ensure_ascii=False)
        body = "\n".join("  " + l for l in body.splitlines())
        return [
            "Add to <head> (adjust @type, offers and name to match your product):\n"
            '  <script type="application/ld+json">\n' + body + "\n  </script>\n"
            "Validate it with https://validator.schema.org/ or Google's Rich Results Test.",
        ]
    if check_id == "product_video":
        return [
            "Put a short product demo near the top of the page. Self-hosted:\n"
            '  <video autoplay muted loop playsinline preload="metadata" poster="/demo-poster.jpg" width="1280" height="720">\n'
            '    <source src="/demo.mp4" type="video/mp4">\n'
            "  </video>\n"
            "Or embed a hosted demo:\n"
            '  <iframe src="https://www.youtube.com/embed/VIDEO_ID" title="Product demo" loading="lazy"\n'
            '          allow="autoplay; encrypted-media; picture-in-picture" allowfullscreen></iframe>\n'
            "Tip: 15-30 seconds, muted autoplay, captions burned in, and the core 'aha' moment in the first 5 seconds.",
        ]
    return []


def _esc(s: str) -> str:
    return (s or "").replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;").replace(">", "&gt;")


# --------------------------------------------------------------------------- audit

def audit(raw_url: str, timeout: float = 10.0) -> dict:
    started = time.time()
    try:
        target = normalize_url(raw_url)
    except ValueError as e:
        return {"ok": False, "input": raw_url, "error": str(e)}

    home = fetch(target, timeout, MAX_HTML)
    if home["status"] is None:
        return {"ok": False, "input": raw_url, "url": target, "error": "Could not load %s (%s)" % (target, home["error"] or "unknown error")}

    final_url = home["final_url"] or target
    fp = urllib.parse.urlsplit(final_url)
    origin = "%s://%s" % (fp.scheme, fp.netloc)

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
        fr = ex.submit(fetch, origin + "/robots.txt", timeout, MAX_SMALL)
        fs = ex.submit(fetch, origin + "/sitemap.xml", timeout, MAX_SMALL)
        robots = fr.result()
        sitemap = fs.result()

    html = home["body"] or ""
    head = parse_html(html)
    checks = []

    def add(cid, label, st, points, maxpts, detail, **extra):
        c = {"id": cid, "label": label, "status": st, "points": points, "max": maxpts, "detail": detail}
        c.update(extra)
        checks.append(c)

    ctx = {
        "final_url": final_url,
        "origin": origin,
        "title": head.title,
        "description": head.meta("description"),
    }

    # 1. indexable
    xrt = home["headers"].get("x-robots-tag")
    meta_robots = []
    for key in ("robots", "googlebot"):
        meta_robots += [(key, v) for v in head.meta_all(key)]
    noindex_sources = []
    if xrt and re.search(r"noindex|\bnone\b", xrt, re.I):
        noindex_sources.append('X-Robots-Tag header "%s"' % xrt)
    for key, v in meta_robots:
        if re.search(r"noindex|\bnone\b", v or "", re.I):
            noindex_sources.append('<meta name="%s" content="%s">' % (key, v))
    if noindex_sources:
        add("indexable", "Indexable (no accidental noindex)", "fail", 0, 20,
            "Found " + " and ".join(noindex_sources) + ". Search engines are told not to index this page, so it can disappear from Google.",
            sources=noindex_sources)
    else:
        add("indexable", "Indexable (no accidental noindex)", "pass", 20, 20,
            "No noindex in X-Robots-Tag%s or meta robots." % (' ("%s")' % xrt if xrt else ""), sources=[])

    # 2. robots.txt
    robots_info = {"http_status": robots["status"], "present": False}
    parsed_robots = None
    r_html = looks_like_html(robots["body"], robots["headers"].get("content-type", ""))
    if robots["status"] == 200 and not r_html:
        parsed_robots = parse_robots(robots["body"])
        robots_info.update({"present": True, "star_blocks_root": parsed_robots["star_blocks_root"],
                            "agents_blocked_individually": parsed_robots["agents_blocked_individually"],
                            "sitemaps": parsed_robots["sitemaps"]})
        if parsed_robots["star_blocks_root"]:
            add("robots_txt", "robots.txt", "fail", 0, 15,
                "robots.txt has 'Disallow: /' under User-agent: *, which blocks all search crawlers from the whole site.", **robots_info)
        else:
            extra = ""
            if parsed_robots["agents_blocked_individually"]:
                extra = " Specific bots are blocked individually: %s (fine if intentional)." % ", ".join(parsed_robots["agents_blocked_individually"][:8])
            add("robots_txt", "robots.txt", "pass", 15, 15,
                "robots.txt present (HTTP 200); User-agent: * is allowed to crawl /." + extra, **robots_info)
    elif robots["status"] in (404, 410) or (robots["status"] == 200 and r_html):
        why = "returns an HTML page instead of a robots.txt file" if robots["status"] == 200 else "returns HTTP %s" % robots["status"]
        robots_info["note"] = why
        add("robots_txt", "robots.txt", "warn", 9, 15,
            "/robots.txt %s. Crawlers treat a missing robots.txt as 'allow all', but you lose the standard place to point to your sitemap." % why, **robots_info)
    elif robots["status"] in (401, 403):
        robots_info["note"] = "HTTP %s" % robots["status"]
        add("robots_txt", "robots.txt", "warn", 6, 15,
            "/robots.txt returns HTTP %s. Google treats an access-denied robots.txt as 'disallow everything', so crawlers may stop crawling the site. Make it publicly readable." % robots["status"], **robots_info)
    else:
        robots_info["note"] = robots["error"] or ("HTTP %s" % robots["status"])
        add("robots_txt", "robots.txt", "warn", 8, 15,
            "/robots.txt could not be checked (%s)." % robots_info["note"], **robots_info)

    # 3. sitemap
    def sitemap_state(r):
        body = r["body"] or ""
        ctype = r["headers"].get("content-type", "")
        is_xml = bool(re.search(r"<(urlset|sitemapindex)[\s>]", body[:50000], re.I))
        is_html = looks_like_html(body, ctype)
        if r["status"] == 200 and is_xml and not is_html:
            return "ok"
        if r["status"] == 200 and is_html:
            return "soft404"
        if r["status"] == 200:
            return "notxml"
        if r["status"] is None:
            return "error"
        return "http%d" % r["status"]

    sm_state = sitemap_state(sitemap)
    sm_url = origin + "/sitemap.xml"
    sm_info = {"url": sm_url, "http_status": sitemap["status"], "state": sm_state}
    if sm_state != "ok" and parsed_robots and parsed_robots["sitemaps"]:
        for cand in parsed_robots["sitemaps"][:3]:
            cand_abs = urllib.parse.urljoin(origin + "/", cand)
            if urllib.parse.urlsplit(cand_abs).scheme not in ("http", "https"):
                continue
            alt = fetch(cand_abs, timeout, MAX_SMALL)
            if sitemap_state(alt) == "ok":
                sm_state = "ok"
                sm_url = cand_abs
                sm_info = {"url": cand_abs, "http_status": alt["status"], "state": "ok", "via": "robots.txt Sitemap:"}
                break
    if sm_state == "ok":
        where = sm_url.replace(origin, "") or sm_url
        add("sitemap", "sitemap.xml", "pass", 15, 15, "%s returns HTTP 200 with a valid XML sitemap." % where, **sm_info)
    elif sm_state == "soft404":
        add("sitemap", "sitemap.xml", "fail", 0, 15,
            "/sitemap.xml returns HTTP 200 but the body is an HTML page (a soft 404), so search engines get no usable sitemap.", **sm_info)
    elif sm_state == "notxml":
        add("sitemap", "sitemap.xml", "fail", 3, 15,
            "/sitemap.xml returns HTTP 200 but no <urlset> or <sitemapindex> element was found.", **sm_info)
    elif sm_state == "error":
        add("sitemap", "sitemap.xml", "warn", 5, 15,
            "/sitemap.xml could not be checked (%s)." % (sitemap["error"] or "error"), **sm_info)
    else:
        add("sitemap", "sitemap.xml", "fail", 0, 15,
            "/sitemap.xml returns HTTP %s and robots.txt lists no working Sitemap: URL." % sitemap["status"], **sm_info)

    # 4. canonical
    if head.canonical:
        canon_abs = urllib.parse.urljoin(head.base_href or final_url, head.canonical)
        add("canonical", "Canonical link", "pass", 10, 10, "Canonical: %s" % canon_abs, canonical=canon_abs)
    else:
        add("canonical", "Canonical link", "warn", 3, 10,
            'No <link rel="canonical"> found. Ranking signals can split across URL variants (www/non-www, trailing slash, ?utm_ tracking parameters).', canonical=None)

    # 5. social cards
    og_image = head.meta("og:image") or head.meta("og:image:url") or head.meta("og:image:secure_url")
    present = {
        "og:title": head.meta("og:title"),
        "og:description": head.meta("og:description"),
        "og:image": og_image,
        "twitter:card": head.meta("twitter:card"),
    }
    weights = {"og:title": 5, "og:description": 4, "og:image": 7, "twitter:card": 4}
    missing = [k for k, v in present.items() if not v]
    pts = sum(w for k, w in weights.items() if present[k])
    tw_image = head.meta("twitter:image") or head.meta("twitter:image:src")
    card_without_image = False
    notes = []
    if not missing:
        status = "pass"
        detail = "og:title, og:description, og:image and twitter:card are all present."
    else:
        status = "fail" if (len(missing) >= 3 or ("og:image" in missing and not tw_image)) else "warn"
        detail = "Missing " + ", ".join(missing) + "."
        if "og:image" in missing and not tw_image:
            detail += " Without a share image, X, Slack, LinkedIn and iMessage show a bare link or a small thumbnail."
    card = present["twitter:card"]
    if card and card.lower() == "summary":
        notes.append('twitter:card is "summary", which shows only a small square thumbnail; "summary_large_image" shows a large preview.')
        pts = max(0, pts - 1)
        if status == "pass":
            status = "warn"
    if card and card.lower() == "summary_large_image" and not og_image and not tw_image:
        card_without_image = True
        notes.append("twitter:card asks for a large image but neither og:image nor twitter:image exists.")
        if status == "pass":
            status = "warn"
    if not card and (og_image or tw_image):
        notes.append("X falls back to Open Graph tags when twitter:card is missing, but an explicit card is safer.")
    if notes:
        detail += " " + " ".join(notes)
    ctx["social_missing"] = missing
    ctx["card_without_image"] = card_without_image
    add("social_cards", "Open Graph & Twitter/X card", status, pts, 20, detail, present=present, missing=missing)

    # 6. structured data
    ld = jsonld_types(head.jsonld)
    if ld["valid"]:
        t = ", ".join(ld["types"][:6]) if ld["types"] else "no @type declared"
        extra = " (%d block(s) could not be parsed as JSON)" % ld["invalid"] if ld["invalid"] else ""
        add("structured_data", "JSON-LD structured data", "pass", 10, 10,
            "Found %d valid JSON-LD block(s): %s.%s" % (ld["valid"], t, extra), **ld)
    elif ld["invalid"]:
        add("structured_data", "JSON-LD structured data", "warn", 3, 10,
            "Found %d JSON-LD block(s) but none parse as valid JSON, so search engines ignore them." % ld["invalid"], **ld)
    else:
        micro = bool(re.search(r"\bitemscope\b", html, re.I))
        add("structured_data", "JSON-LD structured data", "warn", 2 if micro else 0, 10,
            'No <script type="application/ld+json"> found.' + (" Microdata (itemscope) is present, but JSON-LD is the format Google recommends." if micro else " Search engines and AI answer engines get no machine-readable description of the product, organization or pricing."), **ld)

    # 7. product video
    if head.videos:
        add("product_video", "Product video / demo", "pass", 10, 10, "Found: " + ", ".join(head.videos) + ".", found=head.videos)
    else:
        add("product_video", "Product video / demo", "warn", 2, 10,
            "No <video> element, YouTube/Vimeo/Loom/Wistia/Mux/Cloudflare Stream/Vidyard embed, Arcade/Supademo/Storylane demo or \"Watch Demo\" trigger found in the HTML. Visitors have to read instead of seeing the product work. (Players injected later by third-party JavaScript are not visible to this check.)", found=[])

    for c in checks:
        c["fixes"] = [] if c["status"] == "pass" else fixes_for(c["id"], ctx)

    score = max(0, min(100, sum(c["points"] for c in checks)))
    grade = "Launch-ready" if score >= 85 else "Minor gaps" if score >= 65 else "Needs work" if score >= 40 else "Leaking the launch"
    return {
        "ok": True,
        "tool": "launch-audit",
        "version": __version__,
        "input": raw_url,
        "url": target,
        "final_url": final_url,
        "http_status": home["status"],
        "score": score,
        "grade": grade,
        "checks": checks,
        "elapsed_ms": int((time.time() - started) * 1000),
    }


# --------------------------------------------------------------------------- output

class Style:
    def __init__(self, enabled):
        self.on = enabled

    def __call__(self, text, code):
        return "\033[%sm%s\033[0m" % (code, text) if self.on else text


MARK = {"pass": ("PASS", "32"), "warn": ("WARN", "33"), "fail": ("FAIL", "31")}


def render_text(r: dict, color: bool, show_fixes: bool = True) -> str:
    s = Style(color)
    if not r.get("ok"):
        return s("ERROR", "31") + "  " + r.get("error", "audit failed")
    lines = []
    lines.append(s("launch-audit %s" % __version__, "1") + "  " + r["final_url"] + ("  (HTTP %s)" % r["http_status"] if r["http_status"] != 200 else ""))
    lines.append("")
    for i, c in enumerate(r["checks"], 1):
        tag, col = MARK.get(c["status"], (c["status"].upper(), "0"))
        lines.append("%d. %s  %-32s %2d/%-2d" % (i, s(tag, col), c["label"], c["points"], c["max"]))
        lines.append("   " + c["detail"])
    lines.append("")
    scol = "32" if r["score"] >= 85 else "33" if r["score"] >= 65 else "31"
    lines.append(s("Score: %d/100" % r["score"], "1;" + scol) + "  " + r["grade"] + "  (%d ms)" % r["elapsed_ms"])
    fixes = [c for c in r["checks"] if c.get("fixes")]
    if fixes and show_fixes:
        lines.append("")
        lines.append(s("Copy-paste fixes", "1"))
        for c in fixes:
            lines.append("")
            lines.append(s("[%s] %s" % (c["status"].upper(), c["label"]), MARK[c["status"]][1]))
            for f in c["fixes"]:
                lines.append(f)
    if fixes:
        lines.append("")
        lines.append("Browser version: %s" % BROWSER_AUDIT)
        lines.append("Want these fixed plus a custom 30s launch video in 48h? %s" % SERVICE_HOME)
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="launch-audit",
        description="Audit a SaaS / landing page for 7 common launch killers: noindex, robots.txt, sitemap.xml, canonical, Open Graph/Twitter cards, JSON-LD and product video.",
        epilog="Exit codes: 0 ok, 1 score below --fail-below, 2 fetch or usage error.",
    )
    p.add_argument("url", nargs="+", help="URL(s) to audit (https:// is assumed if omitted)")
    p.add_argument("--json", action="store_true", help="print machine-readable JSON")
    p.add_argument("--fail-below", type=int, metavar="N", default=None, help="exit with code 1 if any score is below N (for CI)")
    p.add_argument("--timeout", type=float, default=10.0, metavar="SEC", help="per-request timeout in seconds (default 10)")
    p.add_argument("--no-fixes", action="store_true", help="hide copy-paste fix snippets in text output")
    p.add_argument("--no-color", action="store_true", help="disable ANSI colors")
    p.add_argument("--version", action="version", version="launch-audit " + __version__)
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if args.fail_below is not None and not (0 <= args.fail_below <= 100):
        print("launch-audit: --fail-below must be between 0 and 100", file=sys.stderr)
        return 2
    color = (not args.no_color) and (not args.json) and sys.stdout.isatty() and not os.environ.get("NO_COLOR")
    results = [audit(u, timeout=args.timeout) for u in args.url]
    if args.json:
        payload = results[0] if len(results) == 1 else results
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        print("\n\n".join(render_text(r, color, not args.no_fixes) for r in results))
    if any(not r.get("ok") for r in results):
        return 2
    if args.fail_below is not None and any(r["score"] < args.fail_below for r in results):
        return 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)

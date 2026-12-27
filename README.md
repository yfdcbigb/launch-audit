# launch-audit

Check a SaaS or landing page for seven common launch problems, from your terminal or CI. No dependencies, just Python 3.8+.

```bash
python3 launch_audit.py https://example.com
```

A run usually takes well under a second. You get a 0–100 score, a pass/warn/fail line for each check, and copy-paste snippets for anything that needs fixing.

## Sample output

```text
$ python3 launch_audit.py https://example.com --no-color
launch-audit 0.1.0  https://example.com/

1. PASS  Indexable (no accidental noindex) 20/20
   No noindex in X-Robots-Tag or meta robots.
2. WARN  robots.txt                        9/15
   /robots.txt returns HTTP 404. Crawlers treat a missing robots.txt as 'allow all', but you lose the standard place to point to your sitemap.
3. FAIL  sitemap.xml                       0/15
   /sitemap.xml returns HTTP 404 and robots.txt lists no working Sitemap: URL.
4. WARN  Canonical link                    3/10
   No <link rel="canonical"> found. Ranking signals can split across URL variants (www/non-www, trailing slash, ?utm_ tracking parameters).
5. FAIL  Open Graph & Twitter/X card       0/20
   Missing og:title, og:description, og:image, twitter:card. Without a share image, X, Slack, LinkedIn and iMessage show a bare link or a small thumbnail.
6. WARN  JSON-LD structured data           0/10
   No <script type="application/ld+json"> found. Search engines and AI answer engines get no machine-readable description of the product, organization or pricing.
7. WARN  Product video / demo              2/10
   No <video> element, YouTube/Vimeo/Loom/Wistia/Mux/Cloudflare Stream/Vidyard embed, Arcade/Supademo/Storylane demo or "Watch Demo" trigger found in the HTML. Visitors have to read instead of seeing the product work. (Players injected later by third-party JavaScript are not visible to this check.)

Score: 34/100  Leaking the launch  (under 1 s)

Copy-paste fixes

[WARN] robots.txt
Serve a plain-text file at https://example.com/robots.txt (HTTP 200, Content-Type: text/plain):
  User-agent: *
  Allow: /
  Sitemap: https://example.com/sitemap.xml

[FAIL] sitemap.xml
Create https://example.com/sitemap.xml (Content-Type: application/xml):
  <?xml version="1.0" encoding="UTF-8"?>
  <urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
    <url><loc>https://example.com/</loc></url>
  </urlset>
Then add it to robots.txt:
  Sitemap: https://example.com/sitemap.xml
and submit it in Google Search Console.

[WARN] Canonical link
Add to <head>:
  <link rel="canonical" href="https://example.com/">

[FAIL] Open Graph & Twitter/X card
Add the missing tags to <head> (og:image should be an absolute URL, ideally 1200x630):
  <meta property="og:title" content="Example Domain">
  <meta property="og:description" content="One or two sentences describing what your product does and who it is for.">
  <meta property="og:image" content="https://example.com/og-image.png">
  <meta name="twitter:card" content="summary_large_image">
Preview the result at https://www.opengraph.xyz/ or by pasting the URL into Slack/X.

[WARN] JSON-LD structured data
Add to <head> (adjust @type, offers and name to match your product):
  <script type="application/ld+json">
  {
    "@context": "https://schema.org",
    "@type": "SoftwareApplication",
    "name": "Example Domain",
    "url": "https://example.com/",
    "description": "One or two sentences describing what your product does and who it is for.",
    "applicationCategory": "BusinessApplication",
    "operatingSystem": "Web"
  }
  </script>
Validate it with https://validator.schema.org/ or Google's Rich Results Test.

[WARN] Product video / demo
Put a short product demo near the top of the page. Self-hosted:
  <video autoplay muted loop playsinline preload="metadata" poster="/demo-poster.jpg" width="1280" height="720">
    <source src="/demo.mp4" type="video/mp4">
  </video>
Or embed a hosted demo:
  <iframe src="https://www.youtube.com/embed/VIDEO_ID" title="Product demo" loading="lazy"
          allow="autoplay; encrypted-media; picture-in-picture" allowfullscreen></iframe>
Tip: 15-30 seconds, muted autoplay, captions burned in, and the core 'aha' moment in the first 5 seconds.

Browser version: https://launchboost-48h.dafen5285.workers.dev/audit
Want these fixed plus a custom 30s launch video in 48h? https://launchboost-48h.dafen5285.workers.dev/
```

The elapsed time varies between runs.

## What it checks

| # | Check | Points | Fails or warns when |
|---|-------|-------:|---------------------|
| 1 | Indexable | 20 | `noindex` (or `none`) appears in `<meta name="robots">`, `<meta name="googlebot">` or the `X-Robots-Tag` header |
| 2 | robots.txt | 15 | `/robots.txt` is missing, returns 403, or has `Disallow: /` under `User-agent: *` (rules for single bots such as GPTBot are reported but not penalized) |
| 3 | sitemap.xml | 15 | `/sitemap.xml` is missing, returns 404, or is an HTML soft 404. If `/sitemap.xml` fails, each `Sitemap:` URL listed in robots.txt is tried, including sitemaps on another host or path |
| 4 | Canonical | 10 | There is no `<link rel="canonical">` |
| 5 | Social cards | 20 | `og:title`, `og:description`, `og:image` or `twitter:card` is missing |
| 6 | Structured data | 10 | There is no `<script type="application/ld+json">`, or the JSON-LD does not parse |
| 7 | Product video | 10 | The HTML has no `<video>` element and no YouTube, Vimeo, Loom, Wistia, Mux, Cloudflare Stream or Vidyard embed, no Arcade, Supademo or Storylane demo, and no "Watch Demo" trigger. Players that sit in a `<dialog>`, modal or lightbox, or that only appear in the page's inline scripts for click-to-play, count as found |

Grades: 85–100 Launch-ready, 65–84 Minor gaps, 40–64 Needs work, 0–39 Leaking the launch.

These are the problems that keep coming up on launch pages: a staging `noindex` that shipped to production, a `robots.txt` left on `Disallow: /`, no sitemap, and link previews that show up as a bare URL on X, Slack or LinkedIn.

## Install

Copy the single file:

```bash
curl -O https://raw.githubusercontent.com/yfdcbigb/launch-audit/main/launch_audit.py
python3 launch_audit.py https://your-site.com
```

Or install from a checkout:

```bash
pip install .
launch-audit https://your-site.com
```

## Usage

```bash
launch-audit https://your-site.com            # human-readable report with fixes
launch-audit your-site.com --json             # machine-readable JSON
launch-audit https://your-site.com --fail-below 80   # exit 1 if the score is under 80
launch-audit https://a.com https://b.com      # audit several URLs
launch-audit https://your-site.com --timeout 10 --no-fixes --no-color
```

Exit codes: `0` ok, `1` score below `--fail-below`, `2` the page could not be fetched or the arguments were invalid.

### JSON shape

```json
{
  "ok": true,
  "url": "https://your-site.com/",
  "final_url": "https://your-site.com/",
  "score": 82,
  "grade": "Minor gaps",
  "checks": [
    {"id": "sitemap", "label": "sitemap.xml", "status": "fail", "points": 0, "max": 15, "detail": "...", "fixes": ["..."]}
  ],
  "elapsed_ms": 310
}
```

## GitHub Action

Fail a pull request or deploy when the live page drops below a score. Copy [`examples/launch-audit.yml`](examples/launch-audit.yml) into `.github/workflows/` and replace `https://your-site.com` with your URL.

```yaml
- uses: actions/checkout@v4
- uses: actions/setup-python@v5
  with:
    python-version: "3.12"
- run: python3 launch_audit.py https://your-site.com --fail-below 80
```

## Limits

- It reads the raw HTML. Tags or embeds that JavaScript adds after load are not seen, which is also how many crawlers and link-preview bots see the page.
- The video check looks for a video or embed anywhere in the HTML, not only above the fold.
- Some sites block automated requests. If a fetch fails, the tool reports the error and exits with code 2 instead of guessing a score.

## Browser version

If you would rather not use the terminal, the same checks run in the browser at [launchboost-48h.dafen5285.workers.dev/audit](https://launchboost-48h.dafen5285.workers.dev/audit).

Founders who want the issues fixed and a custom launch video delivered within 48 hours can find that service at [launchboost-48h.dafen5285.workers.dev](https://launchboost-48h.dafen5285.workers.dev/).

## Development

```bash
python3 -m unittest -v test_launch_audit.py
```

## Related Tools

- [remotion-launch-kit](https://github.com/yfdcbigb/remotion-launch-kit): free MIT Remotion starter kit + AI agent `SKILL.md` for a 1280x720 launch teaser video from one JSON file.
- [Remotion Launch Video Pro Pack ($49)](https://launchboost-48h.dafen5285.workers.dev/kit): 6 templates (16:9, 1:1, 9:16, small business, audit-to-pitch, changelog), moving watermark, and batch renderer.
- [vibe-launch-audit](https://github.com/yfdcbigb/vibe-launch-audit): free MIT 12-point pre-launch audit CLI + AI agent `SKILL.md` for vibe-coded websites, including local build folders, favicon, viewport, and leaked-secret checks.
- [Ship-Ready Launch Pack ($29) or Full Launch Bundle ($69)](https://launchboost-48h.dafen5285.workers.dev/launch-pack): auto-fix HTML patcher, 6 programmatic 1200x630 OG card templates, and a CI pre-launch gate; the $69 bundle adds the $49 Remotion Video Kit (Save $9).

## License

MIT

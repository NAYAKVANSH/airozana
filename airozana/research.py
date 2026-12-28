"""last30days-skill research integration + trusted primary/RSS verification for AIRozana."""
import html
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path

log = logging.getLogger("airozana.research")

USER_AGENT = "AIRozanaBot/1.0 (+https://github.com/NAYAKVANSH/airozana)"
FEED_TIMEOUT = 15
ARTICLE_TIMEOUT = 12
LAST30DAYS_TIMEOUT = 150
MAX_ARTICLE_BYTES = 250_000
MAX_EVIDENCE_CHARS = 2200
MIN_EVIDENCE_CHARS = 80

REPO_ROOT = Path(__file__).resolve().parent.parent

# Rotating discovery queries for each daily category (deterministic by UTC day-of-year).
FACTS_QUERIES = (
    "surprising science discovery",
    "space nature mystery discovery",
    "psychology human behavior study",
    "history unexplained discovery archaeology",
    "fascinating technology invention",
)

PODCAST_QUERIES = (
    "best podcast episode insights AI science",
    "psychology philosophy podcast highlights",
    "entrepreneurship innovation podcast lessons",
    "science technology podcast discussion",
)

# Max 3 YouTube @handles accepted by last30days-skill --podcast-channels.
PODCAST_CHANNEL_GROUPS = (
    "@lexfridman,@TED,@FreakonomicsRadio",
    "@HiddenBrain,@hubermanlab,@veritasium",
)

# Reliable primary & tech journalism feeds (tier 1 = highest authority).
FACTS_FEEDS = (
    ("ScienceDaily", "https://www.sciencedaily.com/rss/all.xml", 1, True),
    ("NASA News", "https://www.nasa.gov/rss/dyn/breaking_news.rss", 1, True),
    ("Ars Technica Science", "https://feeds.arstechnica.com/arstechnica/science", 2, True),
    ("Live Science", "https://www.livescience.com/feeds/all", 2, True),
    ("Smithsonian Magazine", "https://www.smithsonianmag.com/rss/latest_articles/", 2, True),
    ("MIT Tech Review", "https://www.technologyreview.com/feed/", 2, True),
    ("Phys.org", "https://phys.org/rss-feed/", 2, True),
    (
        "Google News Science & History",
        "https://news.google.com/rss/search?q=(surprising+fact+OR+science+discovery+OR+history+mystery+OR+psychology+study)+when%3A3d&hl=en-IN&gl=IN&ceid=IN:en",
        3,
        False,
    ),
)

# Verified podcast RSS feeds for attributed, show-notes-grounded highlights.
PODCAST_FEEDS = (
    ("Hidden Brain", "https://feeds.simplecast.com/kwWc0lhf", 1, True),
    ("Freakonomics Radio", "https://feeds.simplecast.com/Y8lFbOT4", 1, True),
    ("Radiolab", "https://feeds.simplecast.com/EmVW7VGp", 1, True),
    ("Hard Fork", "https://feeds.simplecast.com/l2i9YnTd", 1, True),
    ("Lex Fridman Podcast", "https://lexfridman.com/feed/podcast/", 2, True),
    ("TED Talks Daily", "https://feeds.feedburner.com/TEDTalks_audio", 2, True),
)

OFF_TOPIC_KEYWORDS = (
    "election", "senate", "congress", "parliament", "white house",
    "president trump", "prime minister", "tariff", "stock price",
    "earnings report", "crypto", "bitcoin", "clinical trial", "cancer",
)

# Domains considered credible when ranking social links returned by last30days-skill.
CREDIBLE_DOMAINS = (
    "nature.com", "science.org", "sciencedaily.com", "nasa.gov", "phys.org",
    "smithsonianmag.com", "livescience.com", "scientificamerican.com",
    "technologyreview.com", "arstechnica.com", "bbc.com", "reuters.com",
    "apnews.com", "theverge.com", "techcrunch.com", "wired.com",
    "blog.google", "openai.com", "huggingface.co", "nih.gov", "esa.int",
    "nationalgeographic.com", "britannica.com", "hiddenbrain.org",
    "freakonomics.com", "radiolab.org", "lexfridman.com", "ted.com",
    "nytimes.com", "youtube.com", "youtu.be",
)


class _HTMLTextExtractor(HTMLParser):
    """Extract readable text from HTML while skipping boilerplate/script tags."""

    SKIP_TAGS = {"script", "style", "noscript", "svg", "nav", "footer", "header", "aside", "form"}

    def __init__(self, only_paragraphs=False):
        super().__init__(convert_charrefs=True)
        self.only_paragraphs = only_paragraphs
        self._skip_depth = 0
        self._p_depth = 0
        self.parts = []
        self.meta_descriptions = []

    def handle_starttag(self, tag, attrs):
        t = tag.lower()
        if t in self.SKIP_TAGS:
            self._skip_depth += 1
            return
        if t == "meta":
            ad = {k.lower(): (v or "") for k, v in attrs}
            key = (ad.get("property") or ad.get("name") or "").lower()
            if key in ("og:description", "description", "twitter:description") and ad.get("content"):
                self.meta_descriptions.append(ad["content"].strip())
        if t in ("p", "li", "h2", "h3"):
            self._p_depth += 1

    def handle_endtag(self, tag):
        t = tag.lower()
        if t in self.SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
        if t in ("p", "li", "h2", "h3") and self._p_depth > 0:
            self._p_depth -= 1
            if self.parts and self.parts[-1] != "\n":
                self.parts.append("\n")

    def handle_data(self, data):
        if self._skip_depth > 0:
            return
        if self.only_paragraphs and self._p_depth == 0:
            return
        cleaned = data.strip()
        if cleaned:
            self.parts.append(cleaned)


def strip_html(raw_html):
    if not raw_html:
        return ""
    parser = _HTMLTextExtractor(only_paragraphs=False)
    try:
        parser.feed(raw_html)
    except Exception:
        return re.sub(r"<[^>]+>", " ", html.unescape(raw_html)).strip()
    text = " ".join(p for p in parser.parts if p != "\n")
    return re.sub(r"\s+", " ", text).strip()


def norm_key(text):
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


def is_off_topic(title, summary):
    blob = f"{title} {summary}".lower()
    return any(kw in blob for kw in OFF_TOPIC_KEYWORDS)


def _domain_of(url):
    return urllib.parse.urlsplit(url or "").netloc.lower().removeprefix("www.")


def is_credible_url(url):
    host = _domain_of(url)
    return any(host == d or host.endswith("." + d) for d in CREDIBLE_DOMAINS)


def http_get(url, timeout=FEED_TIMEOUT, max_bytes=None, label=None):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = r.read(max_bytes) if max_bytes else r.read()
            return data, r.headers
    except urllib.error.HTTPError as e:
        target = label or urllib.parse.urlsplit(url).netloc
        raise RuntimeError(f"HTTP {e.code} from {target}") from e
    except urllib.error.URLError as e:
        target = label or urllib.parse.urlsplit(url).netloc
        raise RuntimeError(f"Network error calling {target}: {e.reason}") from e


def find_last30days_script():
    """Locate the real mvanhorn/last30days-skill CLI entrypoint if installed."""
    candidates = []
    env_path = os.environ.get("LAST30DAYS_SCRIPT", "").strip()
    if env_path:
        candidates.append(Path(env_path))
    candidates.extend([
        REPO_ROOT / ".last30days" / "skills" / "last30days" / "scripts" / "last30days.py",
        Path.home() / ".local" / "share" / "last30days-skill" / "skills" / "last30days" / "scripts" / "last30days.py",
    ])
    which_bin = shutil.which("last30days.py")
    if which_bin:
        candidates.append(Path(which_bin))
    for path in candidates:
        if path.is_file():
            return path
    return None


def pick_category_query(category, day_of_year=None):
    day = datetime.now(timezone.utc).timetuple().tm_yday if day_of_year is None else day_of_year
    if category == "podcast":
        query = PODCAST_QUERIES[day % len(PODCAST_QUERIES)]
        channels = PODCAST_CHANNEL_GROUPS[day % len(PODCAST_CHANNEL_GROUPS)]
        return query, channels
    return FACTS_QUERIES[day % len(FACTS_QUERIES)], None


def _engagement_score(engagement):
    if not isinstance(engagement, dict):
        return 0.0
    total = 0.0
    for val in engagement.values():
        if isinstance(val, (int, float)) and not isinstance(val, bool) and val > 0:
            total += float(val)
    return total


def _social_result_to_story(item, category):
    url = str(item.get("url") or "").strip()
    title = strip_html(str(item.get("title") or ""))
    summary = strip_html(str(item.get("summary") or ""))
    if not title or not url.startswith(("http://", "https://")):
        return None
    source_key = str(item.get("source") or "last30days").strip()
    pub_date = str(item.get("published_at") or "").strip()
    engagement = item.get("engagement") or {}
    eng_score = _engagement_score(engagement)
    relevance = float(item.get("relevance_score") or 0.0)
    # Social engagement alone is NOT proof: rank reputable linked domains ahead of pure social chatter.
    credible = is_credible_url(url)
    host = _domain_of(url)
    tier = 1 if (credible and source_key in ("youtube", "podcasts")) else (2 if credible else 3)
    return {
        "title": title,
        "link": url,
        "source": f"{source_key} ({host})" if host else source_key,
        "origin": "last30days-skill",
        "research_source": source_key,
        "pub_date": pub_date,
        "summary": summary[:MAX_EVIDENCE_CHARS],
        "engagement": engagement,
        "engagement_score": eng_score,
        "relevance_score": relevance,
        "credible_url": credible,
        "tier": tier,
        "direct_url": "news.google.com" not in host,
        "category": category,
    }


def run_last30days(category, query=None, podcast_channels=None, days=None, script_path=None):
    """Execute mvanhorn/last30days-skill non-interactively and return normalized JSON report.

    Always reports real source_status honestly and never fabricates unavailable sources.
    """
    script = Path(script_path) if script_path else find_last30days_script()
    default_query, default_channels = pick_category_query(category)
    topic = query or default_query
    channels = podcast_channels if podcast_channels is not None else default_channels
    lookback = days if days is not None else (14 if category == "facts" else 30)

    if not script or not script.is_file():
        log.warning("last30days-skill not installed; continuing with verified RSS feeds only")
        return {
            "engine": "last30days-skill",
            "available": False,
            "query": topic,
            "window_days": lookback,
            "source_status": {"last30days": "skipped-uninstalled"},
            "results": [],
            "stories": [],
            "stderr_tail": "",
        }

    if category == "podcast":
        sources = "youtube,podcasts,reddit,hackernews,web"
    else:
        sources = "reddit,hackernews,youtube,web"

    cmd = [
        sys.executable,
        str(script),
        topic,
        "--research-only",
        "--quick",
        f"--days={lookback}",
        "--emit=json",
        "--json-profile=agent",
        "--no-browser-cookies",
        "--web-backend=auto",
        f"--search={sources}",
    ]
    if category == "podcast" and channels:
        cmd.append(f"--podcast-channels={channels}")

    log.info("Running last30days-skill for [%s]: query=%r days=%d search=%s", category, topic, lookback, sources)
    env = os.environ.copy()
    env.setdefault("PYTHONUNBUFFERED", "1")
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=LAST30DAYS_TIMEOUT,
            env=env,
        )
    except subprocess.TimeoutExpired:
        log.warning("last30days-skill timed out after %ds for [%s]", LAST30DAYS_TIMEOUT, category)
        return {
            "engine": "last30days-skill",
            "available": True,
            "query": topic,
            "window_days": lookback,
            "source_status": {"last30days": "timeout"},
            "results": [],
            "stories": [],
            "stderr_tail": "",
        }
    except Exception as e:
        log.warning("last30days-skill execution failed for [%s]: %s", category, e)
        return {
            "engine": "last30days-skill",
            "available": True,
            "query": topic,
            "window_days": lookback,
            "source_status": {"last30days": f"error:{type(e).__name__}"},
            "results": [],
            "stories": [],
            "stderr_tail": "",
        }

    stderr_tail = "\n".join((proc.stderr or "").splitlines()[-12:])
    if proc.returncode != 0:
        log.warning("last30days-skill exited %d for [%s]: %s", proc.returncode, category, stderr_tail)
        return {
            "engine": "last30days-skill",
            "available": True,
            "query": topic,
            "window_days": lookback,
            "source_status": {"last30days": f"exit-{proc.returncode}"},
            "results": [],
            "stories": [],
            "stderr_tail": stderr_tail,
        }

    try:
        payload = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError as e:
        log.warning("last30days-skill returned non-JSON output for [%s]: %s", category, e)
        return {
            "engine": "last30days-skill",
            "available": True,
            "query": topic,
            "window_days": lookback,
            "source_status": {"last30days": "schema-drift"},
            "results": [],
            "stories": [],
            "stderr_tail": stderr_tail,
        }

    source_status = payload.get("source_status") or {}
    for src, state in sorted(source_status.items()):
        log.info("last30days source [%s]: %s", src, state)

    stories = []
    for raw_item in payload.get("results") or []:
        story = _social_result_to_story(raw_item, category)
        if story:
            stories.append(story)

    log.info(
        "last30days-skill returned %d usable candidate(s) for [%s] (schema=%s)",
        len(stories),
        category,
        payload.get("schema_version", "unknown"),
    )
    return {
        "engine": "last30days-skill",
        "available": True,
        "schema_version": payload.get("schema_version"),
        "query": payload.get("query") or topic,
        "generated_at": payload.get("generated_at") or datetime.now(timezone.utc).isoformat(),
        "window_days": payload.get("window_days", lookback),
        "podcast_channels": channels if category == "podcast" else None,
        "source_status": source_status,
        "clusters": payload.get("clusters") or [],
        "results": payload.get("results") or [],
        "stories": stories,
        "stderr_tail": stderr_tail,
    }


def _parse_rss_items(raw, limit):
    """Parse RSS <item> elements, recovering complete items if a large feed was truncated."""
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else raw
    try:
        root = ET.fromstring(text)
        return root.findall(".//item")[:limit], root
    except ET.ParseError:
        m_open = re.search(r"<rss\b[^>]*>", text, re.DOTALL)
        open_tag = m_open.group(0) if m_open else "<rss>"
        blocks = [m.group(0) for m in re.finditer(r"<item\b[^>]*>.*?</item>", text, re.DOTALL)][:limit]
        if not blocks:
            raise
        wrapped = f"{open_tag}<channel>{''.join(blocks)}</channel></rss>"
        try:
            root = ET.fromstring(wrapped)
            return root.findall(".//item")[:limit], root
        except ET.ParseError:
            items = []
            for block in blocks:
                try:
                    items.extend(ET.fromstring(f"{open_tag}<channel>{block}</channel></rss>").findall(".//item"))
                except ET.ParseError:
                    continue
            if not items:
                raise
            return items[:limit], None


def parse_feed(raw, source_name, tier, direct_url=True, limit=8):
    """Parse RSS 2.0 or Atom XML into structured story/episode dicts."""
    stories = []
    rss_items, root = _parse_rss_items(raw, limit)
    if rss_items:
        for item in rss_items:
            title = strip_html(item.findtext("title") or "")
            link = (item.findtext("link") or "").strip()
            pub_date = (item.findtext("pubDate") or "").strip()
            src_el = item.find("source")
            src = (src_el.text.strip() if src_el is not None and src_el.text else "") or source_name
            encoded = item.findtext("{http://purl.org/rss/1.0/modules/content/}encoded") or ""
            itunes_sum = item.findtext("{http://www.itunes.com/dtds/podcast-1.0.dtd}summary") or ""
            desc = item.findtext("description") or ""
            summary = strip_html(encoded or desc or itunes_sum)
            if not direct_url and summary.lower().startswith(title.lower()[:25]):
                summary = ""
            if not title or not link or not link.startswith(("http://", "https://")):
                continue
            stories.append({
                "title": title,
                "link": link,
                "source": src,
                "origin": "rss-feed",
                "research_source": "rss",
                "pub_date": pub_date,
                "summary": summary[:MAX_EVIDENCE_CHARS],
                "engagement": {},
                "engagement_score": 0.0,
                "relevance_score": 0.0,
                "credible_url": is_credible_url(link),
                "tier": tier,
                "direct_url": direct_url,
            })
            if len(stories) >= limit:
                break
        return stories

    if root is None:
        return stories
    ns = {"a": "http://www.w3.org/2005/Atom"}
    for entry in root.findall(".//a:entry", ns):
        title = strip_html(entry.findtext("a:title", "", ns))
        link = ""
        for lnk in entry.findall("a:link", ns):
            href = (lnk.attrib.get("href") or "").strip()
            rel = (lnk.attrib.get("rel") or "alternate").lower()
            if href and rel == "alternate":
                link = href
                break
            if href and not link:
                link = href
        pub_date = (entry.findtext("a:published", "", ns) or entry.findtext("a:updated", "", ns)).strip()
        raw_body = entry.findtext("a:content", "", ns) or entry.findtext("a:summary", "", ns)
        summary = strip_html(raw_body)
        if not title or not link or not link.startswith(("http://", "https://")):
            continue
        stories.append({
            "title": title,
            "link": link,
            "source": source_name,
            "origin": "rss-feed",
            "research_source": "rss",
            "pub_date": pub_date,
            "summary": summary[:MAX_EVIDENCE_CHARS],
            "engagement": {},
            "engagement_score": 0.0,
            "relevance_score": 0.0,
            "credible_url": is_credible_url(link),
            "tier": tier,
            "direct_url": direct_url,
        })
        if len(stories) >= limit:
            break
    return stories


def fetch_rss_stories(feeds, category="facts", max_bytes=500_000):
    """Fetch verified stories or podcast episodes from curated RSS/Atom feeds."""
    stories, seen_titles, seen_urls = [], set(), set()
    feed_status = {}
    for name, url, tier, direct_url in feeds:
        try:
            raw, _ = http_get(url, label=f"Feed ({name})", timeout=FEED_TIMEOUT, max_bytes=max_bytes)
            parsed = parse_feed(raw, name, tier, direct_url=direct_url, limit=8)
            added = 0
            for s in parsed:
                tkey = norm_key(s["title"])
                if not tkey or tkey in seen_titles:
                    continue
                if category != "podcast" and s["link"] in seen_urls:
                    continue
                seen_titles.add(tkey)
                seen_urls.add(s["link"])
                s["category"] = category
                stories.append(s)
                added += 1
            feed_status[name] = "ok" if added else "no-results"
            log.info("Feed %s [%s tier %d]: loaded %d unique items", name, category, tier, added)
        except Exception as e:
            feed_status[name] = "unreachable"
            log.warning("Skipping feed %s due to error: %s", name, e)
    return stories, feed_status


def extract_article_text(url, max_chars=MAX_EVIDENCE_CHARS):
    """Fetch and extract clean article body text from a direct publisher URL."""
    if not url or not url.startswith(("http://", "https://")):
        return ""
    host = urllib.parse.urlsplit(url).netloc.lower()
    if host.endswith("news.google.com"):
        return ""
    try:
        raw, headers = http_get(url, label=f"Article ({host})", timeout=ARTICLE_TIMEOUT, max_bytes=MAX_ARTICLE_BYTES)
        ctype = (headers.get("Content-Type") or "").lower()
        if ctype and "html" not in ctype and "text" not in ctype:
            return ""
        page = raw.decode("utf-8", errors="replace")
    except Exception as e:
        log.warning("Could not extract article text from %s: %s", host, e)
        return ""
    parser = _HTMLTextExtractor(only_paragraphs=True)
    try:
        parser.feed(page)
    except Exception:
        return ""
    chunks, seen = [], set()
    for candidate in parser.meta_descriptions + [p for p in parser.parts if p != "\n" and len(p) >= 45]:
        norm = norm_key(candidate)
        if not norm or norm in seen:
            continue
        seen.add(norm)
        chunks.append(re.sub(r"\s+", " ", candidate).strip())
        if sum(len(c) for c in chunks) >= max_chars:
            break
    return " ".join(chunks)[:max_chars].strip()


def gather_story_evidence(story):
    """Build verified source text from summary/show notes + fetched article content."""
    summary = (story.get("summary") or "").strip()
    if not story.get("direct_url", True):
        return summary
    if len(summary) >= 600:
        return summary[:MAX_EVIDENCE_CHARS]
    article_text = extract_article_text(story.get("link", ""))
    if not article_text:
        return summary
    if not summary:
        return article_text[:MAX_EVIDENCE_CHARS]
    if summary[:80].lower() in article_text.lower():
        return article_text[:MAX_EVIDENCE_CHARS]
    return f"{summary}\n{article_text}"[:MAX_EVIDENCE_CHARS].strip()


def rank_candidates(social_stories, rss_stories, category):
    """Combine last30days-skill trends with credible RSS verification, deduping cleanly."""
    merged, seen_titles, seen_urls = [], set(), set()
    for story in list(social_stories) + list(rss_stories):
        tkey = norm_key(story["title"])
        if not tkey or tkey in seen_titles:
            continue
        if category != "podcast" and story["link"] in seen_urls:
            continue
        seen_titles.add(tkey)
        seen_urls.add(story["link"])
        merged.append(story)

    def sort_key(s):
        # Prioritize credible primary sources discovered via last30days-skill,
        # then credible tier-1/2 verified RSS items, then remaining social discoveries.
        is_social = 0 if s.get("origin") == "last30days-skill" else 1
        credible = 0 if s.get("credible_url") else 1
        rich = 0 if len(s.get("summary") or "") >= MIN_EVIDENCE_CHARS else 1
        return (credible, s.get("tier", 3), is_social if credible == 0 else 1, rich, -float(s.get("engagement_score", 0)), -len(s.get("summary") or ""))

    merged.sort(key=sort_key)
    return merged


def save_research_report(out_dir, report_data):
    """Persist honest research report JSON (source statuses, URLs, candidates) for auditing."""
    out_path = Path(out_dir) / "research.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report_data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    log.info("Saved research report to %s", out_path)
    return out_path


def research_category(category, out_dir=None, use_last30days=True):
    """Run full category research pipeline: last30days-skill + verified primary/RSS feeds."""
    feeds = PODCAST_FEEDS if category == "podcast" else FACTS_FEEDS
    max_bytes = 350_000 if category == "podcast" else 500_000
    l30 = run_last30days(category) if use_last30days else {
        "engine": "last30days-skill",
        "available": False,
        "source_status": {"last30days": "skipped-disabled"},
        "stories": [],
        "results": [],
    }
    rss_stories, feed_status = fetch_rss_stories(feeds, category=category, max_bytes=max_bytes)
    candidates = rank_candidates(l30.get("stories") or [], rss_stories, category)
    if not candidates:
        raise RuntimeError(f"No usable {category} candidates returned by last30days-skill or RSS feeds")

    report = {
        "category": category,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "last30days": {
            "available": l30.get("available", False),
            "schema_version": l30.get("schema_version"),
            "query": l30.get("query"),
            "window_days": l30.get("window_days"),
            "podcast_channels": l30.get("podcast_channels"),
            "source_status": l30.get("source_status") or {},
            "result_count": len(l30.get("stories") or []),
        },
        "rss_feed_status": feed_status,
        "total_candidates": len(candidates),
        "top_candidates": [
            {
                "title": c["title"],
                "source": c["source"],
                "origin": c.get("origin"),
                "url": c["link"],
                "tier": c.get("tier"),
                "engagement": c.get("engagement") or {},
            }
            for c in candidates[:15]
        ],
    }
    if out_dir:
        save_research_report(out_dir, report)
    log.info(
        "Research complete for [%s]: %d candidates (%d from last30days-skill, %d from RSS)",
        category,
        len(candidates),
        len(l30.get("stories") or []),
        len(rss_stories),
    )
    return candidates, report

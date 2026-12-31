import os
import re
import json
import time
import hashlib
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse, parse_qs, urlencode, urlunparse, quote_plus

import requests
import feedparser
from bs4 import BeautifulSoup
import gspread
from google.oauth2.service_account import Credentials
from youtube_transcript_api import YouTubeTranscriptApi
from google import genai
from google.genai import types

IST = timezone(timedelta(hours=5, minutes=30))
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 ISROSocialMonitor/11.0"
}

NOISE_PATTERNS = re.compile(
    r"\b(irctc|indian railways|train ticket|upsc coaching|admit card|sarkari|vacancy 202[67]|"
    r"astrology|horoscope|tarot|crypto|giveaway|airdrop)\b",
    re.IGNORECASE,
)

INDIA_SPACE_ANCHORS = re.compile(
    r"\b(isro|in-space|inspace|nsil|department of space|gaganyaan|chandrayaan|aditya-l1|"
    r"pslv|gslv|lvm3|sslv|nglv|navic|spadex|vyommitra|bharatiya antariksh|sriharikota|"
    r"kulasekarapattinam|ursc|vssc|sac ahmedabad|skyroot|agnikul|pixxel|dhruva space|"
    r"digantara|bellatrix|galaxeye|piersight|indian space)\b",
    re.IGNORECASE,
)

YOUTUBE_CHANNEL_IDS = [
    ("UCw5hEVOTfz_AfzsNFWyNlNg", "ISRO Official"),
    ("UC6-F5tO8uklgE9Zy8IvbdFw", "DD News"),
    ("UCZFMm1mMw0F81Z37aaEzTUA", "NDTV"),
    ("UCYPvAwZP8pZhSMW8qs7cVCw", "India Today"),
    ("UC_gUM8rL-Lrg6O3adPW9K1g", "WION"),
    ("UCt4t-jeY85JegMlZ-E5UWtA", "Aaj Tak / India Today Digital"),
]

SOCIAL_SITE_QUERIES = [
    ("X", 'site:x.com ("ISRO" OR "IN-SPACe" OR "NSIL" OR "Gaganyaan" OR "Chandrayaan")'),
    ("X", 'site:x.com ("PSLV" OR "GSLV" OR "LVM3" OR "SSLV" OR "NavIC" OR "SpaDeX" OR "Sriharikota")'),
    ("X", 'site:x.com ("Skyroot" OR "Agnikul" OR "Pixxel" OR "Dhruva Space" OR "Digantara")'),
    ("Facebook", 'site:facebook.com ("ISRO" OR "IN-SPACe" OR "Gaganyaan" OR "Sriharikota" OR "NSIL")'),
    ("Instagram", 'site:instagram.com ("ISRO" OR "Gaganyaan" OR "IN-SPACe" OR "Skyroot" OR "Agnikul")'),
    ("LinkedIn", 'site:linkedin.com/posts ("ISRO" OR "IN-SPACe" OR "NSIL" OR "Skyroot" OR "Agnikul" OR "Pixxel" OR "Dhruva Space")'),
]

GOOGLE_NEWS_QUERIES = [
    '("ISRO" OR "Department of Space" OR "IN-SPACe" OR "NSIL") when:1d',
    '("Gaganyaan" OR "Chandrayaan" OR "Sriharikota" OR "SpaDeX" OR "Bharatiya Antariksh") when:1d',
    '("Skyroot" OR "Agnikul" OR "Pixxel" OR "Dhruva Space" OR "Digantara") space when:2d',
]


def canonicalize_url(url: str) -> str:
    if not url:
        return ""
    url = url.strip()
    parsed = urlparse(url)
    netloc = parsed.netloc.lower().replace("www.", "").replace("twitter.com", "x.com")
    query_params = parse_qs(parsed.query)
    kept = {}
    for k, v in query_params.items():
        if k.lower() in ("v", "id", "story_fbid", "fbid"):
            kept[k] = v
    clean_query = urlencode(kept, doseq=True)
    clean_path = parsed.path.rstrip("/")
    return urlunparse((parsed.scheme or "https", netloc, clean_path, "", clean_query, ""))


def make_post_id(platform: str, url: str) -> str:
    canon = canonicalize_url(url)
    digest = hashlib.sha1(canon.encode("utf-8")).hexdigest()[:12].upper()
    prefix = re.sub(r"[^A-Z]", "", platform.upper())[:3] or "SOC"
    return f"{prefix}_{digest}"


def extract_username(platform: str, url: str, fallback_author: str = "") -> str:
    if fallback_author and fallback_author.lower() not in ("unknown", "none", ""):
        return fallback_author.lstrip("@").strip()[:45]
    path_parts = [p for p in urlparse(url).path.split("/") if p]
    if platform in ("X", "Instagram", "Facebook") and path_parts:
        if path_parts[0].lower() not in ("p", "reel", "reels", "watch", "posts", "share", "hashtag"):
            return path_parts[0].lstrip("@")[:45]
    if platform == "LinkedIn" and len(path_parts) >= 2:
        slug = path_parts[1].split("_")[0]
        return slug[:45]
    if platform == "Reddit":
        m = re.search(r"/r/([A-Za-z0-9_]+)", url)
        if m:
            return f"r/{m.group(1)}"
    return platform


def parse_entry_time(entry) -> datetime:
    now_ist = datetime.now(IST)
    for attr in ("published_parsed", "updated_parsed"):
        st = getattr(entry, attr, None)
        if st:
            dt_utc = datetime(*st[:6], tzinfo=timezone.utc)
            dt_ist = dt_utc.astimezone(IST)
            if dt_ist <= now_ist + timedelta(minutes=10):
                return dt_ist
    return now_ist


def is_mostly_english(text: str) -> bool:
    if not text:
        return False
    ascii_letters = sum(1 for c in text if ("a" <= c.lower() <= "z"))
    non_ascii = sum(1 for c in text if ord(c) > 127 and c.isalpha())
    return ascii_letters >= 15 and (non_ascii == 0 or ascii_letters / max(1, ascii_letters + non_ascii) >= 0.78)


def fetch_youtube_transcript(video_id: str) -> str:
    if not video_id:
        return ""
    try:
        ytt = YouTubeTranscriptApi()
        transcript = ytt.fetch(video_id, languages=["en", "en-IN"])
        text = " ".join(snippet.text for snippet in transcript)
        return re.sub(r"\s+", " ", text).strip()[:1800]
    except Exception:
        return ""


def collect_youtube_candidates() -> list:
    candidates = []
    cutoff = datetime.now(IST) - timedelta(hours=36)

    for ch_id, ch_name in YOUTUBE_CHANNEL_IDS:
        rss_url = f"https://www.youtube.com/feeds/videos.xml?channel_id={ch_id}"
        try:
            feed = feedparser.parse(requests.get(rss_url, headers=HEADERS, timeout=12).content)
            for e in feed.entries[:8]:
                title = getattr(e, "title", "").strip()
                summary = BeautifulSoup(getattr(e, "summary", ""), "html.parser").get_text(" ", strip=True)
                combined = f"{title} {summary}"
                if not INDIA_SPACE_ANCHORS.search(combined):
                    continue
                pub_ist = parse_entry_time(e)
                if pub_ist < cutoff:
                    continue
                link = getattr(e, "link", "")
                vid = getattr(e, "yt_videoid", "")
                candidates.append({
                    "platform": "YouTube",
                    "username": getattr(e, "author", ch_name),
                    "title": title,
                    "text": summary[:700],
                    "transcript": fetch_youtube_transcript(vid),
                    "url": link,
                    "published_ist": pub_ist,
                })
        except Exception as exc:
            print(f"[YT RSS Warn] {ch_name}: {exc}")

    yt_key = os.getenv("YOUTUBE_API_KEY", "").strip()
    if yt_key:
        published_after = (datetime.now(timezone.utc) - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ")
        api_url = (
            "https://www.googleapis.com/youtube/v3/search"
            f"?part=snippet&type=video&order=date&maxResults=12&relevanceLanguage=en"
            f"&publishedAfter={published_after}"
            f"&q={quote_plus('ISRO OR Gaganyaan OR IN-SPACe OR Skyroot OR Chandrayaan')}"
            f"&key={yt_key}"
        )
        try:
            resp = requests.get(api_url, timeout=12)
            if resp.status_code == 200:
                for item in resp.json().get("items", []):
                    vid = item.get("id", {}).get("videoId", "")
                    snip = item.get("snippet", {})
                    title = BeautifulSoup(snip.get("title", ""), "html.parser").get_text(" ", strip=True)
                    desc = snip.get("description", "")
                    if not INDIA_SPACE_ANCHORS.search(f"{title} {desc}"):
                        continue
                    pub_raw = snip.get("publishedAt", "")
                    try:
                        pub_ist = datetime.fromisoformat(pub_raw.replace("Z", "+00:00")).astimezone(IST)
                    except Exception:
                        pub_ist = datetime.now(IST)
                    candidates.append({
                        "platform": "YouTube",
                        "username": snip.get("channelTitle", "YouTube"),
                        "title": title,
                        "text": desc[:700],
                        "transcript": fetch_youtube_transcript(vid),
                        "url": f"https://www.youtube.com/watch?v={vid}",
                        "published_ist": pub_ist,
                    })
            else:
                print(f"[YT API Status {resp.status_code}] {resp.text[:200]}")
        except Exception as exc:
            print(f"[YT API Warn] {exc}")

    print(f"[Source] YouTube returned {len(candidates)} hits.")
    return candidates


def collect_bing_social_dorks() -> list:
    candidates = []
    cutoff = datetime.now(IST) - timedelta(hours=36)

    for platform, query in SOCIAL_SITE_QUERIES:
        rss_url = f"https://www.bing.com/search?q={quote_plus(query)}&format=rss"
        try:
            resp = requests.get(rss_url, headers=HEADERS, timeout=14)
            feed = feedparser.parse(resp.content)
            for e in feed.entries[:10]:
                link = getattr(e, "link", "").strip()
                if not link:
                    continue
                domain = urlparse(link).netloc.lower()
                if platform == "X" and not ("x.com" in domain or "twitter.com" in domain):
                    continue
                if platform == "Facebook" and "facebook.com" not in domain:
                    continue
                if platform == "Instagram" and "instagram.com" not in domain:
                    continue
                if platform == "LinkedIn" and "linkedin.com" not in domain:
                    continue

                raw_title = BeautifulSoup(getattr(e, "title", ""), "html.parser").get_text(" ", strip=True)
                snippet = BeautifulSoup(getattr(e, "summary", ""), "html.parser").get_text(" ", strip=True)
                pub_ist = parse_entry_time(e)
                if pub_ist < cutoff:
                    continue

                clean_title = re.sub(r"\s*[-|•]\s*(X|Twitter|Facebook|Instagram|LinkedIn).*$", "", raw_title, flags=re.I).strip()
                candidates.append({
                    "platform": platform,
                    "username": extract_username(platform, link),
                    "title": clean_title or snippet[:130],
                    "text": snippet[:800],
                    "transcript": "",
                    "url": link,
                    "published_ist": pub_ist,
                })
            time.sleep(1.0)
        except Exception as exc:
            print(f"[Bing RSS Warn] {platform}: {exc}")

    print(f"[Source] Bing Social RSS returned {len(candidates)} hits.")
    return candidates


def collect_reddit_candidates() -> list:
    candidates = []
    cutoff = datetime.now(IST) - timedelta(hours=36)
    reddit_headers = {
        "User-Agent": "linux:isro.social.monitor:v11.0 (by /u/isro_monitor_bot)"
    }
    feeds = [
        "https://www.reddit.com/r/ISRO/new/.rss",
        "https://www.reddit.com/search.rss?q=ISRO+OR+IN-SPACe+OR+Gaganyaan+OR+Skyroot&sort=new&t=day",
    ]
    for url in feeds:
        try:
            resp = requests.get(url, headers=reddit_headers, timeout=12)
            feed = feedparser.parse(resp.content)
            for e in feed.entries[:10]:
                title = getattr(e, "title", "").strip()
                summary = BeautifulSoup(getattr(e, "summary", ""), "html.parser").get_text(" ", strip=True)
                if not INDIA_SPACE_ANCHORS.search(f"{title} {summary}"):
                    continue
                pub_ist = parse_entry_time(e)
                if pub_ist < cutoff:
                    continue
                link = getattr(e, "link", "")
                author = getattr(e, "author", "").replace("/u/", "").strip()
                candidates.append({
                    "platform": "Reddit",
                    "username": author or extract_username("Reddit", link),
                    "title": title,
                    "text": summary[:700],
                    "transcript": "",
                    "url": link,
                    "published_ist": pub_ist,
                })
        except Exception as exc:
            print(f"[Reddit RSS Warn] {exc}")

    print(f"[Source] Reddit RSS returned {len(candidates)} hits.")
    return candidates


def collect_google_news_candidates() -> list:
    candidates = []
    cutoff = datetime.now(IST) - timedelta(hours=36)

    for q in GOOGLE_NEWS_QUERIES:
        rss_url = f"https://news.google.com/rss/search?q={quote_plus(q)}&hl=en-IN&gl=IN&ceid=IN:en"
        try:
            resp = requests.get(rss_url, headers=HEADERS, timeout=12)
            feed = feedparser.parse(resp.content)
            for e in feed.entries[:10]:
                raw_title = getattr(e, "title", "").strip()
                summary = BeautifulSoup(getattr(e, "summary", ""), "html.parser").get_text(" ", strip=True)
                if not INDIA_SPACE_ANCHORS.search(f"{raw_title} {summary}"):
                    continue
                pub_ist = parse_entry_time(e)
                if pub_ist < cutoff:
                    continue

                source_obj = getattr(e, "source", None)
                publisher = getattr(source_obj, "title", "") if source_obj else ""
                if not publisher and " - " in raw_title:
                    parts = raw_title.rsplit(" - ", 1)
                    raw_title, publisher = parts[0].strip(), parts[1].strip()

                link = getattr(e, "link", "").strip()
                candidates.append({
                    "platform": "Web / News",
                    "username": (publisher or "News Desk")[:45],
                    "title": raw_title,
                    "text": summary[:700],
                    "transcript": "",
                    "url": link,
                    "published_ist": pub_ist,
                })
        except Exception as exc:
            print(f"[GNews RSS Warn] {exc}")

    print(f"[Source] Google News RSS returned {len(candidates)} hits.")
    return candidates


def parse_gemini_json_list(raw_text: str) -> list:
    cleaned = (raw_text or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    parsed = json.loads(cleaned)
    if isinstance(parsed, list):
        return parsed
    if isinstance(parsed, dict):
        for val in parsed.values():
            if isinstance(val, list):
                return val
    return []


def verify_and_classify_with_gemini(batch: list) -> list:
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key or not batch:
        return []

    client = genai.Client(api_key=api_key)

    payload_items = []
    for idx, item in enumerate(batch):
        payload_items.append({
            "idx": idx,
            "platform": item["platform"],
            "username": item["username"],
            "hook_or_title": item["title"],
            "caption_or_snippet": item["text"],
            "spoken_video_transcript": item["transcript"] or "(No transcript available - judge from post text)",
            "published_ist": item["published_ist"].strftime("%Y-%m-%d %H:%M"),
        })

    now_ist = datetime.now(IST)
    if 6 <= now_ist.hour < 18:
        window_desc = f"Today {now_ist.strftime('%Y-%m-%d')} 06:00 IST to 18:00 IST"
    elif now_ist.hour >= 18:
        window_desc = f"Today {now_ist.strftime('%Y-%m-%d')} 18:00 IST to tomorrow 06:00 IST"
    else:
        prev_d = (now_ist - timedelta(days=1)).strftime("%Y-%m-%d")
        window_desc = f"{prev_d} 18:00 IST to {now_ist.strftime('%Y-%m-%d')} 06:00 IST"

    prompt = f"""
You are the senior editorial analyst for the DoS / ISRO V11 Social Media Monitoring Desk.
Active 12-hour main edition window: {window_desc}.

Evaluate each social media post below using ALL V11 rules:
1. STRICT RELEVANCE & ENGLISH GATE:
   - Must be substantively about ISRO, Department of Space (DoS), IN-SPACe, NSIL, Indian space missions/centres, or Indian private space startups (Skyroot, Agnikul, Pixxel, Dhruva Space, Digantara, etc.).
   - DROP unrelated foreign space news (generic NASA/SpaceX without concrete India link), Indian Railways ("IR") collisions, recruitment/exam/coaching posts, memes, or non-English posts.
2. CAPTION vs. VIDEO SUBSTANCE CHECK:
   - If `spoken_video_transcript` is present and contradicts a clickbait/alarmist caption (e.g., caption claims "delayed/failed" while spoken video positively explains routine tests), judge `tone` and `impact_analysis` from the ACTUAL VIDEO TRANSCRIPT substance, not the clickbait hook.
3. SECTION ASSIGNMENT (pick exact string):
   - "DoS / ISRO Major News" (in-window substantive DoS/ISRO/IN-SPACe/NSIL coverage)
   - "Space Startups" (in-window Indian private space companies, funding, launches, tech)
   - "Relevant Space News" (valid India-linked space posts from preceding 24h outside strict main window, or adjacent DRDO/bilateral/policy context)
4. THEME CLUSTER (pick exact string):
   - "Gaganyaan & Crew Safety"
   - "Propulsion & Launchers"
   - "Space Startups"
   - "DoS Policy & Governance"
   - "Satellites & Applications"
5. CHAIRMAN-LEVEL IMPACT ANALYSIS RULES:
   - `tone`: "Positive", "Neutral", or "Negative"
   - `impact_level`: "High Impact.", "Medium Impact.", or "Low Impact." (include period)
   - `impact_analysis`: 1 to 2 concise, exceptionally polite, mild, balanced, non-judgmental institutional sentences (e.g., "The post highlights...", "The video discusses...", "The update refers to..."). NEVER use the word "Chairman" and do not prescribe management commands here.
   - `clean_headline`: Faithful, clean verbatim post title/hook (max 150 chars, no hashtag spam).
   - `remarks_action`: Default to exact "Nil action." unless a clear factual error warrants "Suggested action: The reported technical claim may be verified against official ISRO information."

Return ONLY a valid JSON array of objects with keys:
`idx` (int), `keep` (bool), `section` (str), `theme` (str), `clean_headline` (str), `tone` (str), `impact_level` (str), `impact_analysis` (str), `remarks_action` (str).

CANDIDATES:
{json.dumps(payload_items, ensure_ascii=False)}
"""

    for model_name in ("gemini-3.5-flash-lite", "gemini-3.8-flash", "gemini-2.5-flash-lite"):
        try:
            resp = client.models.generate_content(
                model=model_name,
                contents=prompt,
                config=types.GenerateContentConfig(
                    temperature=0.1,
                    response_mime_type="application/json",
                ),
            )
            parsed = parse_gemini_json_list(resp.text or "[]")
            kept = sum(1 for v in parsed if isinstance(v, dict) and v.get("keep"))
            print(f"[Gemini {model_name} OK] Evaluated {len(batch)} -> Approved {kept}.")
            return parsed
        except Exception as exc:
            print(f"[Gemini {model_name} Warn] {exc}")
            time.sleep(2)
    return []


def main():
    sheet_id = os.environ["SHEET_ID"].strip()
    sa_info = json.loads(os.environ["GCP_SA_KEY"])

    scopes = [
        "[https://www.googleapis.com/auth/spreadsheets](https://www.googleapis.com/auth/spreadsheets)",
        "[https://www.googleapis.com/auth/drive](https://www.googleapis.com/auth/drive)",
    ]
    creds = Credentials.from_service_account_info(sa_info, scopes=scopes)
    gc = gspread.authorize(creds)
    sh = gc.open_by_key(sheet_id)

    dash_ws = sh.worksheet("Dashboard")
    live_ws = sh.worksheet("Live_Feed")
    arch_ws = sh.worksheet("Archive")

    seen_ids = set()
    seen_urls = set()
    for ws in (live_ws, arch_ws):
        rows = ws.get_all_values()
        for r in rows[1:]:
            if len(r) >= 7 and r[0].strip():
                seen_ids.add(r[0].strip())
                seen_urls.add(canonicalize_url(r[6]))

    print(f"Loaded {len(seen_ids)} existing Post IDs across Live_Feed + Archive.")

    raw_candidates = []
    raw_candidates.extend(collect_youtube_candidates())
    raw_candidates.extend(collect_reddit_candidates())
    raw_candidates.extend(collect_bing_social_dorks())
    raw_candidates.extend(collect_google_news_candidates())

    filtered = []
    for c in raw_candidates:
        canon_url = canonicalize_url(c["url"])
        pid = make_post_id(c["platform"], canon_url)
        if not canon_url or pid in seen_ids or canon_url in seen_urls:
            continue
        combined_txt = f"{c['title']} {c['text']}"
        if NOISE_PATTERNS.search(combined_txt):
            continue
        if not is_mostly_english(combined_txt):
            continue
        c["post_id"] = pid
        c["canon_url"] = canon_url
        seen_ids.add(pid)
        seen_urls.add(canon_url)
        filtered.append(c)

    print(f"Collected {len(raw_candidates)} raw hits -> {len(filtered)} new unique English candidates.")

    approved_rows = []
    for i in range(0, min(len(filtered), 24), 8):
        chunk = filtered[i : i + 8]
        verdicts = verify_and_classify_with_gemini(chunk)
        verdict_map = {int(v.get("idx")): v for v in verdicts if isinstance(v, dict) and v.get("idx") is not None}

        for idx, item in enumerate(chunk):
            v = verdict_map.get(idx)
            if not v or not v.get("keep"):
                continue

            section = v.get("section", "Relevant Space News")
            if section not in ("DoS / ISRO Major News", "Space Startups", "Relevant Space News"):
                section = "Relevant Space News"

            tone = v.get("tone", "Neutral")
            if tone not in ("Positive", "Neutral", "Negative"):
                tone = "Neutral"

            imp_lvl = v.get("impact_level", "Medium Impact.")
            if imp_lvl not in ("High Impact.", "Medium Impact.", "Low Impact."):
                imp_lvl = "Medium Impact."

            approved_rows.append([
                item["post_id"],
                section,
                v.get("theme", "DoS Policy & Governance"),
                item["platform"],
                item["username"],
                v.get("clean_headline", item["title"])[:180],
                item["canon_url"],
                item["published_ist"].strftime("%Y-%m-%d %H:%M"),
                tone,
                imp_lvl,
                v.get("impact_analysis", "The post highlights a reported development relevant to India's space sector."),
                v.get("remarks_action", "Nil action."),
            ])
        time.sleep(4)

    if approved_rows:
        live_ws.append_rows(approved_rows, value_input_option="USER_ENTERED")
        print(f"Appended {len(approved_rows)} verified rows to Live_Feed.")
    else:
        print("No new qualifying rows in this 15-min cycle.")

    now_str = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")
    dash_ws.update_acell("N1", now_str)
    print(f"Updated Dashboard N1 Last Crawl timestamp -> {now_str} IST.")


if __name__ == "__main__":
    main()

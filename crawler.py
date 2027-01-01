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
from youtube_transcript_api import YouTubeTranscriptApi
from google import genai
from google.genai import types

HTTPS = "https" + "://"
IST = timezone(timedelta(hours=5, minutes=30))
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 ISROSocialMonitor/11.0"
}

ALLOWED_PLATFORMS = {"X", "YouTube", "Reddit", "LinkedIn", "Instagram", "Facebook"}
ALLOWED_SOCIAL_DOMAINS = (
    "x.com",
    "twitter.com",
    "youtube.com",
    "youtu.be",
    "reddit.com",
    "linkedin.com",
    "instagram.com",
    "facebook.com",
)

# Block major digital/TV news media channels if they appear on YouTube or social shares
NEWS_OUTLET_HANDLES = re.compile(
    r"\b(ndtv|india today|aaj tak|wion|times now|republic world|the hindu|indian express|"
    r"hindustan times|business standard|businessline|economic times|mint|livemint|"
    r"moneycontrol|firstpost|zee news|abp news|cnn-news18|news18|the print|the wire|"
    r"deccan herald|the tribune|magzter|businessworld|pib india|dd news)\b",
    re.IGNORECASE,
)

NOISE_PATTERNS = re.compile(
    r"\b(irctc|indian railways|train ticket|upsc coaching|admit card|sarkari|vacancy 202[678]|"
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

# Official space agency & dedicated space-creator YouTube channels (NO TV news channels)
YOUTUBE_CHANNEL_IDS = [
    ("UCw5hEVOTfz_AfzsNFWyNlNg", "ISRO Official"),
    ("UCd2ad-6F7K4K9g5w3f2X9vA", "Gareeb Scientist"),
]

SOCIAL_SITE_QUERIES = [
    ("X", 'site:x.com ("ISRO" OR "IN-SPACe" OR "NSIL" OR "Gaganyaan" OR "Chandrayaan")'),
    ("X", 'site:x.com ("PSLV" OR "GSLV" OR "LVM3" OR "SSLV" OR "NavIC" OR "SpaDeX" OR "Sriharikota")'),
    ("X", 'site:x.com ("Skyroot" OR "Agnikul" OR "Pixxel" OR "Dhruva Space" OR "Digantara" OR "Bellatrix" OR "GalaxEye")'),
    ("Facebook", 'site:facebook.com ("ISRO" OR "IN-SPACe" OR "Gaganyaan" OR "Sriharikota" OR "NSIL" OR "Skyroot")'),
    ("Instagram", 'site:instagram.com ("ISRO" OR "Gaganyaan" OR "IN-SPACe" OR "Skyroot" OR "Agnikul" OR "Chandrayaan")'),
    ("LinkedIn", 'site:linkedin.com/posts ("ISRO" OR "IN-SPACe" OR "NSIL" OR "Skyroot" OR "Agnikul" OR "Pixxel" OR "Dhruva Space" OR "Digantara")'),
    ("LinkedIn", 'site:linkedin.com/pulse ("ISRO" OR "IN-SPACe" OR "Indian Space" OR "Gaganyaan")'),
    ("Reddit", 'site:reddit.com/r/ISRO ("ISRO" OR "Gaganyaan" OR "PSLV" OR "GSLV" OR "LVM3" OR "SSLV" OR "Skyroot" OR "Agnikul")'),
]


def canonicalize_url(url: str) -> str:
    if not url:
        return ""
    url = url.strip()
    if url.startswith("[") and "](" in url and url.endswith(")"):
        url = url.split("](", 1)[1][:-1].strip()
    parsed = urlparse(url)
    netloc = parsed.netloc.lower().replace("www.", "").replace("m.", "").replace("twitter.com", "x.com")
    query_params = parse_qs(parsed.query)
    kept = {}
    for k, v in query_params.items():
        if k.lower() in ("v", "id", "story_fbid", "fbid"):
            kept[k] = v
    clean_query = urlencode(kept, doseq=True)
    clean_path = parsed.path.rstrip("/")
    return urlunparse((parsed.scheme or "https", netloc, clean_path, "", clean_query, ""))


def is_pure_social_url(url: str) -> bool:
    if not url:
        return False
    netloc = urlparse(url).netloc.lower().replace("www.", "").replace("m.", "")
    return any(netloc == dom or netloc.endswith("." + dom) for dom in ALLOWED_SOCIAL_DOMAINS)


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
        if path_parts[0].lower() not in ("p", "reel", "reels", "watch", "posts", "share", "hashtag", "explore"):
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
        rss_url = f"{HTTPS}www.youtube.com/feeds/videos.xml?channel_id={ch_id}"
        try:
            resp = requests.get(rss_url, headers=HEADERS, timeout=12)
            if resp.status_code != 200:
                continue
            feed = feedparser.parse(resp.content)
            for e in feed.entries[:8]:
                title = getattr(e, "title", "").strip()
                summary = BeautifulSoup(getattr(e, "summary", ""), "html.parser").get_text(" ", strip=True)
                author = getattr(e, "author", ch_name)
                if NEWS_OUTLET_HANDLES.search(author):
                    continue
                if not INDIA_SPACE_ANCHORS.search(f"{title} {summary}"):
                    continue
                pub_ist = parse_entry_time(e)
                if pub_ist < cutoff:
                    continue
                link = getattr(e, "link", "")
                vid = getattr(e, "yt_videoid", "")
                candidates.append({
                    "platform": "YouTube",
                    "username": author,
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
        published_after = (datetime.now(timezone.utc) - timedelta(hours=36)).strftime("%Y-%m-%dT%H:%M:%SZ")
        yt_queries = [
            "ISRO OR Gaganyaan OR Chandrayaan OR Sriharikota",
            "IN-SPACe OR Skyroot OR Agnikul OR Pixxel OR Dhruva Space",
        ]
        for q in yt_queries:
            api_url = (
                f"{HTTPS}www.googleapis.com/youtube/v3/search"
                f"?part=snippet&type=video&order=date&maxResults=15&relevanceLanguage=en"
                f"&publishedAfter={published_after}"
                f"&q={quote_plus(q)}"
                f"&key={yt_key}"
            )
            try:
                resp = requests.get(api_url, timeout=12)
                if resp.status_code == 200:
                    for item in resp.json().get("items", []):
                        vid = item.get("id", {}).get("videoId", "")
                        snip = item.get("snippet", {})
                        ch_title = snip.get("channelTitle", "YouTube").strip()
                        # Skip traditional digital/TV news outlets on YouTube
                        if NEWS_OUTLET_HANDLES.search(ch_title):
                            continue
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
                            "username": ch_title,
                            "title": title,
                            "text": desc[:700],
                            "transcript": fetch_youtube_transcript(vid),
                            "url": f"{HTTPS}www.youtube.com/watch?v={vid}",
                            "published_ist": pub_ist,
                        })
                else:
                    print(f"[YT API Status {resp.status_code}] {resp.text[:200]}")
            except Exception as exc:
                print(f"[YT API Warn] {exc}")

    print(f"[Source] YouTube (non-news social channels) returned {len(candidates)} hits.")
    return candidates


def collect_bing_social_dorks() -> list:
    candidates = []
    cutoff = datetime.now(IST) - timedelta(hours=36)

    for platform, query in SOCIAL_SITE_QUERIES:
        rss_url = f"{HTTPS}www.bing.com/search?q={quote_plus(query)}&format=rss"
        try:
            resp = requests.get(rss_url, headers=HEADERS, timeout=14)
            feed = feedparser.parse(resp.content)
            for e in feed.entries[:12]:
                link = getattr(e, "link", "").strip()
                if not link or not is_pure_social_url(link):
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
                if platform == "Reddit" and "reddit.com" not in domain:
                    continue

                username = extract_username(platform, link)
                if NEWS_OUTLET_HANDLES.search(username):
                    continue

                raw_title = BeautifulSoup(getattr(e, "title", ""), "html.parser").get_text(" ", strip=True)
                snippet = BeautifulSoup(getattr(e, "summary", ""), "html.parser").get_text(" ", strip=True)
                if NEWS_OUTLET_HANDLES.search(raw_title.split(":")[0]):
                    continue

                pub_ist = parse_entry_time(e)
                if pub_ist < cutoff:
                    continue

                clean_title = re.sub(
                    r"\s*[-|•]\s*(X|Twitter|Facebook|Instagram|LinkedIn|Reddit).*$",
                    "",
                    raw_title,
                    flags=re.I,
                ).strip()
                candidates.append({
                    "platform": platform,
                    "username": username,
                    "title": clean_title or snippet[:130],
                    "text": snippet[:800],
                    "transcript": "",
                    "url": link,
                    "published_ist": pub_ist,
                })
            time.sleep(0.9)
        except Exception as exc:
            print(f"[Bing Social RSS Warn] {platform}: {exc}")

    print(f"[Source] Bing Social RSS returned {len(candidates)} hits.")
    return candidates


def collect_reddit_candidates() -> list:
    candidates = []
    cutoff = datetime.now(IST) - timedelta(hours=36)
    reddit_headers = {
        "User-Agent": "linux:isro.social.monitor:v11.0 (by /u/isro_monitor_bot)"
    }
    feeds = [
        f"{HTTPS}www.reddit.com/r/ISRO/new/.rss",
        f"{HTTPS}www.reddit.com/r/IndianSpaceProgram/new/.rss",
        f"{HTTPS}www.reddit.com/search.rss?q=ISRO+OR+IN-SPACe+OR+Gaganyaan+OR+Skyroot+OR+Agnikul&sort=new&t=week",
    ]
    for url in feeds:
        try:
            resp = requests.get(url, headers=reddit_headers, timeout=12)
            feed = feedparser.parse(resp.content)
            for e in feed.entries[:12]:
                link = getattr(e, "link", "").strip()
                if not is_pure_social_url(link):
                    continue
                title = getattr(e, "title", "").strip()
                summary = BeautifulSoup(getattr(e, "summary", ""), "html.parser").get_text(" ", strip=True)
                if not INDIA_SPACE_ANCHORS.search(f"{title} {summary}"):
                    continue
                pub_ist = parse_entry_time(e)
                if pub_ist < cutoff:
                    continue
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
1. PURE SOCIAL MEDIA & RELEVANCE GATE (CRITICAL):
   - ONLY keep genuine social media posts/videos/threads from official space handles, startups, researchers, engineers, creators, industry observers, or community discussions on X, YouTube, Reddit, LinkedIn, Instagram, or Facebook.
   - DROP any syndicated digital news outlet / newspaper / TV news media post (e.g., NDTV, India Today, Times of India, Business Standard, The Hindu, New Indian Express, Magzter, PIB press clippings, etc.).
   - Must be in English and substantively about ISRO, Department of Space (DoS), IN-SPACe, NSIL, Indian space missions/centres, or Indian private space startups (Skyroot, Agnikul, Pixxel, Dhruva Space, Digantara, Bellatrix, GalaxEye, PierSight, etc.).
   - DROP unrelated foreign space news without a concrete India link, Indian Railways ("IR") collisions, coaching/recruitment spam, or memes.
2. CAPTION vs. VIDEO SUBSTANCE CHECK:
   - If `spoken_video_transcript` is present and contradicts a clickbait/alarmist caption, judge `tone` and `impact_analysis` from the ACTUAL VIDEO TRANSCRIPT substance.
3. SECTION ASSIGNMENT (pick exact string):
   - "DoS / ISRO Major News" (in-window substantive DoS/ISRO/IN-SPACe/NSIL social posts)
   - "Space Startups" (in-window Indian private space companies, founders, funding, launches, tech posts)
   - "Relevant Space News" (valid India-linked social media posts/threads from preceding 24-36h or broader space community analysis)
4. THEME CLUSTER (pick exact string):
   - "Gaganyaan & Crew Safety"
   - "Propulsion & Launchers"
   - "Space Startups"
   - "DoS Policy & Governance"
   - "Satellites & Applications"
5. IMPACT ANALYSIS RULES:
   - `tone`: "Positive", "Neutral", or "Negative"
   - `impact_level`: "High Impact.", "Medium Impact.", or "Low Impact." (include period)
   - `impact_analysis`: 1 to 2 concise, polite, mild, balanced, non-judgmental institutional sentences (e.g., "The post highlights...", "The video discusses...", "The thread refers to..."). NEVER use the word "Chairman" and never say "The news report" or "The article".
   - `clean_headline`: Faithful, clean verbatim social post title/hook (max 150 chars, no hashtag spam).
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
            print(f"[Gemini {model_name} OK] Evaluated {len(batch)} social items -> Approved {kept}.")
            return parsed
        except Exception as exc:
            print(f"[Gemini {model_name} Warn] {exc}")
            time.sleep(2)
    return []


def main():
    sheet_id = os.environ["SHEET_ID"].strip()
    sa_info = json.loads(os.environ["GCP_SA_KEY"])

    gc = gspread.service_account_from_dict(sa_info)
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

    # Pure social media collectors ONLY (no Google News / no web articles)
    raw_candidates = []
    raw_candidates.extend(collect_youtube_candidates())
    raw_candidates.extend(collect_reddit_candidates())
    raw_candidates.extend(collect_bing_social_dorks())

    filtered = []
    for c in raw_candidates:
        if c["platform"] not in ALLOWED_PLATFORMS:
            continue
        canon_url = canonicalize_url(c["url"])
        if not canon_url or not is_pure_social_url(canon_url):
            continue
        pid = make_post_id(c["platform"], canon_url)
        if pid in seen_ids or canon_url in seen_urls:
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

    print(f"Collected {len(raw_candidates)} raw social hits -> {len(filtered)} new unique pure-social candidates.")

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
        print(f"Appended {len(approved_rows)} verified pure-social rows to Live_Feed.")
    else:
        print("No new qualifying social media posts in this 15-min cycle.")

    now_str = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")
    dash_ws.update_acell("N1", now_str)
    print(f"Updated Dashboard N1 Last Crawl timestamp -> {now_str} IST.")


if __name__ == "__main__":
    main()

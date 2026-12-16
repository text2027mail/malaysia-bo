import asyncio
import aiohttp
import requests
import json
import os
import base64
import re
import random
import difflib
from urllib.parse import quote
from datetime import datetime, date, timedelta
from zoneinfo import ZoneInfo
from collections import defaultdict
from tqdm import tqdm
import xml.etree.ElementTree as ET
from bs4 import BeautifulSoup

print("📦 Imports loaded successfully")

# ================= CONFIGURATION =================
GITHUB_TOKEN = os.getenv("GH_PAT")
if not GITHUB_TOKEN:
    raise EnvironmentError("Environment variable GH_PAT is not set")

REPO_OWNER = os.getenv("REPO_OWNER", "text2027mail")
REPO_NAME = os.getenv("REPO_NAME", "malaysiabo2026")

CONCURRENCY_SHOWTIMES = int(os.getenv("CONCURRENCY_SHOWTIMES", "6"))
CONCURRENCY_SEATMAPS = int(os.getenv("CONCURRENCY_SEATMAPS", "12"))
REQUEST_TIMEOUT = int(os.getenv("REQUEST_TIMEOUT", "12"))
MAX_RETRIES = int(os.getenv("MAX_RETRIES", "2"))
DAYS_AHEAD = int(os.getenv("DAYS_AHEAD", "0"))
TARGET_DATE_OVERRIDE = os.getenv("TARGET_DATE", "").strip()
OUTPUT_DIR = os.getenv("OUTPUT_DIR", "my-boxoffice").strip() or "my-boxoffice"     # ← NEW (1/3)
ENABLE_ADVANCE_SEED = os.getenv("ENABLE_ADVANCE_SEED", "true").lower() in ("1", "true", "yes")  # ← NEW (2/3)

# ─── TRACK KEYWORDS (single source of truth — add/remove here) ───
# Any movie whose title contains any of these phrases (case-insensitive substring)
# is tracked regardless of language. e.g. "Avengers Doomsday", "Avengers Endgame Encore".
TRACK_KEYWORDS = ["doomsday", "avengers"]

# Derive mode for logging (env override allowed)
MODE = os.getenv("MODE", "").strip()
if not MODE:
    if OUTPUT_DIR == "my-boxoffice":
        MODE = "boxoffice"
    elif OUTPUT_DIR == "my-advance":
        MODE = "advance"
    else:
        MODE = "custom"

# Optional manual pin/override list (merged on top of auto-discovered Indian movies)
EXTRA_MOVIES = []

# Titles to ignore even if fuzzy matching flags them
# NOTE: keyword-tracked titles (see TRACK_KEYWORDS) bypass this list.
EXCLUDE_TITLES = {
    "spiderman brand new day",
    "spider man brand new day",
}


def matches_track_keyword(title: str) -> bool:
    """Return True if title contains any TRACK_KEYWORDS phrase (case-insensitive substring)."""
    tl = (title or "").lower()
    return any(kw.lower() in tl for kw in TRACK_KEYWORDS)


# ================= INDIAN MOVIE AUTO-DETECTION RULES =================
INDIAN_LANGUAGES = {
    "tamil": "Tamil", "tam": "Tamil", "ta": "Tamil",
    "hindi": "Hindi", "hin": "Hindi", "hi": "Hindi",
    "telugu": "Telugu", "tel": "Telugu", "te": "Telugu",
    "malayalam": "Malayalam", "mly": "Malayalam", "ml": "Malayalam",
    "kannada": "Kannada", "kan": "Kannada", "kn": "Kannada",
    "punjabi": "Punjabi", "panjabi": "Punjabi", "pun": "Punjabi",
    "marathi": "Marathi", "bengali": "Bengali", "bangla": "Bengali",
    "gujarati": "Gujarati", "bhojpuri": "Bhojpuri", "tulu": "Tulu",
    "konkani": "Konkani", "odia": "Odia", "oriya": "Odia", "assamese": "Assamese",
}

NON_INDIAN_LANGUAGES = {
    "malay", "bahasa melayu", "bahasa malaysia", "bm", "melayu",
    "english", "eng", "cantonese", "can", "mandarin", "man", "chinese", "chi",
    "hokkien", "teo", "japanese", "jpn", "korean", "kor", "thai", "tha",
    "indonesian", "ind", "indo", "indonesia", "vietnamese", "tagalog", "filipino",
    "arabic", "french", "frn", "spanish",
}

INDIAN_TITLE_HINTS = [
    "jailer", "sardar", "pushpa", "kgf", "kalki", "salaar", "leo", "vikram",
    "coolie", "vettaiyan", "kantara", "mirzapur", "devara",
]

TITLE_LANG_TAG_RE = re.compile(
    r"[\(\[\-\|]\s*(tamil|hindi|telugu|malayalam|kannada|punjabi|marathi|bengali|tam|hin|tel|mly)\b[^\)\]]*[\)\]]?",
    re.IGNORECASE,
)

FORMAT_TOKENS_RE = re.compile(
    r"\b(imax|4dx|d-?box|dolby\s*atmos|atmos|onyx|indulge|deluxe|beanie|2d|3d|4k|re-?run|infinity\s*vision|screenx|perdana|classic|flexound)\b",
    re.IGNORECASE,
)


def normalize_language(raw_lang: str, title: str = "") -> str:
    candidates = []
    if raw_lang:
        candidates.extend(re.split(r"[,/|&]+", str(raw_lang)))
    for m in TITLE_LANG_TAG_RE.finditer(title or ""):
        candidates.append(m.group(1))
    for pm in re.finditer(r"\(([^)]+)\)|\[([^\]]+)\]", title or ""):
        inner = (pm.group(1) or pm.group(2) or "").strip()
        if inner:
            candidates.extend(re.split(r"[,/|&]+", inner))
    for cand in candidates:
        token = re.sub(r"[^a-z]", "", cand.strip().lower())
        if not token:
            continue
        if token in ("malay", "bahasamelayu", "bahasamalaysia", "bm", "melayu"):
            return "Malay"
        if token in ("ind", "indo", "indonesian", "indonesia"):
            return "Indonesian"
        if token in INDIAN_LANGUAGES:
            return INDIAN_LANGUAGES[token]
        if token in NON_INDIAN_LANGUAGES:
            return cand.strip().title()
    combined = f"{raw_lang or ''} {title or ''}".lower()
    for key, canonical in INDIAN_LANGUAGES.items():
        if len(key) >= 4 and re.search(rf"\b{re.escape(key)}\b", combined):
            return canonical
    cleaned = (raw_lang or "").strip()
    return cleaned if cleaned else "Unknown"


def normalize_title_key(title: str) -> str:
    t = (title or "").lower()
    t = re.sub(r"\s+(?:13|16|18|p12|p13|u|18sg|18pl)\s*$", "", t, flags=re.IGNORECASE)
    t = TITLE_LANG_TAG_RE.sub(" ", t)
    t = re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", t)
    t = FORMAT_TOKENS_RE.sub(" ", t)
    t = re.sub(r"\b(encore|dubbed|sub|subtitled|my|malaysia|the movie|rerun)\b", " ", t)
    t = re.sub(r"[^a-z0-9\s]", " ", t)
    t = re.sub(r"\s+(?:13|16|18|p12|p13|u)\s*$", "", t)
    t = re.sub(r"\s+", " ", t).strip()
    return t


def clean_display_title(title: str) -> str:
    t = re.sub(r"\s+", " ", (title or "")).strip()
    t = re.sub(r"\s+(?:13|16|18|P12|P13|U)$", "", t, flags=re.IGNORECASE).strip()
    t = TITLE_LANG_TAG_RE.sub("", t).strip(" -|/")
    return t or "Unknown"


def is_indian_movie(title: str, raw_language: str = "", chain: str = "") -> tuple[bool, str, str]:
    title_norm = normalize_title_key(title)
    if not title_norm or title_norm in EXCLUDE_TITLES:
        return False, normalize_language(raw_language, title), "excluded"
    lang = normalize_language(raw_language, title)
    if lang in set(INDIAN_LANGUAGES.values()):
        return True, lang, f"language:{lang}"
    if lang.lower() in NON_INDIAN_LANGUAGES:
        if TITLE_LANG_TAG_RE.search(title or ""):
            extracted = normalize_language("", title)
            if extracted in set(INDIAN_LANGUAGES.values()):
                return True, extracted, f"title_lang_tag:{extracted}"
        return False, lang, f"non_indian_language:{lang}"
    for hint in INDIAN_TITLE_HINTS:
        if re.search(rf"\b{re.escape(hint)}\b", title_norm):
            return True, lang if lang != "Unknown" else "Indian", f"title_hint:{hint}"
    return False, lang, "not_matched"


# ================= HELPERS =================
def to_fst_date(d: date) -> str: return d.strftime("%d-%m-%Y")
def to_tgv_date(d: date) -> str: return d.strftime("%Y-%m-%d")
def to_gsc_date(d: date) -> str: return d.strftime("%Y-%m-%d")


def get_random_user_agent() -> str:
    uas = [
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Safari/605.1.15",
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    ]
    return random.choice(uas)


def get_gsc_ids(movie: dict) -> list[str]:
    raw_ids = movie.get("gscIds")
    if raw_ids is None: raw_ids = movie.get("gscId")
    if raw_ids is None: return []
    if isinstance(raw_ids, (str, int)): raw_ids = [raw_ids]
    normalized, seen = [], set()
    for value in raw_ids:
        if value is None: continue
        for part in str(value).split(","):
            gsc_id = part.strip()
            if gsc_id and gsc_id not in seen:
                seen.add(gsc_id)
                normalized.append(gsc_id)
    return normalized


async def request_with_retry(session: aiohttp.ClientSession, method: str, url: str, **kwargs):
    kwargs.setdefault("timeout", aiohttp.ClientTimeout(total=REQUEST_TIMEOUT))
    last_err = None
    for attempt in range(MAX_RETRIES + 1):
        try:
            async with session.request(method, url, **kwargs) as resp:
                text = await resp.text()
                if resp.status in (429, 500, 502, 503, 504) and attempt < MAX_RETRIES:
                    last_err = f"HTTP {resp.status}"
                    await asyncio.sleep((0.4 * (2 ** attempt)) + random.uniform(0.05, 0.25))
                    continue
                return resp.status, text
        except Exception as e:
            last_err = str(e)
            if attempt < MAX_RETRIES:
                await asyncio.sleep((0.35 * (2 ** attempt)) + random.uniform(0.05, 0.25))
    return None, last_err


# ================= GITHUB HELPERS =================
def github_get_file(path: str):
    url = f"https://api.github.com/repos/{REPO_OWNER}/{REPO_NAME}/contents/{path}"
    headers = {"Authorization": f"token {GITHUB_TOKEN}"}
    resp = requests.get(url, headers=headers, timeout=20)
    if resp.status_code == 200:
        data = resp.json()
        content = base64.b64decode(data["content"]).decode("utf-8")
        return content, data["sha"]
    elif resp.status_code == 404:
        return None, None
    else:
        raise Exception(f"GitHub GET error {resp.status_code}: {resp.text}")


def github_put_file(path: str, content: str, sha=None):
    url = f"https://api.github.com/repos/{REPO_OWNER}/{REPO_NAME}/contents/{path}"
    headers = {"Authorization": f"token {GITHUB_TOKEN}"}
    payload = {
        "message": f"Update {path}",
        "content": base64.b64encode(content.encode("utf-8")).decode("utf-8"),
        "sha": sha,
    }
    resp = requests.put(url, headers=headers, json=payload, timeout=25)
    if resp.status_code in (200, 201):
        return True
    else:
        raise Exception(f"GitHub PUT error {resp.status_code}: {resp.text}")


# ================= LOAD / SAVE DATA =================
def load_boxoffice_file(date_obj: date, dir_override: str = None):     # ← CHANGED (2/3)
    """Load a shows file from a given directory. JSON schema is unchanged."""
    dir_name = dir_override or OUTPUT_DIR
    year = date_obj.strftime("%Y")
    filename = date_obj.strftime("%d-%m.json")
    path = f"{dir_name}/{year}/{filename}"
    content, _ = github_get_file(path)
    if content is None:
        return []
    try:
        data = json.loads(content)
        if "shows" in data and isinstance(data["shows"], list):
            show_dicts = []
            for arr in data["shows"]:
                if len(arr) >= 15:
                    show_dicts.append({
                        "showtime_id": arr[0],
                        "date": arr[1],
                        "chain": arr[2],
                        "movie_title": arr[3],
                        "movie_id": arr[4],
                        "theatre": arr[5],
                        "city": arr[6],
                        "state": arr[7],
                        "format": arr[8],
                        "language": arr[9],
                        "totalSeatSold": arr[10],
                        "totalSeatCount": arr[11],
                        "occupancy": arr[12],
                        "adultTicketPrice": arr[13],
                        "grossRevenueMYR": arr[14],
                    })
            return show_dicts
    except Exception as e:
        print(f"⚠️ Failed to parse boxoffice file {path}: {e}")
    return []


# ================= PER-MOVIE LOGS (NEW 3/3) =================
def save_per_movie_logs(date_obj: date, unique_shows: list, mode: str):
    """Save per-movie, per-date log snapshots. Appends one entry per movie per run."""
    if not unique_shows:
        return

    movie_stats = defaultdict(lambda: {
        "movie_id": "",
        "language": "Unknown",
        "total_gross": 0.0,
        "total_shows": 0,
        "tickets_sold": 0,
        "total_capacity": 0,
        "venues": set(),
        "chains": defaultdict(lambda: {
            "shows": 0, "tickets": 0, "capacity": 0, "gross": 0.0, "venues": set(),
        }),
    })

    for s in unique_shows:
        if "error" in s:
            continue
        movie = str(s.get("movie_title") or "Unknown")
        chain = str(s.get("chain") or "Unknown")
        theatre = str(s.get("theatre") or "")
        sold = int(s.get("totalSeatSold") or 0)
        capacity = int(s.get("totalSeatCount") or 0)
        gross = float(s.get("grossRevenueMYR") or 0.0)
        lang = str(s.get("language") or "Unknown")

        m = movie_stats[movie]
        if not m["movie_id"] and s.get("movie_id"):
            m["movie_id"] = str(s.get("movie_id"))
        if lang and lang != "Unknown":
            m["language"] = lang
        m["total_gross"] += gross
        m["total_shows"] += 1
        m["tickets_sold"] += sold
        m["total_capacity"] += capacity
        if theatre:
            m["venues"].add(theatre)

        c = m["chains"][chain]
        c["shows"] += 1
        c["tickets"] += sold
        c["capacity"] += capacity
        c["gross"] += gross
        if theatre:
            c["venues"].add(theatre)

    if not movie_stats:
        return

    now_str = datetime.now(ZoneInfo("Asia/Kuala_Lumpur")).strftime("%Y-%m-%d %I:%M:%S %p")

    new_entries = {}
    for movie, stats in movie_stats.items():
        occ = round((stats["tickets_sold"] / stats["total_capacity"]) * 100, 2) if stats["total_capacity"] else 0.0
        chains_breakdown = {}
        for chain_name, c in stats["chains"].items():
            c_occ = round((c["tickets"] / c["capacity"]) * 100, 2) if c["capacity"] else 0.0
            chains_breakdown[chain_name] = {
                "shows": c["shows"],
                "tickets": c["tickets"],
                "capacity": c["capacity"],
                "gross_myr": round(c["gross"], 2),
                "occupancy_pct": c_occ,
                "unique_venues": len(c["venues"]),
            }
        new_entries[movie] = {
            "time": now_str,
            "movie_title": movie,
            "movie_id": stats["movie_id"],
            "language": stats["language"],
            "total_shows": stats["total_shows"],
            "tickets_sold": stats["tickets_sold"],
            "total_capacity": stats["total_capacity"],
            "avg_occupancy": occ,
            "total_gross_myr": round(stats["total_gross"], 2),
            "unique_venues": len(stats["venues"]),
            "chains": chains_breakdown,
        }

    year = date_obj.strftime("%Y")
    logs_path = f"{OUTPUT_DIR}/{year}/{date_obj.strftime('%d-%m')}_logs.json"
    content, sha = github_get_file(logs_path)

    existing = {
        "date": date_obj.strftime("%Y-%m-%d"),
        "mode": mode,
        "last_updated": now_str,
        "movies": {},
    }
    if content:
        try:
            parsed = json.loads(content)
            if isinstance(parsed, dict) and "movies" in parsed:
                existing = parsed
                existing["mode"] = mode
            elif isinstance(parsed, list):
                print(f"  ℹ️  Migrating {logs_path} from old list format → per-movie format (old data discarded)")
        except Exception as e:
            print(f"  ⚠️ Could not parse existing logs {logs_path}: {e}")

    for movie, entry in new_entries.items():
        existing["movies"].setdefault(movie, []).append(entry)
    existing["last_updated"] = now_str

    total_entries = sum(len(v) for v in existing["movies"].values())
    github_put_file(logs_path, json.dumps(existing, indent=2, ensure_ascii=False), sha)
    print(f"  📝 Per-movie logs → {logs_path} ({len(new_entries)} movie(s) updated · {total_entries} total entries)")


def save_boxoffice_file(date_obj: date, shows_dict: list, error_shows=None):
    if not shows_dict:
        print(f"No shows for {date_obj}, skipping boxoffice file.")
        return

    seen = set()
    unique = []
    for s in shows_dict:
        sid = str(s.get("showtime_id"))
        if sid not in seen:
            seen.add(sid)
            unique.append(s)

    # ─── JSON schema unchanged: 15-field show rows + 7-field movie summary ───
    compact = []
    for s in unique:
        compact.append([
            str(s.get("showtime_id") or ""),
            str(s.get("date") or to_tgv_date(date_obj)),
            str(s.get("chain") or "Unknown"),
            str(s.get("movie_title") or "Unknown"),
            str(s.get("movie_id") or ""),
            str(s.get("theatre") or "Unknown"),
            str(s.get("city") or ""),
            str(s.get("state") or ""),
            str(s.get("format") or "Standard"),
            str(s.get("language") or "Unknown"),
            int(s.get("totalSeatSold") or 0),
            int(s.get("totalSeatCount") or 0),
            round(float(s.get("occupancy") or 0.0), 2),
            round(float(s.get("adultTicketPrice") or 0.0), 2),
            round(float(s.get("grossRevenueMYR") or 0.0), 2),
        ])

    movie_summary = defaultdict(lambda: {
        "movie_id": "", "shows": 0, "tickets": 0, "seats": 0, "gross": 0.0, "occupancy_sum": 0.0,
    })
    for s in unique:
        if "error" in s:
            continue
        movie_id = str(s.get("movie_id") or "")
        movie_title = str(s.get("movie_title") or "Unknown")
        summary = movie_summary[movie_title]
        if not summary["movie_id"] and movie_id:
            summary["movie_id"] = movie_id
        summary["shows"] += 1
        summary["tickets"] += int(s.get("totalSeatSold") or 0)
        summary["seats"] += int(s.get("totalSeatCount") or 0)
        summary["gross"] += float(s.get("grossRevenueMYR") or 0.0)
        summary["occupancy_sum"] += float(s.get("occupancy") or 0.0)

    summary_list = []
    for movie_title, data in sorted(movie_summary.items(), key=lambda x: x[1]["gross"], reverse=True):
        occupancy_avg = round(data["occupancy_sum"] / data["shows"], 2) if data["shows"] else 0.0
        summary_list.append([
            movie_title,
            data["movie_id"],
            data["shows"],
            round(data["gross"], 2),
            occupancy_avg,
            data["tickets"],
            data["seats"],
        ])

    output = {"shows": compact, "summary": summary_list}

    year = date_obj.strftime("%Y")
    base_path = f"{OUTPUT_DIR}/{year}"

    filename = date_obj.strftime("%d-%m.json")
    path = f"{base_path}/{filename}"
    _, sha = github_get_file(path)
    github_put_file(path, json.dumps(output, separators=(",", ":")), sha)

    error_path = f"{base_path}/{date_obj.strftime('%d-%m')}_errors.json"
    _, sha = github_get_file(error_path)
    error_payload = {
        "last_updated": datetime.now(ZoneInfo("Asia/Kuala_Lumpur")).strftime("%Y-%m-%d %I:%M:%S %p"),
        "errors": error_shows if error_shows else [],
    }
    github_put_file(error_path, json.dumps(error_payload, indent=2, ensure_ascii=False), sha)

    # Per-movie logs (replaces old single-summary list format)
    save_per_movie_logs(date_obj, unique, MODE)

    print(f"💾 Saved/updated {path} ({len(compact)} shows, {len(summary_list)} movies) in {REPO_OWNER}/{REPO_NAME}")


# ================= AUTO-DISCOVERY ACROSS MALAYSIA CHAINS =================
async def discover_fst_movies(session: aiohttp.ClientSession, target_date: date) -> list[dict]:
    discovered = []
    status, html = await request_with_retry(
        session, "GET", "https://fst.com.my/",
        headers={"User-Agent": get_random_user_agent(), "Accept": "text/html,*/*"},
    )
    if status != 200 or not html:
        print("  ⚠️ FST Discovery failed to load homepage")
        return discovered
    soup = BeautifulSoup(html, "html.parser")
    select_el = soup.find("select", id="selectMovie")
    if not select_el:
        print("  ⚠️ FST Discovery: #selectMovie not found")
        return discovered

    candidates = []
    for opt in select_el.find_all("option"):
        token = (opt.get("value") or "").strip()
        raw_title = opt.get_text(" ", strip=True)
        if not token or not raw_title or token.lower().startswith("select"):
            continue
        is_ind, norm_lang, _ = is_indian_movie(raw_title, "", "FST")
        # Include if Indian OR matches a tracked keyword
        if is_ind or matches_track_keyword(raw_title):
            candidates.append((token, raw_title, norm_lang))

    fst_dates = [to_fst_date(target_date), to_fst_date(target_date + timedelta(days=1))]

    async def resolve_numeric_id(token: str, raw_title: str, norm_lang: str):
        ajax_headers = {
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            "X-Requested-With": "XMLHttpRequest",
            "Referer": "https://fst.com.my/",
            "User-Agent": get_random_user_agent(),
        }
        st_cin, cin_text = await request_with_retry(
            session, "POST", "https://fst.com.my/Cinemas/CinemaView",
            data={"id": token}, headers=ajax_headers,
        )
        if st_cin != 200 or not cin_text:
            return None
        try:
            cinemas = ((json.loads(cin_text).get("Result") or {}).get("cinemasByMovie")) or []
        except Exception:
            return None
        for cin in cinemas[:3]:
            cid = cin.get("Id")
            if cid is None:
                continue
            for d_str in fst_dates:
                st_qb, qb_text = await request_with_retry(
                    session, "POST", "https://fst.com.my/Movies/GetShowTimesQuikBook",
                    data={"movieId": token, "cinemaId": str(cid), "showDate": d_str},
                    headers=ajax_headers,
                )
                if st_qb != 200 or not qb_text:
                    continue
                try:
                    shows_qb = json.loads(qb_text).get("Result") or []
                except Exception:
                    shows_qb = []
                if not shows_qb:
                    continue
                chosen = next((s for s in shows_qb if s.get("OnlineOn")), shows_qb[0])
                sid = chosen.get("Id")
                if not sid:
                    continue
                url = (
                    f"https://fst.com.my/Movies/Movie/{quote(token, safe='')}"
                    f"?caller=l&c={quote(str(cid), safe='')}&s={quote(str(sid), safe='')}&d={quote(d_str, safe='')}"
                )
                st, page = await request_with_retry(
                    session, "GET", url,
                    headers={"User-Agent": get_random_user_agent(), "Accept": "text/html,*/*"},
                )
                if st == 200 and page:
                    m = re.search(r"MovieId\s*:\s*['\"](\d+)['\"]", page)
                    if m:
                        return {
                            "chain": "FST", "id": int(m.group(1)),
                            "title": clean_display_title(raw_title),
                            "raw_language": norm_lang,
                        }
        return None

    resolved = await asyncio.gather(
        *[resolve_numeric_id(tok, rt, nl) for tok, rt, nl in candidates], return_exceptions=True,
    )
    for item in resolved:
        if isinstance(item, dict):
            discovered.append(item)
    print(f"  🔎 FST Discovery: resolved {len(discovered)} ID(s) from {len(candidates)} candidate(s)")
    return discovered


async def discover_tgv_movies(session: aiohttp.ClientSession) -> list[dict]:
    discovered = []
    seen_ids = set()
    headers = {"User-Agent": get_random_user_agent(), "Accept": "application/json"}
    for list_key in ("nowselling", "movielist-special"):
        url = f"https://api.tgv.com.my/api/movies/v1/movielist/{list_key}"
        status, text = await request_with_retry(session, "GET", url, headers=headers)
        if status != 200 or not text:
            continue
        try:
            data = json.loads(text)
            movies = (data.get("results") or {}).get("movies") or []
        except Exception:
            continue
        for item in movies:
            recid = item.get("recid")
            name = item.get("name") or ""
            lang = ((item.get("extdata") or {}).get("movieinfo") or {}).get("lang") or ""
            if recid and name and str(recid) not in seen_ids:
                seen_ids.add(str(recid))
                discovered.append({
                    "chain": "TGV", "id": str(recid),
                    "title": clean_display_title(name),
                    "raw_language": str(lang),
                })
    print(f"  🔎 TGV Discovery: found {len(discovered)} active listings")
    return discovered


async def discover_gsc_movies(session: aiohttp.ClientSession, date_obj: date) -> list[dict]:
    discovered = []
    seen_ids = set()
    date_str = to_gsc_date(date_obj)
    url = f"https://epaymentapi.gsc.com.my/GSC/epay/GetMovieList?oprndate={date_str}"
    status, text = await request_with_retry(
        session, "GET", url,
        headers={"User-Agent": get_random_user_agent(), "Accept": "application/json"},
    )
    if status != 200 or not text:
        print(f"  ⚠️ GSC Discovery HTTP {status}")
        return discovered
    try:
        data = json.loads(text)
        now_showing = ((data.get("Response") or {}).get("Body") or {}).get("NowShowing") or []
    except Exception:
        return discovered
    for item in now_showing:
        pid = item.get("ParentCode")
        title = item.get("Title") or ""
        lang = item.get("Language") or ""
        if pid and title and str(pid) not in seen_ids:
            seen_ids.add(str(pid))
            discovered.append({
                "chain": "GSC", "id": str(pid).strip(),
                "title": clean_display_title(title),
                "raw_language": str(lang),
            })
    print(f"  🔎 GSC Discovery: found {len(discovered)} active listings")
    return discovered


async def discover_indian_movies_across_malaysia(target_date: date) -> list[dict]:
    print("\n🇮🇳 Auto-detecting Indian + keyword-tracked movies across Malaysia (FST + TGV + GSC)...")
    async with aiohttp.ClientSession() as session:
        fst_list, tgv_list, gsc_list = await asyncio.gather(
            discover_fst_movies(session, target_date),
            discover_tgv_movies(session),
            discover_gsc_movies(session, target_date),
            return_exceptions=True,
        )
    all_listings = []
    for res in (fst_list, tgv_list, gsc_list):
        if isinstance(res, list):
            all_listings.extend(res)

    def phonetic_compact(s: str) -> str:
        return re.sub(r"([a-z])\1+", r"\1", s.replace(" ", ""))

    clusters: list[dict] = []
    for item in all_listings:
        key = normalize_title_key(item["title"])
        is_kw = matches_track_keyword(item["title"])
        if not key:
            continue
        # Keyword-tracked titles bypass the exclusion list
        if key in EXCLUDE_TITLES and not is_kw:
            continue
        is_ind, norm_lang, reason = is_indian_movie(item["title"], item["raw_language"], item["chain"])
        matched_cluster = None
        for c in clusters:
            lang_compatible = (
                c["primary_lang"] == norm_lang
                or norm_lang in ("Unknown", "Indian")
                or c["primary_lang"] in ("Unknown", "Indian")
            )
            if not lang_compatible:
                continue
            if c["key"] == key or phonetic_compact(c["key"]) == phonetic_compact(key):
                matched_cluster = c
                break
            ratio = max(
                difflib.SequenceMatcher(None, c["key"], key).ratio(),
                difflib.SequenceMatcher(None, phonetic_compact(c["key"]), phonetic_compact(key)).ratio(),
            )
            if ratio >= 0.86:
                matched_cluster = c
                break
        if not matched_cluster:
            matched_cluster = {
                "key": key, "name": item["title"], "primary_lang": norm_lang,
                "fstIds": [], "tgvIds": [], "gscIds": [],
                "languages": set(), "reasons": set(),
                "is_indian": False, "is_keyword_tracked": False, "explicit_non_indian": False,
            }
            clusters.append(matched_cluster)
        if len(item["title"]) > len(matched_cluster["name"]) and "(" not in item["title"]:
            matched_cluster["name"] = item["title"]
        if norm_lang and norm_lang != "Unknown":
            matched_cluster["languages"].add(norm_lang)
        if is_ind:
            matched_cluster["is_indian"] = True
            matched_cluster["reasons"].add(reason)
        elif reason.startswith("non_indian_language"):
            matched_cluster["explicit_non_indian"] = True
        if is_kw:
            matched_cluster["is_keyword_tracked"] = True
        if item["chain"] == "FST" and item["id"] not in matched_cluster["fstIds"]:
            matched_cluster["fstIds"].append(item["id"])
        elif item["chain"] == "TGV" and item["id"] not in matched_cluster["tgvIds"]:
            matched_cluster["tgvIds"].append(item["id"])
        elif item["chain"] == "GSC" and item["id"] not in matched_cluster["gscIds"]:
            matched_cluster["gscIds"].append(item["id"])

    valid_clusters = []
    for c in clusters:
        # Keep if Indian OR keyword-tracked
        if not (c["is_indian"] or c["is_keyword_tracked"]):
            continue
        indian_langs = [l for l in c["languages"] if l in set(INDIAN_LANGUAGES.values())]
        # Non-Indian language hint alone rejects — UNLESS keyword-tracked
        if c["explicit_non_indian"] and not indian_langs and not c["is_keyword_tracked"]:
            continue
        valid_clusters.append((c, indian_langs))

    key_counts = defaultdict(int)
    for c, _ in valid_clusters:
        key_counts[c["key"]] += 1

    indian_movies = []
    date_end = target_date + timedelta(days=max(0, DAYS_AHEAD))
    for c, indian_langs in valid_clusters:
        if indian_langs:
            primary_lang = indian_langs[0]
        elif c["is_keyword_tracked"]:
            # Use actual detected language (e.g. English) or fallback to Unknown — NOT "Indian"
            primary_lang = next(iter(c["languages"]), "Unknown")
        else:
            primary_lang = next(iter(c["languages"]), "Indian")
        display_name = c["name"]
        if (
            key_counts[c["key"]] > 1
            and primary_lang not in ("Indian", "Unknown")
            and primary_lang.lower() not in display_name.lower()
        ):
            display_name = f"{display_name} ({primary_lang})"
        indian_movies.append({
            "name": display_name,
            "fstIds": c["fstIds"], "tgvIds": c["tgvIds"], "gscIds": c["gscIds"],
            "language": primary_lang,
            "dateStart": target_date.strftime("%Y-%m-%d"),
            "dateEnd": date_end.strftime("%Y-%m-%d"),
        })

    existing_keys = {normalize_title_key(m["name"]): m for m in indian_movies}
    for extra in EXTRA_MOVIES:
        ekey = normalize_title_key(extra.get("name", ""))
        if ekey in existing_keys:
            target = existing_keys[ekey]
            for fid in extra.get("fstIds", []):
                if fid not in target["fstIds"]:
                    target["fstIds"].append(fid)
            for tid in extra.get("tgvIds", []):
                if tid not in target["tgvIds"]:
                    target["tgvIds"].append(tid)
            for gid in get_gsc_ids(extra):
                if gid not in target["gscIds"]:
                    target["gscIds"].append(gid)
        else:
            indian_movies.append({
                "name": extra["name"],
                "fstIds": list(extra.get("fstIds", [])),
                "tgvIds": list(extra.get("tgvIds", [])),
                "gscIds": get_gsc_ids(extra),
                "language": extra.get("language", "Indian"),
                "dateStart": extra.get("dateStart", target_date.strftime("%Y-%m-%d")),
                "dateEnd": extra.get("dateEnd", date_end.strftime("%Y-%m-%d")),
            })

    print(f"✅ Auto-detected {len(indian_movies)} movie(s) in Malaysia:")
    for m in indian_movies:
        tag = " [TRACKED-KEYWORD]" if matches_track_keyword(m["name"]) else ""
        print(f"   • {m['name']} [{m['language']}]{tag} -> FST:{m['fstIds']} TGV:{len(m['tgvIds'])} GSC:{m['gscIds']}")
    return indian_movies


# ================= SEMAPHORES =================
seat_sem = asyncio.Semaphore(CONCURRENCY_SEATMAPS)
showtime_sem = asyncio.Semaphore(CONCURRENCY_SHOWTIMES)


# ================= FST FETCH =================
async def get_fst_session():
    session = aiohttp.ClientSession()
    try:
        await session.get(
            "https://fst.com.my/",
            headers={
                "User-Agent": get_random_user_agent(),
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            },
            timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT),
        )
    except Exception:
        pass
    return session


async def fetch_fst_seat(session, movie_id, cinema_id, show_id):
    async with seat_sem:
        url = "https://fst.com.my/SeatLayout/GetSeatLayout"
        data = {"CinemaId": cinema_id, "ShowId": show_id, "MovieId": movie_id, "Gender": "All"}
        headers = {
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            "X-Requested-With": "XMLHttpRequest",
            "Referer": "https://fst.com.my/Movies/MovieView",
            "User-Agent": get_random_user_agent(),
            "Accept": "*/*",
        }
        status, html = await request_with_retry(session, "POST", url, data=data, headers=headers)
        if status != 200 or not html:
            return None
        if "Online sales are closed" in html:
            return None
        total = len(re.findall(r'class="seat-icons\b', html))
        booked = len(re.findall(r'class="seat-icons booked-clr\b', html))
        price = 0.0
        match = re.search(
            r'ticket-price="([\d.]+)"[^>]*type-name="ADULT"|type-name="ADULT"[^>]*ticket-price="([\d.]+)"',
            html,
        )
        if match:
            price = float(match.group(1) or match.group(2))
        else:
            match = re.search(r'ticket-price="([\d.]+)"', html)
            if match:
                price = float(match.group(1))
        if total == 0:
            return None
        return {"total": total, "sold": booked, "price": round(price, 2), "gross": round(price * booked, 2)}


async def fetch_fst_showtimes(session, movie_id, cinema_obj, date_str):
    cinema_id = cinema_obj.get("Id")
    cinema_name = cinema_obj.get("DisplayName") or cinema_obj.get("Name") or f"FST {cinema_id}"
    city = cinema_obj.get("City") or ""
    state = cinema_obj.get("State") or ""
    async with showtime_sem:
        url = "https://fst.com.my/Movies/GetShowTimes"
        payload = {"cinemaId": cinema_id, "movieId": movie_id, "showDate": date_str}
        headers = {
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            "X-Requested-With": "XMLHttpRequest",
            "Referer": "https://fst.com.my/Movies/MovieView",
            "User-Agent": get_random_user_agent(),
        }
        status, text = await request_with_retry(session, "POST", url, data=payload, headers=headers)
        if status != 200 or not text:
            return []
        try:
            showtimes = json.loads(text).get("Result", []) or []
            return [
                {
                    "cinema_id": cinema_id, "cinema_name": cinema_name, "city": city, "state": state,
                    "show_id": st["Id"], "format": st.get("ScreenType") or "Standard",
                }
                for st in showtimes
            ]
        except Exception:
            return []


async def fetch_fst_for_date(date_obj: date, movie_ids: list, default_lang: str = "Unknown"):
    date_str = to_fst_date(date_obj)
    shows = []
    async with await get_fst_session() as session:
        for movie_id in movie_ids:
            print(f"    📽️ FST: Movie ID {movie_id}")
            url_cinemas = "https://fst.com.my/Movies/MovieView"
            payload = {"id": movie_id, "showDate": date_str}
            headers = {
                "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                "X-Requested-With": "XMLHttpRequest",
                "Referer": "https://fst.com.my/Movies/MovieView",
                "User-Agent": get_random_user_agent(),
            }
            status, text = await request_with_retry(session, "POST", url_cinemas, data=payload, headers=headers)
            if status != 200 or not text:
                print(f"      ⚠️ Cinema fetch failed (HTTP {status})")
                continue
            try:
                cinemas = json.loads(text).get("Result", []) or []
            except Exception:
                continue
            if not cinemas:
                print(f"      ⚠️ No cinemas found for {date_str}")
                continue
            print(f"      🏢 Found {len(cinemas)} cinemas")
            showtime_results = await asyncio.gather(
                *[fetch_fst_showtimes(session, movie_id, c, date_str) for c in cinemas],
                return_exceptions=True,
            )
            all_shows = [st for res in showtime_results if isinstance(res, list) for st in res]
            if not all_shows:
                print(f"      ⚠️ No showtimes found for movie {movie_id}")
                continue
            print(f"      🎬 Total showtimes: {len(all_shows)}")
            seat_tasks = [
                fetch_fst_seat(session, movie_id, s["cinema_id"], s["show_id"]) for s in all_shows
            ]

            async def fetch_with_index(idx, coro):
                return idx, await coro

            indexed_tasks = [fetch_with_index(i, task) for i, task in enumerate(seat_tasks)]
            seat_results = [None] * len(seat_tasks)
            with tqdm(total=len(seat_tasks), desc="      FST Seats", leave=False) as pbar:
                for future in asyncio.as_completed(indexed_tasks):
                    idx, result = await future
                    seat_results[idx] = result
                    pbar.update(1)
            for idx, seat_data in enumerate(seat_results):
                if isinstance(seat_data, dict) and seat_data:
                    show = all_shows[idx]
                    shows.append({
                        "showtime_id": f"FST_{show['show_id']}",
                        "date": to_tgv_date(date_obj),
                        "chain": "FST",
                        "movie_title": "", "movie_id": str(movie_id),
                        "theatre": show["cinema_name"], "city": show["city"], "state": show["state"],
                        "format": show["format"], "language": default_lang,
                        "totalSeatSold": seat_data["sold"],
                        "totalSeatCount": seat_data["total"],
                        "occupancy": round((seat_data["sold"] / seat_data["total"]) * 100, 2) if seat_data["total"] else 0.0,
                        "adultTicketPrice": seat_data["price"],
                        "grossRevenueMYR": seat_data["gross"],
                    })
    return shows


# ================= TGV FETCH =================
async def fetch_tgv_sessions(session, cinema_obj, movieid, date_str):
    cinemaid = cinema_obj["cinemaid"]
    async with showtime_sem:
        url = "https://api.tgv.com.my/api/boxoffice/v1/moviesession_get"
        payload = {"cinemaid": cinemaid, "businessdate": date_str, "movieid": movieid, "retrieveexpired": False}
        headers = {"Content-Type": "application/json", "User-Agent": get_random_user_agent(), "Accept": "application/json"}
        status, text = await request_with_retry(session, "POST", url, json=payload, headers=headers)
        if status != 200 or not text:
            return []
        try:
            data = json.loads(text)
            cinema_data = data["results"]["businessday"]["cinemas"][0]
            raw_name = cinema_data.get("name") or str(cinemaid)
            theatre_name = raw_name if raw_name.startswith("TGV") else f"TGV {raw_name}"
            city_name = cinema_data.get("city") or ""
            sessions = []
            for movie in cinema_data.get("movies", []):
                for exp in movie.get("experiences", []):
                    exp_name = exp.get("experienceName") or exp.get("experienceGroup") or "Standard"
                    for s in exp.get("sessions", []):
                        sessions.append({
                            "cinemaid": cinemaid, "cinema_name": theatre_name, "city": city_name,
                            "state": cinema_obj.get("state", ""), "sessionid": s["sessionid"], "format": exp_name,
                        })
            return sessions
        except Exception:
            return []


async def fetch_tgv_seat(session, cinemaid, sessionid):
    async with seat_sem:
        headers = {"Content-Type": "application/json", "User-Agent": get_random_user_agent(), "Accept": "application/json"}
        url_seat = "https://api.tgv.com.my/api/boxoffice/v1/moviesession_getseatplan"
        status, text = await request_with_retry(
            session, "POST", url_seat,
            json={"cinemaid": cinemaid, "sessionid": sessionid}, headers=headers,
        )
        if status != 200 or not text:
            return None
        try:
            areas = json.loads(text)["results"]["seatlayout"]["areas"]
        except Exception:
            return None
        codes = [a["areaCategoryCode"] for a in areas if "areaCategoryCode" in a]
        url_ticket = "https://api.tgv.com.my/api/boxoffice/v1/moviesession_gettickets"
        payload_ticket = {
            "cinemaid": cinemaid, "sessionid": sessionid,
            "areacategorycodes": ",".join(codes) if codes else "", "usetemplateuser": True,
        }
        status2, text2 = await request_with_retry(session, "POST", url_ticket, json=payload_ticket, headers=headers)
        if status2 != 200 or not text2:
            payload_ticket["areacategorycodes"] = ""
            status2, text2 = await request_with_retry(session, "POST", url_ticket, json=payload_ticket, headers=headers)
            if status2 != 200 or not text2:
                return None
        try:
            tickets = json.loads(text2)["results"]["tickets"]
            price_map = {}
            for t in tickets:
                code = t.get("areaCategoryCode")
                price = t.get("priceInCents", 0) / 100.0
                if code and (code not in price_map or price > price_map[code]):
                    price_map[code] = price
            total_sold = 0
            total_capacity = 0
            gross = 0.0
            for area in areas:
                code = area.get("areaCategoryCode")
                price = price_map.get(code, 0.0)
                for row in area.get("rows", []):
                    for seat in row.get("seats", []):
                        total_capacity += 1
                        if seat.get("status") == 1:
                            total_sold += 1
                            gross += price
            fallback_price = next(iter(price_map.values()), 0.0)
            avg_price = round(gross / total_sold, 2) if total_sold else round(fallback_price, 2)
            return {"total": total_capacity, "sold": total_sold, "price": avg_price, "gross": round(gross, 2)}
        except Exception:
            return None


async def fetch_tgv_for_date(date_obj: date, movie_ids: list, default_lang: str = "Unknown"):
    date_str = to_tgv_date(date_obj)
    api_base = "https://api.tgv.com.my/api/boxoffice/v1"
    shows = []
    async with aiohttp.ClientSession() as session:
        for movie_id in movie_ids:
            print(f"    📽️ TGV: Movie ID {movie_id}")
            headers = {"Content-Type": "application/json", "User-Agent": get_random_user_agent(), "Accept": "application/json"}
            status, text = await request_with_retry(
                session, "POST", f"{api_base}/moviesession_getmoviecinemas",
                json={"businessday": date_str, "movieid": movie_id, "experienceGroup": ""}, headers=headers,
            )
            if status != 200 or not text:
                continue
            try:
                locations = json.loads(text)["results"]["locations"]
                all_cinemas = [
                    {"cinemaid": c["cinemaid"], "state": loc.get("state", "")}
                    for loc in locations
                    for c in loc.get("cinemaids", [])
                ]
            except Exception:
                continue
            if not all_cinemas:
                continue
            session_results = await asyncio.gather(
                *[fetch_tgv_sessions(session, c, movie_id, date_str) for c in all_cinemas],
                return_exceptions=True,
            )
            all_sessions = [s for res in session_results if isinstance(res, list) for s in res]
            if not all_sessions:
                continue
            seat_tasks = [fetch_tgv_seat(session, s["cinemaid"], s["sessionid"]) for s in all_sessions]

            async def fetch_with_index(idx, coro):
                return idx, await coro

            indexed_tasks = [fetch_with_index(i, task) for i, task in enumerate(seat_tasks)]
            seat_results = [None] * len(seat_tasks)
            with tqdm(total=len(seat_tasks), desc="      TGV Seats", leave=False) as pbar:
                for future in asyncio.as_completed(indexed_tasks):
                    idx, result = await future
                    seat_results[idx] = result
                    pbar.update(1)
            for idx, seat_data in enumerate(seat_results):
                if isinstance(seat_data, dict) and seat_data:
                    sess = all_sessions[idx]
                    shows.append({
                        "showtime_id": f"TGV_{sess['sessionid']}",
                        "date": date_str, "chain": "TGV",
                        "movie_title": "", "movie_id": str(movie_id),
                        "theatre": sess["cinema_name"], "city": sess["city"], "state": sess["state"],
                        "format": sess["format"], "language": default_lang,
                        "totalSeatSold": seat_data["sold"],
                        "totalSeatCount": seat_data["total"],
                        "occupancy": round((seat_data["sold"] / seat_data["total"]) * 100, 2) if seat_data["total"] else 0.0,
                        "adultTicketPrice": seat_data["price"],
                        "grossRevenueMYR": seat_data["gross"],
                    })
    return shows


# ================= GSC FETCH =================
async def fetch_gsc_seat(session, show, date_str):
    async with seat_sem:
        price_url = (
            "https://epaymentapi.gsc.com.my/showtimews/service.asmx/"
            f"getTicketPricingEpaySpecialV5?locationid={show['location_id']}"
            f"&hallid={show['hall']}&filmid={show['film_id']}"
            f"&showdate={date_str}&showtime={show['time']}"
        )
        status_p, price_xml = await request_with_retry(session, "GET", price_url)
        price_map = {}
        if status_p == 200 and price_xml:
            try:
                price_root = ET.fromstring(price_xml)
                for ticket in price_root.findall(".//ticket"):
                    cat = ticket.get("seatcategory")
                    if cat:
                        price_map[cat] = float(ticket.get("price", "0"))
                if not price_map:
                    first = price_root.find(".//ticket")
                    if first is not None:
                        price_map[first.get("seatcategory", "ADULT")] = float(first.get("price", "0"))
            except Exception:
                pass
        seat_url = (
            "https://epaymentapi.gsc.com.my/showtimews/service.asmx/"
            f"getHallSeatStatus?locationid={show['location_id']}"
            f"&hallid={show['hall']}&showdate={date_str}&showtime={show['time']}"
        )
        status_s, seat_xml = await request_with_retry(session, "GET", seat_url)
        if status_s != 200 or not seat_xml:
            return None
        try:
            seat_root = ET.fromstring(seat_xml)
            cols = seat_root.findall(".//col")
            total = len(cols)
            sold = 0
            gross = 0.0
            for col in cols:
                if col.get("status") != "A":
                    sold += 1
                    gross += price_map.get(col.get("seatcategory"), 0.0)
            fallback_price = next(iter(price_map.values()), 0.0)
            avg_price = round(gross / sold, 2) if sold else round(fallback_price, 2)
            return {"total": total, "sold": sold, "price": avg_price, "gross": round(gross, 2)}
        except Exception:
            return None


async def fetch_gsc_for_parent(session, date_str: str, gsc_id: str, default_lang: str = "Unknown"):
    base_show = (
        "https://epaymentapi.gsc.com.my/showtimews/service.asmx/"
        f"getShowTimesByMovie_ParentChild_V2?parentid={gsc_id}&oprndate={date_str}"
    )
    status, xml_text = await request_with_retry(session, "GET", base_show)
    if status != 200 or not xml_text:
        return []
    try:
        root = ET.fromstring(xml_text)
    except Exception:
        return []
    show_list = []
    for loc in root.findall(".//location"):
        theatre = loc.get("name", "")
        location_id = loc.get("id", "")
        epay_name = loc.get("epayment_name", "")
        state = epay_name.split(" - ")[0].strip() if " - " in epay_name else ""
        for child in loc.findall("child"):
            film_id = child.get("code", "")
            child_lang = normalize_language(child.get("lang") or default_lang)
            for show_elem in child.findall("show"):
                hid = show_elem.get("hid", "")
                time = show_elem.get("time", "")
                show_type = show_elem.get("type") or "2D"
                if location_id and hid and time:
                    show_list.append({
                        "location_id": location_id, "film_id": film_id, "theatre": theatre,
                        "city": "", "state": state, "format": show_type,
                        "language": child_lang if child_lang != "Unknown" else default_lang,
                        "hall": hid, "time": time,
                    })
    if not show_list:
        return []
    seat_tasks = [fetch_gsc_seat(session, show_obj, date_str) for show_obj in show_list]

    async def fetch_with_index(idx, coro):
        return idx, await coro

    indexed_tasks = [fetch_with_index(i, task) for i, task in enumerate(seat_tasks)]
    seat_results = [None] * len(seat_tasks)
    with tqdm(total=len(seat_tasks), desc=f"      GSC {gsc_id} Seats", leave=False) as pbar:
        for future in asyncio.as_completed(indexed_tasks):
            idx, result = await future
            seat_results[idx] = result
            pbar.update(1)
    shows = []
    for idx, seat_data in enumerate(seat_results):
        if isinstance(seat_data, dict) and seat_data:
            show_obj = show_list[idx]
            shows.append({
                "showtime_id": f"GSC_{show_obj['location_id']}_{show_obj['hall']}_{show_obj['time']}",
                "date": date_str, "chain": "GSC",
                "movie_title": "", "movie_id": str(gsc_id),
                "theatre": show_obj["theatre"], "city": show_obj["city"], "state": show_obj["state"],
                "format": show_obj["format"], "language": show_obj["language"],
                "totalSeatSold": seat_data["sold"],
                "totalSeatCount": seat_data["total"],
                "occupancy": round((seat_data["sold"] / seat_data["total"]) * 100, 2) if seat_data["total"] else 0.0,
                "adultTicketPrice": seat_data["price"],
                "grossRevenueMYR": seat_data["gross"],
            })
    return shows


async def fetch_gsc_for_date(date_obj: date, gsc_ids: list, default_lang: str = "Unknown"):
    date_str = to_gsc_date(date_obj)
    gsc_ids = get_gsc_ids({"gscIds": gsc_ids})
    if not gsc_ids:
        return []
    print(f"    GSC: Processing {len(gsc_ids)} parent ID(s): {', '.join(gsc_ids)}")
    async with aiohttp.ClientSession() as session:
        results = await asyncio.gather(
            *[fetch_gsc_for_parent(session, date_str, gid, default_lang) for gid in gsc_ids],
            return_exceptions=True,
        )
    combined = {}
    for gsc_id, result in zip(gsc_ids, results):
        if isinstance(result, Exception):
            print(f"    ⚠️ GSC ID {gsc_id} failed: {result}")
            continue
        for show in result:
            combined[str(show["showtime_id"])] = show
    shows = list(combined.values())
    print(f"    ✅ GSC: Combined {len(shows)} unique shows from {len(gsc_ids)} parent ID(s)")
    return shows


# ================= MERGE LOGIC =================
def merge_show(old, new):
    """Replace only when the new scrape looks valid; backfill missing metadata fields."""
    if not old:
        return new
    if "error" in new:
        return old
    if (
        new.get("totalSeatCount", 0) == 0
        and new.get("totalSeatSold", 0) == 0
        and new.get("grossRevenueMYR", 0) == 0
    ):
        for field in ("theatre", "city", "state", "format", "language"):
            if new.get(field) and new.get(field) not in ("Unknown", ""):
                old[field] = new[field]
        return old
    total = new.get("totalSeatCount", 0)
    sold = new.get("totalSeatSold", 0)
    new["occupancy"] = round((sold / total) * 100, 2) if total else 0.0
    if not new.get("grossRevenueMYR") and new.get("adultTicketPrice", 0.0) > 0:
        new["grossRevenueMYR"] = round(new.get("adultTicketPrice", 0.0) * sold, 2)
    return new


# ================= MAIN =================
async def main():
    try:
        tz = ZoneInfo("Asia/Kuala_Lumpur")
    except Exception:
        print("⚠️ ZoneInfo failed; falling back to UTC")
        tz = ZoneInfo("UTC")

    today = date.fromisoformat(TARGET_DATE_OVERRIDE) if TARGET_DATE_OVERRIDE else datetime.now(tz).date()
    is_boxoffice_mode = OUTPUT_DIR == "my-boxoffice" and ENABLE_ADVANCE_SEED

    print(f"📅 Today in Malaysia: {today.strftime('%Y-%m-%d')}")
    print(f"📂 Output directory: {OUTPUT_DIR}   (mode={MODE})")
    print(f"🔄 Advance-seed: {'enabled' if is_boxoffice_mode else 'disabled'}")
    print(f"🎯 Track keywords: {TRACK_KEYWORDS}")

    MOVIES = await discover_indian_movies_across_malaysia(today)
    if not MOVIES:
        print("❌ No movies auto-detected today. Exiting.")
        return

    movies_by_date = defaultdict(list)
    for movie in MOVIES:
        start_date = date.fromisoformat(movie["dateStart"])
        end_date = date.fromisoformat(movie["dateEnd"])
        if today <= end_date:
            first_date = max(today, start_date)
            for i in range((end_date - first_date).days + 1):
                movies_by_date[first_date + timedelta(days=i)].append(movie)
        else:
            movies_by_date[today].append(movie)

    for target_date, movies_for_date in sorted(movies_by_date.items()):
        print(f"\n📅 Processing date: {target_date.strftime('%Y-%m-%d')}")

        # ─── CHANGE 2: seed from advance directory when in boxoffice mode ───
        merged_dict = {}
        if is_boxoffice_mode:
            advance_shows = load_boxoffice_file(target_date, dir_override="my-advance")
            if advance_shows:
                merged_dict = {str(s["showtime_id"]): s for s in advance_shows if "error" not in s}
                print(f"📂 Seeded from my-advance: {len(merged_dict)} show(s).")
            else:
                print(f"📂 No advance data available for {target_date.strftime('%Y-%m-%d')} — starting fresh.")

        # Merge existing boxoffice on top (merge_show: higher-quality data wins)
        existing_shows = load_boxoffice_file(target_date)
        if existing_shows:
            for s in existing_shows:
                if "error" in s:
                    continue
                sid = str(s["showtime_id"])
                merged_dict[sid] = merge_show(merged_dict.get(sid), s)
            print(f"📂 Merged {len(existing_shows)} existing {MODE} show(s) — base total: {len(merged_dict)}.")

        for movie in movies_for_date:
            movie_name = movie["name"]
            default_lang = movie.get("language", "Indian")
            print(f"  🎬 Scraping {movie_name} [{default_lang}] for {target_date.strftime('%Y-%m-%d')}")

            sources = []
            if movie.get("fstIds"):
                sources.append(("FST", fetch_fst_for_date(target_date, movie["fstIds"], default_lang)))
            if movie.get("tgvIds"):
                sources.append(("TGV", fetch_tgv_for_date(target_date, movie["tgvIds"], default_lang)))
            gsc_ids = get_gsc_ids(movie)
            if gsc_ids:
                sources.append(("GSC", fetch_gsc_for_date(target_date, gsc_ids, default_lang)))

            if not sources:
                print(f"    ⚠️ No chain IDs found for {movie_name}, skipping.")
                continue

            results = await asyncio.gather(*[src[1] for src in sources], return_exceptions=True)

            for (chain_name, _), result in zip(sources, results):
                if isinstance(result, Exception):
                    print(f"    ⚠️ {chain_name} fetch failed for {movie_name}: {result}")
                    continue
                fresh_shows = result
                print(
                    f"    ✅ {chain_name}: shows={len(fresh_shows)} "
                    f"sold={sum(s['totalSeatSold'] for s in fresh_shows)} "
                    f"gross=RM {round(sum(s['grossRevenueMYR'] for s in fresh_shows), 2)}"
                )
                for fresh in fresh_shows:
                    fresh["movie_title"] = movie_name
                    sid = str(fresh["showtime_id"])
                    merged_dict[sid] = merge_show(merged_dict.get(sid), fresh)

        merged_shows = list(merged_dict.values())
        print(f"🔄 After merging: {len(merged_shows)} shows.")

        error_shows = [s for s in merged_shows if "error" in s]
        save_boxoffice_file(target_date, merged_shows, error_shows)

    print("\n✅ Done.")


if __name__ == "__main__":
    print("🚀 Script started")
    try:
        asyncio.run(main())
    except Exception as e:
        print(f"❌ CRASH: {e}")
        import traceback
        traceback.print_exc()
        raise

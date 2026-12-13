# PREET SPORTS — Match Preview Graphics
# Additive module for the existing Streamlit thumbnail studio.
# Sources: CREX + Cricbuzz pages. Parsed values remain editable and are marked as
# extracted only when found in page text; the module never fills missing stats with guesses.

from __future__ import annotations

import io
import json
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from urllib.parse import parse_qs, unquote, urljoin, urlparse

import requests
import streamlit as st
from bs4 import BeautifulSoup
from PIL import Image, ImageDraw, ImageFont, ImageOps

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9",
}
TIMEOUT = (8, 22)

TEAM_ALIASES = {
    "ind": "India", "in": "India", "india": "India",
    "indw": "India Women", "ind-w": "India Women", "india women": "India Women",
    "sl": "Sri Lanka", "sri": "Sri Lanka", "sri lanka": "Sri Lanka",
    "slw": "Sri Lanka Women", "sl-w": "Sri Lanka Women", "sri lanka women": "Sri Lanka Women",
    "aus": "Australia", "australia": "Australia",
    "ausw": "Australia Women", "aus-w": "Australia Women", "australia women": "Australia Women",
    "eng": "England", "england": "England",
    "engw": "England Women", "eng-w": "England Women", "england women": "England Women",
    "pak": "Pakistan", "pakistan": "Pakistan",
    "pakw": "Pakistan Women", "pak-w": "Pakistan Women", "pakistan women": "Pakistan Women",
    "ban": "Bangladesh", "bangladesh": "Bangladesh",
    "banw": "Bangladesh Women", "ban-w": "Bangladesh Women", "bangladesh women": "Bangladesh Women",
    "sa": "South Africa", "rsa": "South Africa", "south africa": "South Africa",
    "saw": "South Africa Women", "sa-w": "South Africa Women", "south africa women": "South Africa Women",
    "nz": "New Zealand", "new zealand": "New Zealand",
    "nzw": "New Zealand Women", "nz-w": "New Zealand Women", "new zealand women": "New Zealand Women",
    "wi": "West Indies", "west indies": "West Indies",
    "wiw": "West Indies Women", "wi-w": "West Indies Women", "west indies women": "West Indies Women",
    "afg": "Afghanistan", "afghanistan": "Afghanistan",
    "zim": "Zimbabwe", "zimbabwe": "Zimbabwe",
    "ire": "Ireland", "ireland": "Ireland",
    "ned": "Netherlands", "netherlands": "Netherlands",
    "sco": "Scotland", "scotland": "Scotland",
    "nep": "Nepal", "nepal": "Nepal",
    "uae": "UAE", "usa": "USA", "oma": "Oman", "nam": "Namibia", "can": "Canada",
    # Major franchise teams
    "csk": "Chennai Super Kings", "mi": "Mumbai Indians", "rcb": "Royal Challengers Bengaluru",
    "kkr": "Kolkata Knight Riders", "srh": "Sunrisers Hyderabad", "rr": "Rajasthan Royals",
    "dc": "Delhi Capitals", "pbks": "Punjab Kings", "gt": "Gujarat Titans", "lsg": "Lucknow Super Giants",
}

PROFILE_HREF_RE = re.compile(r"/(?:profiles|players)/\d+", re.I)
ROLE_SUFFIX_RE = re.compile(
    r"\s+(?:WK[- ]?Batter|WK[- ]?Batsman|Batter|Batsman|Bowler|Batting Allrounder|Bowling Allrounder|All[- ]?Rounder)$",
    re.I,
)
SUPPORT_STAFF_RE = re.compile(r"\bsupport\s*staff\b|\bcoaching\s*staff\b", re.I)


def _clean(value: str) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _normalize_team_name(name: str) -> str:
    raw = _clean(name)
    if not raw:
        return ""
    cleaned = raw
    # Cricbuzz labels occur in both "India (15) Squad" and "India Squad (15)" forms.
    for _ in range(2):
        cleaned = re.sub(r"\s*\(\d+\)\s*$", "", cleaned)
        cleaned = re.sub(r"\s+(?:squad|players|team|playing\s*xi|xi|bench)\s*$", "", cleaned, flags=re.I)
    key = re.sub(r"[^a-z0-9 -]+", " ", cleaned.lower())
    key = re.sub(r"\s+", " ", key).strip()
    if key in TEAM_ALIASES:
        return TEAM_ALIASES[key]
    compact = key.replace("-", " ").strip()
    if compact in TEAM_ALIASES:
        return TEAM_ALIASES[compact]
    return cleaned


def _teams_match(a: str, b: str) -> bool:
    na = _normalize_team_name(a).lower()
    nb = _normalize_team_name(b).lower()
    if not na or not nb:
        return False
    return na == nb or na in nb or nb in na


def _valid_source_url(url: str, allowed_hosts=("crex.com", "icc-cricket.com")) -> bool:
    try:
        p = urlparse(url.strip())
        host = (p.hostname or "").lower()
        return p.scheme in ("http", "https") and any(host == h or host.endswith("." + h) for h in allowed_hosts)
    except Exception:
        return False


def _json_from_crex_html(html: str) -> dict:
    """CREX Angular SSR state is stored in #app-root-state with &q; escaped quotes."""
    soup = BeautifulSoup(html, "html.parser")
    node = soup.find("script", id="app-root-state", type="application/json")
    if not node:
        return {}
    raw = (node.string or node.get_text() or "").replace("&q;", '"').replace("&a;", "&")
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return {}


def _walk_dicts(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _walk_dicts(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk_dicts(child)


def fetch_match_source(url: str, source_type: str = "crex") -> dict:
    """Fetch a public source HTML page without discarding its embedded application state."""
    url = url.strip()
    allowed = ("crex.com",) if source_type == "crex" else (("icc-cricket.com",) if source_type == "icc" else ("cricbuzz.com",))
    if not _valid_source_url(url, allowed):
        return {"ok": False, "url": url, "error": f"Enter a valid {source_type.upper()} match URL."}
    try:
        response = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
        response.raise_for_status()
        html = response.text
        soup = BeautifulSoup(html, "html.parser")
        title = _clean(soup.title.get_text(" ", strip=True)) if soup.title else ""
        visible = _clean(soup.get_text(" ", strip=True))
        result = {"ok": True, "url": response.url, "status": response.status_code,
                  "title": title, "text": visible[:50000], "host": urlparse(response.url).netloc,
                  "html": html[:2_000_000]}
        if source_type == "crex":
            result["crex_state"] = _json_from_crex_html(html)
        elif source_type == "icc":
            result["icc_players"] = parse_icc_players(html)
        elif source_type == "cricbuzz":
            result["cricbuzz_squads"] = parse_cricbuzz_squads(html, response.url)
        return result
    except requests.HTTPError as exc:
        return {"ok": False, "url": url, "error": f"Source returned HTTP {exc.response.status_code}."}
    except requests.RequestException as exc:
        return {"ok": False, "url": url, "error": f"Could not fetch source: {exc}"}


def parse_icc_players(html: str) -> dict:
    """Extract only player rows actually present in ICC HTML; no squad guessing."""
    soup = BeautifulSoup(html, "html.parser")
    players = []
    seen = set()
    for img in soup.find_all("img"):
        name = _clean(img.get("alt") or img.get("title") or "")
        src = img.get("src") or img.get("data-src") or img.get("data-lazy-src") or ""
        if not name or not src or not any(x in src.lower() for x in ("/assets/players/", "/players/", "player_")):
            continue
        if name.lower() in {"icc", "icc logo", "header logo"} or "logo" in name.lower():
            continue
        key = (name.lower(), src)
        if key not in seen:
            seen.add(key)
            players.append({"name": name, "image": src, "status": "ICC page HTML"})
    text = _clean(soup.get_text(" ", strip=True))
    return {"players": players, "text": text[:30000],
            "has_lineup": bool(players), "note": "" if players else
            "ICC HTML contains a client-rendered match widget placeholder, not the scorecard XI. The page URL alone did not expose player rows or portraits in its static HTML."}


def _clean_cricbuzz_image_url(raw_src: str, page_url: str = "") -> str:
    """Resolve Cricbuzz / Next.js portrait URLs and upgrade tiny thumbnails."""
    src = (raw_src or "").strip()
    if not src or src.startswith("data:"):
        return ""
    # Pick the highest-resolution entry if srcset was passed.
    if "," in src and " " in src:
        parts = [p.strip().split(" ")[0] for p in src.split(",") if p.strip()]
        src = parts[-1] if parts else src.split(",")[0].strip().split(" ")[0]
    else:
        src = src.split(" ")[0]
    if src.startswith("//"):
        src = "https:" + src
    full = urljoin(page_url or "https://www.cricbuzz.com/", src)
    parsed = urlparse(full)
    # Unwrap Next.js image proxy URLs: /_next/image?url=https%3A%2F%2Fstatic.cricbuzz.com%2F...
    if "/_next/image" in parsed.path:
        qs = parse_qs(parsed.query)
        inner = (qs.get("url") or [""])[0]
        if inner:
            full = unquote(inner)
            if full.startswith("//"):
                full = "https:" + full
            elif full.startswith("/"):
                full = urljoin("https://static.cricbuzz.com/", full)
    parsed_final = urlparse(full)
    if parsed_final.path.startswith("/a/img/") and (parsed_final.hostname or "").lower().endswith("cricbuzz.com"):
        full = parsed_final._replace(scheme="https", netloc="static.cricbuzz.com").geturl()
    low = full.lower()
    if any(skip in low for skip in ("placeholder", "default-avatar", "/flags/", "cb_logo", "cricbuzz-logo", ".svg")):
        return ""
    # Upgrade tiny Cricbuzz CDN portraits (e.g. 40x40 / 50x50 / 75x75) to 225x225.
    if "cricbuzz.com/a/img/v1/" in low:
        full = re.sub(r"/v1/\d+x\d+/", "/v1/225x225/", full)
        full = re.sub(r"([?&])d=low\b", r"\1d=high", full)
    return full


_PROFILE_IMAGE_CACHE: dict[str, str] = {}
IMG_ATTRS = ("data-src", "data-lazy-src", "data-srcset", "data-original-src", "data-original", "srcset", "src")


def _cricbuzz_face_image_url(face_image_id) -> str:
    """Build official Cricbuzz CDN portrait URL from a numeric faceImageId."""
    if face_image_id in (None, "", 0, "0"):
        return ""
    digits = re.sub(r"\D+", "", str(face_image_id))
    if not digits or digits == "0":
        return ""
    return f"https://static.cricbuzz.com/a/img/v1/225x225/i1/c{digits}/i.jpg"


def _extract_image_from_player_dict(p: dict, page_url: str = "") -> str:
    """Extract a player portrait URL from any case/variant of image fields in Cricbuzz JSON."""
    if not isinstance(p, dict):
        return ""
    id_keys = {
        "faceimageid", "imageid", "faceimgid", "imgid",
        "image_id", "face_image_id", "headshotid", "photoid", "avatarid",
    }
    url_keys = {
        "imageurl", "imgurl", "image_url", "photo", "photourl",
        "headshot", "avatar", "pic", "image", "img",
    }
    for k, v in p.items():
        kl = str(k).lower()
        if kl in id_keys and v not in (None, "", 0, "0"):
            url = _cricbuzz_face_image_url(v)
            if url:
                return url
    for k, v in p.items():
        kl = str(k).lower()
        if kl not in url_keys or not v:
            continue
        if isinstance(v, (int, float)) or (isinstance(v, str) and v.strip().isdigit()):
            url = _cricbuzz_face_image_url(v)
            if url:
                return url
        elif isinstance(v, dict):
            nested = _extract_image_from_player_dict(v, page_url)
            if nested:
                return nested
            for subk in ("url", "src", "href", "id"):
                if v.get(subk):
                    cand = _cricbuzz_face_image_url(v[subk]) if subk == "id" else _clean_cricbuzz_image_url(str(v[subk]), page_url)
                    if cand:
                        return cand
        elif isinstance(v, str):
            cand = _clean_cricbuzz_image_url(v, page_url)
            if cand:
                return cand
    return ""


def _fetch_cricbuzz_profile_portrait(profile_url: str) -> str:
    """Fallback: fetch a player's Cricbuzz profile page and extract their portrait URL."""
    if not profile_url:
        return ""
    if profile_url in _PROFILE_IMAGE_CACHE:
        return _PROFILE_IMAGE_CACHE[profile_url]
    img_url = ""
    try:
        resp = requests.get(profile_url, headers=HEADERS, timeout=(4, 8))
        if resp.status_code == 200 and resp.text:
            phtml = resp.text
            # 1. Check faceImageId / imageId in profile JSON/RSC
            m_id = re.search(r'"(?:faceImageId|imageId|faceImgId|faceimageid)"\s*:\s*"?(\d{4,9})"?', phtml, re.I)
            if m_id:
                img_url = _cricbuzz_face_image_url(m_id.group(1))
            # 2. Check og:image meta tag if it points to Cricbuzz player CDN
            if not img_url:
                psoup = BeautifulSoup(phtml, "html.parser")
                og = psoup.find("meta", property="og:image") or psoup.find("meta", attrs={"name": "og:image"})
                if og and og.get("content") and "/i1/c" in og.get("content", ""):
                    img_url = _clean_cricbuzz_image_url(og["content"], profile_url)
            # 3. Direct static.cricbuzz.com/a/img/v1/.../i1/c<digits>/ URL in profile HTML
            if not img_url:
                m_cdn = re.search(r'https?://static\.cricbuzz\.com/a/img/v1/[^"\\\s]+/i1/c\d+/[^"\\\s]+\.(?:jpg|jpeg|png|webp)', phtml, re.I)
                if m_cdn:
                    img_url = _clean_cricbuzz_image_url(m_cdn.group(0), profile_url)
    except Exception:
        img_url = ""
    _PROFILE_IMAGE_CACHE[profile_url] = img_url
    return img_url


def _attach_cricbuzz_portraits(
    players: list[dict],
    soup: BeautifulSoup,
    html: str,
    page_url: str = "",
    fetch_profiles: bool = True,
) -> None:
    """Attach portraits to extracted players via DOM cards, img alt/title, RSC URLs, and profile fallback."""
    if not players:
        return

    # Pass A: Match rendered <a href="/profiles/{pid}..."> cards in the same HTML
    img_by_pid: dict[str, str] = {}
    for a in soup.find_all("a", href=PROFILE_HREF_RE):
        m_pid = re.search(r"/(?:profiles|players)/(\d+)", a.get("href", ""), re.I)
        if not m_pid:
            continue
        pid = m_pid.group(1)
        if pid in img_by_pid:
            continue
        node = a
        found = ""
        for _ in range(4):
            if node is None or not hasattr(node, "find_all"):
                break
            if node is not a and len(node.find_all("a", href=PROFILE_HREF_RE)) > 1:
                break
            for img in node.find_all(["img", "source"]):
                for attr in IMG_ATTRS:
                    cand = _clean_cricbuzz_image_url(img.get(attr) or "", page_url)
                    if cand:
                        found = cand
                        break
                if found:
                    break
            if found:
                break
            node = node.parent
        if found:
            img_by_pid[pid] = found

    # Pass B: Match <img alt/title> across the page by exact or normalized name
    img_by_name: dict[str, str] = {}
    img_by_norm: dict[str, str] = {}
    for img in soup.find_all("img"):
        alt = _clean(img.get("alt") or img.get("title") or "")
        if not alt:
            continue
        for attr in IMG_ATTRS:
            cleaned = _clean_cricbuzz_image_url(img.get(attr) or "", page_url)
            if cleaned:
                img_by_name.setdefault(alt.casefold(), cleaned)
                norm_alt = _normalize_player_key(alt)
                if norm_alt:
                    img_by_norm.setdefault(norm_alt, cleaned)
                break

    # Pass C: Scan raw HTML + unescaped RSC text for static.cricbuzz.com/a/img/.../c<id>/<slug>.jpg
    img_by_slug: dict[str, str] = {}
    unescaped_html = html.replace('\\"', '"').replace("\/", "/")
    for m_url in re.finditer(
        r'https?://static\.cricbuzz\.com/a/img/v1/[^"\s<>]+/i1/c\d+/([a-z0-9-]+)\.(?:jpg|jpeg|png|webp)(?:\?[^"\s<>]*)?',
        unescaped_html,
        re.I,
    ):
        slug_key = m_url.group(1).lower().strip("-")
        if slug_key and slug_key not in {"i", "default", "placeholder"}:
            cleaned = _clean_cricbuzz_image_url(m_url.group(0), page_url)
            if cleaned:
                img_by_slug.setdefault(slug_key, cleaned)

    for p in players:
        if p.get("image"):
            continue
        m_pid = re.search(r"/(?:profiles|players)/(\d+)", p.get("profile_url", ""), re.I)
        if m_pid and m_pid.group(1) in img_by_pid:
            p["image"] = img_by_pid[m_pid.group(1)]
            continue
        pname = p.get("name", "")
        hit = img_by_name.get(pname.casefold()) or img_by_norm.get(_normalize_player_key(pname))
        if hit:
            p["image"] = hit
            continue
        slug_candidate = re.sub(r"[^a-z0-9]+", "-", pname.lower()).strip("-")
        if slug_candidate and slug_candidate in img_by_slug:
            p["image"] = img_by_slug[slug_candidate]

    # Pass D: Concurrent profile-page fallback for players still missing portraits
    if not fetch_profiles:
        return
    missing = [p for p in players if not p.get("image") and p.get("profile_url")]
    if not missing:
        return
    with ThreadPoolExecutor(max_workers=8) as pool:
        future_map = {pool.submit(_fetch_cricbuzz_profile_portrait, p["profile_url"]): p for p in missing[:36]}
        for fut in as_completed(future_map):
            player_obj = future_map[fut]
            try:
                url = fut.result()
                if url:
                    player_obj["image"] = url
            except Exception:
                pass


def _teams_from_cricbuzz_meta(soup: BeautifulSoup, page_url: str = "") -> tuple[str, str]:
    """Infer (team1, team2) names from Cricbuzz URL slug or <title>."""
    path_parts = urlparse(page_url or "").path.lower().split("/")
    slug = next((p for p in path_parts if "-vs-" in p), "")
    if slug:
        m = re.search(r"^([a-z0-9]+(?:w)?)-vs-([a-z0-9]+(?:w)?)(?:-|$)", slug)
        if m:
            t1 = _normalize_team_name(m.group(1))
            t2 = _normalize_team_name(m.group(2))
            if t1 and t2 and t1.casefold() != t2.casefold():
                return t1, t2
    title = _clean(soup.title.get_text(" ", strip=True)) if soup.title else ""
    m = re.search(r"([A-Za-z][A-Za-z .&-]{1,30}?)\s+vs\s+([A-Za-z][A-Za-z .&-]{1,30}?)(?:,|\||-|Squads|Match|$)", title, re.I)
    if m:
        t1 = _normalize_team_name(m.group(1))
        t2 = _normalize_team_name(m.group(2))
        if t1 and t2 and t1.casefold() != t2.casefold():
            return t1, t2
    return "", ""


def _extract_balanced_json_objects(text: str, anchor_pattern: str, max_hits: int = 8) -> list[dict]:
    """Extract balanced JSON objects around a regex anchor inside script text."""
    results = []
    decoder = json.JSONDecoder()
    for match in re.finditer(anchor_pattern, text):
        if len(results) >= max_hits:
            break
        pos = match.start()
        # Walk backward to the enclosing '{'
        start = text.rfind("{", max(0, pos - 400), pos + 1)
        if start == -1:
            continue
        try:
            obj, _ = decoder.raw_decode(text, start)
            if isinstance(obj, dict):
                results.append(obj)
        except ValueError:
            continue
    return results


def _players_from_json_team_block(team_block: dict, team_name: str, page_url: str = "") -> list[dict]:
    """Extract player dicts (skipping support staff) from a Cricbuzz JSON team block."""
    if not isinstance(team_block, dict):
        return []
    raw_players = []
    # Cricbuzz JSON can store players under `players` (dict of sections or list) or `player` (list).
    container = team_block.get("players") or team_block.get("player") or team_block.get("squad") or []
    if isinstance(container, dict):
        for section_key, section_val in container.items():
            if SUPPORT_STAFF_RE.search(str(section_key)):
                continue
            if isinstance(section_val, list):
                raw_players.extend(section_val)
            elif isinstance(section_val, dict) and isinstance(section_val.get("player"), list):
                raw_players.extend(section_val["player"])
    elif isinstance(container, list):
        for item in container:
            if isinstance(item, dict) and isinstance(item.get("player"), list):
                cat = str(item.get("category") or item.get("title") or "")
                if SUPPORT_STAFF_RE.search(cat):
                    continue
                raw_players.extend(item["player"])
            elif isinstance(item, dict):
                raw_players.append(item)

    extracted, seen = [], set()
    for p in raw_players:
        if not isinstance(p, dict):
            continue
        if p.get("isSupportStaff") or p.get("isHeader"):
            continue
        role = _clean(p.get("role") or p.get("playingRole") or "")
        if SUPPORT_STAFF_RE.search(role):
            continue
        name = _clean(p.get("name") or p.get("fullName") or p.get("nickName") or "")
        if not name or len(name) > 55:
            continue
        key = name.casefold()
        if key in seen:
            continue
        seen.add(key)
        img_url = _extract_image_from_player_dict(p, page_url)
        pid = p.get("id") or p.get("playerId")
        profile_url = f"https://www.cricbuzz.com/profiles/{pid}" if pid else ""
        tags = []
        if p.get("captain"):
            tags.append("C")
        if p.get("keeper"):
            tags.append("WK")
        display_name = f"{name} ({', '.join(tags)})" if tags else name
        extracted.append({
            "name": name,
            "display_name": display_name,
            "role": role,
            "team": team_name,
            "image": img_url,
            "profile_url": profile_url,
            "status": "Cricbuzz embedded JSON",
        })
    return extracted


def _parse_cricbuzz_embedded_json(html: str, page_url: str = "") -> tuple[str, str, list[dict], list[dict]] | None:
    """Strategy 1: Parse squad JSON from __NEXT_DATA__ or Next.js RSC self.__next_f.push scripts."""
    soup = BeautifulSoup(html, "html.parser")
    candidates = []

    next_data = soup.find("script", id="__NEXT_DATA__")
    if next_data and (next_data.string or next_data.get_text()):
        try:
            candidates.append(json.loads(next_data.string or next_data.get_text()))
        except ValueError:
            pass

    # Collect Next.js App Router RSC payload strings and unescape them.
    rsc_chunks = []
    for script in soup.find_all("script"):
        txt = script.string or script.get_text() or ""
        if not txt:
            continue
        if "__next_f.push" in txt:
            for m in re.finditer(r'self\.__next_f\.push\(\[\s*\d+\s*,\s*"((?:\\.|[^"\\])*)"\s*\]\)', txt):
                try:
                    rsc_chunks.append(json.loads('"' + m.group(1) + '"'))
                except ValueError:
                    pass
        elif '"team1"' in txt and '"team2"' in txt:
            candidates.extend(_extract_balanced_json_objects(txt, r'"team1"\s*:', max_hits=6))

    if rsc_chunks:
        combined_rsc = "".join(rsc_chunks)
        candidates.extend(_extract_balanced_json_objects(combined_rsc, r'"team1"\s*:', max_hits=10))

    for root in candidates:
        for obj in _walk_dicts(root):
            t1_obj = obj.get("team1")
            t2_obj = obj.get("team2")
            if not (isinstance(t1_obj, dict) and isinstance(t2_obj, dict)):
                continue
            t1_meta = t1_obj.get("team") if isinstance(t1_obj.get("team"), dict) else t1_obj
            t2_meta = t2_obj.get("team") if isinstance(t2_obj.get("team"), dict) else t2_obj
            t1_name = _normalize_team_name(
                t1_meta.get("teamName") or t1_meta.get("name") or t1_meta.get("teamSName") or ""
            )
            t2_name = _normalize_team_name(
                t2_meta.get("teamName") or t2_meta.get("name") or t2_meta.get("teamSName") or ""
            )
            p1 = _players_from_json_team_block(t1_obj, t1_name or "Team A", page_url)
            p2 = _players_from_json_team_block(t2_obj, t2_name or "Team B", page_url)
            if p1 and p2:
                return (t1_name or "Team A"), (t2_name or "Team B"), p1, p2
    return None


def _extract_anchor_player_info(anchor, page_url: str = "") -> dict | None:
    """Extract clean player name, role, portrait image, and profile URL from a player <a>."""
    href = anchor.get("href", "")
    if not PROFILE_HREF_RE.search(href):
        return None

    # Prefer the player's own name text rather than concatenated role/subtext.
    parts = [_clean(s) for s in anchor.stripped_strings if _clean(s)]
    role = ""
    if parts:
        raw_name = parts[0]
        if len(parts) >= 2:
            role_candidate = parts[1]
            if re.search(r"batter|batsman|bowler|allrounder|all-rounder|wk|keeper", role_candidate, re.I):
                role = role_candidate
    else:
        raw_name = _clean(anchor.get_text(" ", strip=True))

    name = ROLE_SUFFIX_RE.sub("", raw_name)
    name = re.sub(r"\s*\((?:C|VC|WK|C\s*&\s*WK|WK\s*&\s*C)\)\s*$", "", name, flags=re.I).strip()
    name = re.sub(r"\s*\([^)]*\)\s*$", "", name).strip()
    if not name or len(name) > 55 or name.lower() in {"squad", "support staff", "players", "playing xi", "bench"}:
        return None

    # Search for a portrait <img> strictly within this player's own card (never crossing
    # into a container that holds multiple player profile links).
    img_url = ""
    node = anchor
    for _ in range(4):
        if node is None or not hasattr(node, "find_all"):
            break
        if node is not anchor and len(node.find_all("a", href=PROFILE_HREF_RE)) > 1:
            break
        for img in node.find_all("img"):
            for attr in ("data-src", "data-lazy-src", "data-srcset", "data-original-src",
                     "data-original", "srcset", "src"):
                candidate = _clean_cricbuzz_image_url(img.get(attr) or "", page_url)
                if candidate:
                    img_url = candidate
                    break
            if img_url:
                break
        if img_url:
            break
        node = node.parent

    return {
        "name": name,
        "role": role,
        "image": img_url,
        "profile_url": urljoin(page_url or "https://www.cricbuzz.com/", href),
        "status": "Cricbuzz squad page",
    }


def _node_classes(node) -> str:
    if not node or not hasattr(node, "get"):
        return ""
    cls = node.get("class") or []
    return " ".join(cls).lower() if isinstance(cls, list) else str(cls).lower()


def _card_side_hint(anchor) -> str:
    """Detect whether a player card uses explicit left/right styling classes."""
    node = anchor
    for _ in range(4):
        if node is None:
            break
        if node is not anchor and hasattr(node, "find_all") and len(node.find_all("a", href=PROFILE_HREF_RE)) > 1:
            break
        cls = _node_classes(node)
        if any(tok in cls for tok in ("cb-player-card-right", "cb-play11-rt-col", "cb-sqd-rt-col", "flex-row-reverse", "text-right", "justify-end")):
            return "right"
        if any(tok in cls for tok in ("cb-player-card-left", "cb-play11-lft-col", "cb-sqd-lft-col", "text-left", "justify-start")):
            return "left"
        node = node.parent
    return ""


def _split_anchors_two_columns(anchors: list) -> tuple[list, list, str]:
    """Split side-by-side Cricbuzz squad anchors into (left_anchors, right_anchors, method)."""
    if len(anchors) < 2:
        return [], [], ""

    # 1. Explicit left/right card classes (classic cb-player-card-left/right or Tailwind flex-row-reverse/text-right)
    left_styled, right_styled, neutral = [], [], []
    for a in anchors:
        side = _card_side_hint(a)
        if side == "left":
            left_styled.append(a)
        elif side == "right":
            right_styled.append(a)
        else:
            neutral.append(a)
    if left_styled and right_styled:
        return left_styled, right_styled, "css-left-right-cards"
    # Often only the right side has `flex-row-reverse` / `text-right` while the left side is default.
    if right_styled and neutral and len(right_styled) >= 3 and len(neutral) >= 3:
        return neutral, right_styled, "css-right-reversed-cards"

    # 2. Lowest Common Ancestor (LCA) two-column container split (left column div vs right column div)
    def ancestor_chain(tag):
        chain = []
        cur = tag
        while cur is not None:
            chain.append(cur)
            cur = cur.parent
        return list(reversed(chain))

    chains = [ancestor_chain(a) for a in anchors]
    min_len = min(len(c) for c in chains)
    lca = None
    lca_idx = 0
    for idx in range(min_len):
        first = chains[0][idx]
        if all(c[idx] is first for c in chains):
            lca = first
            lca_idx = idx
        else:
            break

    if lca is not None:
        # Group anchors by which direct child of LCA they descend from.
        buckets = []
        bucket_map = {}
        for a, ch in zip(anchors, chains):
            if lca_idx + 1 >= len(ch):
                continue
            child = ch[lca_idx + 1]
            cid = id(child)
            if cid not in bucket_map:
                bucket_map[cid] = []
                buckets.append((child, bucket_map[cid]))
            bucket_map[cid].append(a)

        # Case A: Two sibling column containers (each containing multiple players)
        populated = [(child, items) for child, items in buckets if len(items) >= 3]
        if len(populated) == 2:
            return populated[0][1], populated[1][1], "dom-two-column-containers"

        # Case B: Multiple paired rows where each row has 2 direct child cells (left cell, right cell)
        row_left, row_right = [], []
        paired_rows = 0
        for row_node, items in buckets:
            if len(items) == 2:
                row_left.append(items[0])
                row_right.append(items[1])
                paired_rows += 1
        if paired_rows >= 4 and len(row_left) >= 4 and len(row_right) >= 4:
            return row_left, row_right, "dom-paired-rows"

    return [], [], ""


def parse_cricbuzz_squads(html: str, page_url: str = "", team_a_hint: str = "", team_b_hint: str = "", fetch_profiles: bool = True) -> dict:
    """Parse Cricbuzz squads for any two teams using embedded JSON first, then 2-column & sequential DOM."""
    soup = BeautifulSoup(html, "html.parser")
    meta_t1, meta_t2 = _teams_from_cricbuzz_meta(soup, page_url)
    hint_a = _normalize_team_name(team_a_hint)
    hint_b = _normalize_team_name(team_b_hint)

    # Strategy 1: Embedded structured JSON (Next.js __NEXT_DATA__ / RSC self.__next_f.push)
    json_res = _parse_cricbuzz_embedded_json(html, page_url)
    if json_res:
        t1_name, t2_name, t1_players, t2_players = json_res
        all_players = t1_players + t2_players
        _attach_cricbuzz_portraits(all_players, soup, html, page_url, fetch_profiles=fetch_profiles)
        return _build_cricbuzz_result(
            t1_name, t2_name, t1_players, t2_players, [],
            team_markers=[{"team": t1_name, "source": "json"}, {"team": t2_name, "source": "json"}],
            method="embedded-json",
        )

    # Collect short team markers from headings/labels (supporting ANY team in TEAM_ALIASES or hints)
    allowed_team_names = set(TEAM_ALIASES.values())
    if meta_t1:
        allowed_team_names.add(meta_t1)
    if meta_t2:
        allowed_team_names.add(meta_t2)
    if hint_a:
        allowed_team_names.add(hint_a)
    if hint_b:
        allowed_team_names.add(hint_b)

    def detect_marker_team(node) -> str:
        raw = _clean(node.get_text(" ", strip=True))
        if not raw or len(raw) > 40:
            return ""
        norm = _normalize_team_name(raw)
        if not norm:
            return ""
        # Check against known team names / hints (exact match after stripping counters & "squad")
        for candidate in allowed_team_names:
            if norm.casefold() == candidate.casefold():
                return candidate
        return ""

    # Identify Support Staff boundary so coaches/physios don't pollute playing squads.
    support_nodes = set()
    for node in soup.find_all(["h1", "h2", "h3", "h4", "h5", "h6", "div", "span", "p"]):
        txt = _clean(node.get_text(" ", strip=True))
        if txt and len(txt) <= 30 and SUPPORT_STAFF_RE.fullmatch(txt):
            support_nodes.add(id(node))

    # Walk DOM in document order: collect team markers and squad player anchors (stopping at Support Staff).
    team_markers = []
    ordered_unique_teams = []
    squad_anchors = []
    sequential_pairs = []  # (current_team, anchor)
    current_team = ""
    in_support_staff = False

    for node in soup.find_all(["h1", "h2", "h3", "h4", "h5", "h6", "div", "section", "span", "p", "a"]):
        if id(node) in support_nodes:
            in_support_staff = True
            continue
        if node.name != "a":
            if node.name in {"div", "section", "span", "p"} and len(_clean(node.get_text(" ", strip=True))) > 35:
                continue
            tm = detect_marker_team(node)
            if tm:
                current_team = tm
                team_markers.append({
                    "team": tm, "tag": node.name,
                    "class": _node_classes(node)[:100],
                    "text": _clean(node.get_text(" ", strip=True))[:80],
                })
                if tm not in ordered_unique_teams:
                    ordered_unique_teams.append(tm)
            continue

        if in_support_staff:
            continue
        # Skip anchors inside header/nav/footer chrome
        if node.find_parent(["header", "nav", "footer"]):
            continue
        href = node.get("href", "")
        if not PROFILE_HREF_RE.search(href):
            continue
        squad_anchors.append(node)
        sequential_pairs.append((current_team, node))

    # Match URL / CREX hints define team order; a single detected DOM heading
    # must never reorder the teams.
    if meta_t1 and meta_t2:
        t1_name, t2_name = meta_t1, meta_t2
    elif hint_a and hint_b:
        t1_name, t2_name = hint_a, hint_b
    elif len(ordered_unique_teams) >= 2:
        t1_name, t2_name = ordered_unique_teams[0], ordered_unique_teams[1]
    elif len(ordered_unique_teams) == 1:
        only = ordered_unique_teams[0]
        other = next((x for x in (meta_t1, meta_t2, hint_a, hint_b)
                      if x and not _teams_match(x, only)), "Team B")
        if meta_t1 or hint_a:
            t1_name, t2_name = meta_t1 or hint_a, meta_t2 or hint_b or other
        else:
            t1_name, t2_name = only, other
    else:
        t1_name, t2_name = "Team A", "Team B"

    def build_player_list(anchor_list, team_label):
        out, seen = [], set()
        for a in anchor_list:
            info = _extract_anchor_player_info(a, page_url)
            if not info:
                continue
            key = info["name"].casefold()
            if key in seen:
                continue
            seen.add(key)
            info["team"] = team_label
            out.append(info)
        return out

    # Prefer explicit team-heading groups when BOTH are present. If one heading
    # is missing, fall back to the actual two-column player-card layout.
    seq_t1 = [a for tm, a in sequential_pairs if _teams_match(tm, t1_name)]
    seq_t2 = [a for tm, a in sequential_pairs if _teams_match(tm, t2_name)]
    seq_un = [a for tm, a in sequential_pairs if tm and
              not _teams_match(tm, t1_name) and not _teams_match(tm, t2_name)]

    t1_players = build_player_list(seq_t1, t1_name)
    t2_players = build_player_list(seq_t2, t2_name)
    unassigned = build_player_list(seq_un, "Unassigned")
    method = "sequential-dom-headings"

    if not (t1_players and t2_players):
        left_anchors, right_anchors, split_method = _split_anchors_two_columns(squad_anchors)
        left_players = build_player_list(left_anchors, t1_name)
        right_players = build_player_list(right_anchors, t2_name)
        # Accept a visual split only when both sides contain meaningful rosters.
        if len(left_players) >= 3 and len(right_players) >= 3:
            t1_players, t2_players, unassigned = left_players, right_players, []
            method = split_method or "two-column-dom"

    all_players = t1_players + t2_players + unassigned

    _attach_cricbuzz_portraits(all_players, soup, html, page_url, fetch_profiles=fetch_profiles)

    return _build_cricbuzz_result(t1_name, t2_name, t1_players, t2_players, unassigned, team_markers, method)


def _build_cricbuzz_result(
    t1_name: str,
    t2_name: str,
    t1_players: list[dict],
    t2_players: list[dict],
    unassigned: list[dict],
    team_markers: list[dict],
    method: str,
) -> dict:
    all_players = t1_players + t2_players + unassigned
    has_squads = bool(t1_players and t2_players)
    # Keep legacy keys ("india", "sri_lanka") populated when relevant while exposing generic team1/team2.
    india = t1_players if _teams_match(t1_name, "India") else (t2_players if _teams_match(t2_name, "India") else [])
    sri_lanka = t1_players if _teams_match(t1_name, "Sri Lanka") else (t2_players if _teams_match(t2_name, "Sri Lanka") else [])
    return {
        "team1_name": t1_name,
        "team2_name": t2_name,
        "team1_players": t1_players,
        "team2_players": t2_players,
        "players": all_players,
        "india": india,
        "sri_lanka": sri_lanka,
        "unassigned": unassigned,
        "method": method,
        "team_markers": team_markers[:30],
        "player_samples": [
            {
                "name": p["name"],
                "team": p["team"],
                "has_image": bool(p.get("image")),
                "image": p.get("image", ""),
                "profile_url": p.get("profile_url", ""),
            }
            for p in all_players[:24]
        ],
        "image_count": sum(bool(p.get("image")) for p in all_players),
        "has_squads": has_squads,
        "note": "" if has_squads else (
            f"Cricbuzz HTML fetched ({method}), but only {len(t1_players)} {t1_name} and "
            f"{len(t2_players)} {t2_name} player profiles were confidently grouped "
            f"({len(unassigned)} unassigned). The app will not put a mixed list into either team box."
        ),
    }


def _crex_state_bundle(crex: dict) -> dict:
    state = crex.get("crex_state") or {}
    meta_rows = state.get("https://stats.crickapi.com/live/getMatchMetaData") or []
    meta = meta_rows[0] if meta_rows else {}
    sv = state.get("https://api.goscorer.com/api/v3/getSV3") or {}
    iv = state.get("https://api.goscorer.com/api/v3/getIV4?key=" + str((state.get("match-10MF") or {}).get("fkey", ""))) or {}
    mapping = state.get("https://oc.crickapi.com/mapping/getHomeMapDatamatchinfo") or {}
    names = {str(x.get("f_key")): x.get("n") for x in mapping.get("p", []) if isinstance(x, dict)}
    venue_map = {str(x.get("f_key")): x.get("n") for x in mapping.get("v", []) if isinstance(x, dict)}
    series_map = {str(x.get("f_key")): x.get("n") for x in mapping.get("s", []) if isinstance(x, dict)}
    pre = state.get("https://stats.crickapi.com/live/getPreLiveStats") or {}
    match = state.get("match-10MF") or {}
    team_a = _clean(sv.get("team1") or meta.get("team1") or (match.get("team1") or {}).get("name"))
    team_b = _clean(sv.get("team2") or meta.get("team2") or (match.get("team2") or {}).get("name"))
    team1_key, team2_key = str(sv.get("t1f") or "P"), str(sv.get("t2f") or "W")
    h2h_rows = (pre.get("tcd") or {}).get("t") or []
    h2h = {str(x.get("tf")): x for x in h2h_rows if isinstance(x, dict)}
    a_h2h, b_h2h = h2h.get(team1_key, {}), h2h.get(team2_key, {})
    venue_key = str(match.get("vf") or (iv.get("v") or ""))
    venue_name = _clean(meta.get("v") or match.get("v") or venue_map.get(venue_key, ""))
    series_name = _clean(series_map.get(str(match.get("sf") or sv.get("sf") or ""), ""))
    player_rows = []
    for key, player_name in names.items():
        player_rows.append({"name": player_name, "crex_id": key, "image": "",
                            "team": "", "status": "CREX squad pool; XI not confirmed"})
    recent_form = ""
    venue_stats = {
        "venue": venue_name,
        "venue_sample": (pre.get("tcd") or {}).get("v") or [],
        "venue_profile": iv.get("va") or {},
        "venue_splits": iv.get("vsp") or {},
        "bowling_split": iv.get("bs") or {},
        "note": "Only fields present in the CREX embedded state are shown; empty/zero venue sample is not converted into invented averages."
    }
    return {
        "team_a": team_a or "TEAM A", "team_b": team_b or "TEAM B",
        "competition": series_name, "date_venue": " • ".join(x for x in [meta.get("t") or match.get("t"), venue_name] if x),
        "ground": venue_name, "h2h_score": f"{a_h2h.get('w','—')} - {b_h2h.get('w','—')}" if a_h2h or b_h2h else _clean(iv.get("hth") or ""),
        "h2h_label": "CREX HEAD-TO-HEAD SAMPLE",
        "h2h_note": f"Sample: {a_h2h.get('tm','?')} meetings • Avg scores {a_h2h.get('avg','—')} / {b_h2h.get('avg','—')}" if a_h2h or b_h2h else "",
        "form_a": recent_form, "form_b": "",
        "players_a": [], "players_b": [], "player_pool": player_rows,
        "venue_stats": venue_stats, "avg_score": "",
        "pace_wkts": str((iv.get("bs") or {}).get("f") or ""),
        "spin_wkts": str((iv.get("bs") or {}).get("s") or ""),
        "toss_note": "", "pitch_note": "",
        "raw_state": state
    }


def _crex_visible_bundle(crex: dict) -> dict:
    """Parse the visible CREX match-up sections from HTML text as a reliable fallback."""
    html = crex.get("html") or ""
    soup = BeautifulSoup(html, "html.parser")
    lines = [_clean(x) for x in soup.stripped_strings]
    lines = [x for x in lines if x]
    text = "\n".join(lines)

    slug = urlparse(crex.get("url", "")).path.lower().split("/")
    match_slug = next((part for part in slug if "-vs-" in part), "")
    code_pair = re.search(r"(?:^|/)([a-z]{2,5})-vs-([a-z]{2,5})(?:-|$)", match_slug)
    team_a = TEAM_ALIASES.get(code_pair.group(1), "") if code_pair else ""
    team_b = TEAM_ALIASES.get(code_pair.group(2), "") if code_pair else ""
    if not team_a or not team_b:
        m = re.search(r"#\s*([A-Z]{2,5})\s+vs\s+([A-Z]{2,5}),", text)
        if m:
            team_a = team_a or TEAM_ALIASES.get(m.group(1).lower(), m.group(1))
            team_b = team_b or TEAM_ALIASES.get(m.group(2).lower(), m.group(2))

    def after(label, pattern):
        m = re.search(pattern, text, re.I | re.S)
        return _clean(m.group(1)) if m else ""

    date_venue = ""
    m = re.search(r"(?:Sunday|Monday|Tuesday|Wednesday|Thursday|Friday|Saturday),?\s*\d{1,2}\s+\w+,?\s+\d{1,2}:\d{2}\s*(?:AM|PM).*?\n([^\n]+)", text, re.I)
    if m:
        date_venue = m.group(0).replace("\n", " • ")
    else:
        m = re.search(r"(?:Sunday|Monday|Tuesday|Wednesday|Thursday|Friday|Saturday),?\s*\d{1,2}\s+\w+,?\s+\d{1,2}:\d{2}\s*(?:AM|PM)", text, re.I)
        if m:
            date_venue = m.group(0)

    ground = date_venue.split("•")[-1].strip() if "•" in date_venue else after("ground", r"(?:Venue|Ground)\s*\n([^\n]+)")
    h2h = after("h2h", r"vs Head to Head\s*\n\(Last\s+\d+\s+matches\)\s*\n([0-9]+\s*-\s*[0-9]+)")
    h2h_label = after("h2h label", r"vs Head to Head\s*\n\((Last\s+\d+\s+matches)\)")
    form_a = ""
# PREET SPORTS — Match Preview Graphics
# Additive module for the existing Streamlit thumbnail studio.
# Sources: CREX + Cricbuzz pages. Parsed values remain editable and are marked as
# extracted only when found in page text; the module never fills missing stats with guesses.

from __future__ import annotations

import asyncio
import gc
import io
import json
import re
import shutil
import subprocess
import tempfile
import wave
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from urllib.parse import parse_qs, unquote, urljoin, urlparse

import requests
import streamlit as st
from bs4 import BeautifulSoup
import os
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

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


def _normalize_cricbuzz_squads_url(url: str) -> str:
    """Convert any Cricbuzz match tab URL (live scores, scorecard, facts, mobile) to its /cricket-match-squads/ URL."""
    parsed = urlparse(url.strip())
    host = (parsed.hostname or "").lower()
    if not (host == "cricbuzz.com" or host.endswith(".cricbuzz.com")):
        return url.strip()
    m = re.search(
        r"/(?:live-cricket-scores|live-cricket-scorecard|cricket-scores|cricket-match-facts|cricket-match-highlights|cricket-full-commentary|cricket-match-squads)/(\d+)(/[^?#]*)?",
        parsed.path,
        re.I,
    )
    if not m:
        return url.strip()
    match_id = m.group(1)
    slug = (m.group(2) or "").rstrip("/")
    return f"https://www.cricbuzz.com/cricket-match-squads/{match_id}{slug}"


def fetch_match_source(url: str, source_type: str = "crex") -> dict:
    """Fetch a public source HTML page without discarding its embedded application state."""
    url = url.strip()
    allowed = ("crex.com",) if source_type == "crex" else (("icc-cricket.com",) if source_type == "icc" else ("cricbuzz.com",))
    if not _valid_source_url(url, allowed):
        return {"ok": False, "url": url, "error": f"Enter a valid {source_type.upper()} match URL."}
    if source_type == "cricbuzz":
        url = _normalize_cricbuzz_squads_url(url)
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
        full = re.sub(r"/v1/\d+x\d+/", "/v1/300x300/", full)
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
    return f"https://static.cricbuzz.com/a/img/v1/300x300/i1/c{digits}/i.jpg"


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


def _parse_crex_recent_matches(text: str) -> list[str]:
    """Extract 'Recent Matches on <Venue>' rows from CREX HTML/text."""
    m_sec = re.search(
        r"Recent\s+Matches\s+on\s*\n[^\n]+\n(.*?)(?:\n(?:Umpires|Team\s+Comparison|IND\s+vs|Head\s+to\s+Head|Playing\s+XI|Squads|Fantasy|Disclaimer|More\s+Matches)\b|$)",
        text,
        re.I | re.S,
    )
    if not m_sec:
        m_sec = re.search(r"Recent\s+Matches\s+on[^\n]*\n(.*?)(?:\nUmpires\b|$)", text, re.I | re.S)
    if not m_sec:
        return []

    block = m_sec.group(1)
    raw_lines = [_clean(x) for x in block.splitlines() if _clean(x)]
    # Stop if another major section header appears
    cleaned_lines = []
    for ln in raw_lines:
        if re.search(r"(?:Team\s+Comparison|Head\s+to\s+Head|Umpires|Venue\s+Stats|Pitch\s+Report|Weather)", ln, re.I):
            break
        cleaned_lines.append(ln)

    score_re = re.compile(r"^\d{1,3}(?:/\d{1,2})?$")
    over_re = re.compile(r"^\d{1,2}\.\d$")
    team_code_re = re.compile(r"^[A-Z]{2,6}(?:-[A-Z0-9]{1,3})?$")
    won_re = re.compile(r"\b(?:won|tied|abandoned|no\s+result|draw)\b", re.I)

    matches = []
    # Walk through lines looking for "<Result> Won" anchors which sit right in the middle of each CREX match row
    used_indices = set()
    for idx, ln in enumerate(cleaned_lines):
        if not won_re.search(ln) or len(ln) > 45:
            continue
        # Left side (before idx): team1 code, score1, overs1
        left_slice = cleaned_lines[max(0, idx - 5):idx]
        # Right side (after idx): match label (e.g. "3rd ODI, SA vs IND 2025"), team2 code, overs2/score2
        right_slice = cleaned_lines[idx + 1:min(len(cleaned_lines), idx + 7)]

        t1, sc1, ov1 = "", "", ""
        for tok in reversed(left_slice):
            if over_re.match(tok) and not ov1:
                ov1 = tok
            elif score_re.match(tok) and not sc1 and (("/" in tok) or int(tok) >= 20):
                sc1 = tok
            elif team_code_re.match(tok) and sc1 and not t1:
                t1 = tok
                break

        match_label, t2, sc2, ov2 = "", "", "", ""
        for tok in right_slice:
            if not match_label and re.search(r"(?:ODI|T20|Test|WC|Cup|IPL|BBL|PSL|League|Tour|20\d{2})", tok, re.I) and not team_code_re.match(tok):
                match_label = tok
            elif team_code_re.match(tok) and not t2:
                t2 = tok
            elif over_re.match(tok) and not ov2:
                ov2 = tok
            elif score_re.match(tok) and not sc2 and (("/" in tok) or int(tok) >= 20):
                sc2 = tok
            elif t2 and sc2 and team_code_re.match(tok) and tok == t2:
                break  # trailing duplicate team code at end of CREX row

        if t1 and sc1 and t2 and sc2 and idx not in used_indices:
            used_indices.add(idx)
            s1_str = f"{t1} {sc1}" + (f" ({ov1})" if ov1 else "")
            s2_str = f"{t2} {sc2}" + (f" ({ov2})" if ov2 else "")
            row = f"{s1_str} vs {s2_str} • {ln}" + (f" • {match_label}" if match_label else "")
            if row not in matches:
                matches.append(row)
        if len(matches) >= 5:
            break
    return matches


def _parse_crex_team_comparison(text: str) -> list[str]:
    """Extract CREX Team Comparison rows: Matches Played, Win %, Avg Score, Highest Score, Lowest Score."""
    m_sec = re.search(r"Team\s+Comparison(.*?)(?:\n(?:Recent\s+Matches|Venue\s+Stats|Pitch\s+Report|Umpires|Playing\s+XI)\b|$)", text, re.I | re.S)
    search_blob = m_sec.group(1) if m_sec else text
    metrics = [
        ("Matches Played", r"([0-9]+)\s*\n\s*Matches\s+Played\s*\n\s*([0-9]+)"),
        ("Win %", r"([0-9]+%)\s*\n\s*Win\s*\n\s*([0-9]+%)"),
        ("Avg Score", r"([0-9]+(?:\.[0-9]+)?)\s*\n\s*Avg\s+Score\s*\n\s*([0-9]+(?:\.[0-9]+)?)"),
        ("Highest Score", r"([0-9]+(?:/[0-9]+)?)\s*\n\s*Highest\s+Score\s*\n\s*([0-9]+(?:/[0-9]+)?)"),
        ("Lowest Score", r"([0-9]+(?:/[0-9]+)?)\s*\n\s*Lowest\s+Score\s*\n\s*([0-9]+(?:/[0-9]+)?)"),
    ]
    rows = []
    for label, pat in metrics:
        m = re.search(pat, search_blob, re.I)
        if not m:
            # Also support single-line pasted spacing: "10 Matches Played 10"
            inline_pat = pat.replace(r"\s*\n\s*", r"\s+")
            m = re.search(inline_pat, search_blob, re.I)
        if m:
            rows.append(f"{label} | {_clean(m.group(1))} | {_clean(m.group(2))}")
    return rows


def _parse_crex_pace_spin(text: str) -> tuple[str, str]:
    """Extract Pace vs Spin wicket count and percentage from CREX HTML/text."""
    pace_wkt, pace_pct = "", ""
    spin_wkt, spin_pct = "", ""

    # Pattern A: CREX standard block:
    # Pace \n 70 Wkt \n 67% \n 33% \n Spin \n 35 Wkt
    m_block = re.search(
        r"Pace\s+([0-9]+)\s*Wkts?\s+([0-9]+%)\s+([0-9]+%)\s+Spin\s+([0-9]+)\s*Wkts?",
        text,
        re.I | re.S,
    )
    if m_block:
        pace_wkt, pace_pct, spin_pct, spin_wkt = m_block.group(1), m_block.group(2), m_block.group(3), m_block.group(4)
    else:
        # Pattern B: Pace 70 Wkt (67%) ... Spin 35 Wkt (33%)
        mp = re.search(r"Pace\s*[:\-]?\s*([0-9]+)\s*Wkts?(?:\s*[\(\s]\s*([0-9]+%)\s*\)?)?", text, re.I | re.S)
        ms = re.search(r"Spin\s*[:\-]?\s*([0-9]+)\s*Wkts?(?:\s*[\(\s]\s*([0-9]+%)\s*\)?)?", text, re.I | re.S)
        if mp:
            pace_wkt, pace_pct = mp.group(1), mp.group(2) or ""
        if ms:
            spin_wkt, spin_pct = ms.group(1), ms.group(2) or ""
        # Check if percentages appeared right between Pace and Spin
        if pace_wkt and spin_wkt and (not pace_pct or not spin_pct):
            pcts = re.findall(r"([0-9]+%)", text[text.lower().find("pace"):text.lower().find("spin") + 40])
            if len(pcts) >= 2:
                pace_pct = pace_pct or pcts[0]
                spin_pct = spin_pct or pcts[1]

    pace_str = f"{pace_wkt} Wkt ({pace_pct})" if (pace_wkt and pace_pct) else (f"{pace_wkt} Wkt" if pace_wkt else "")
    spin_str = f"{spin_wkt} Wkt ({spin_pct})" if (spin_wkt and spin_pct) else (f"{spin_wkt} Wkt" if spin_wkt else "")
    return pace_str, spin_str


def _crex_visible_bundle(crex: dict) -> dict:
    """Parse the visible CREX match-up, venue, pace/spin, weather, recent matches & team comparison sections."""
    html = crex.get("html") or ""
    if "<" in html and ">" in html:
        soup = BeautifulSoup(html, "html.parser")
        lines = [_clean(x) for x in soup.stripped_strings]
    else:
        lines = [_clean(x) for x in html.splitlines()]
    lines = [x for x in lines if x]
    text = "\n".join(lines)

    slug = urlparse(crex.get("url", "")).path.lower().split("/")
    match_slug = next((part for part in slug if "-vs-" in part), "")
    code_pair = re.search(r"(?:^|/)([a-z]{2,5})-vs-([a-z]{2,5})(?:-|$)", match_slug)
    team_a = TEAM_ALIASES.get(code_pair.group(1), "") if code_pair else ""
    team_b = TEAM_ALIASES.get(code_pair.group(2), "") if code_pair else ""
    if not team_a or not team_b:
        m = re.search(r"(?:#\s*)?([A-Z]{2,5})\s+vs\s+([A-Z]{2,5})\s+(?:Team\s+Comparison|Weather|Head\s+to\s+Head|,)", text)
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

    ground = date_venue.split("•")[-1].strip() if "•" in date_venue else ""
    if not ground:
        ground = after("recent matches venue", r"Recent\s+Matches\s+on\s*\n([^\n]+)")
    if not ground:
        ground = after("ground", r"(?:Venue|Ground)\s*\n([^\n]+)")

    h2h = after("h2h", r"vs Head to Head\s*\n\(Last\s+\d+\s+matches\)\s*\n([0-9]+\s*-\s*[0-9]+)")
    h2h_label = after("h2h label", r"vs Head to Head\s*\n\((Last\s+\d+\s+matches)\)")
    form_a = ""
    form_b = ""
    form_section = re.search(r"& Team Form\s*\(Last 5 matches\)(.*?)(?:vs Head to Head)", text, re.I | re.S)
    if form_section:
        section = form_section.group(1)
        forms = re.findall(r"(?<![A-Za-z])([WL](?:\s+[WL]){4})(?![A-Za-z])", section)
        if len(forms) >= 1:
            form_a = _clean(forms[0]).replace(" ", ", ")
        if len(forms) >= 2:
            form_b = _clean(forms[1]).replace(" ", ", ")

    avg_1st = after("average first innings", r"Avg\s+1st\s+Inns\s+([0-9]+)")
    avg_2nd = after("average second innings", r"Avg\s+2(?:nd|st)\s+Inns\s+([0-9]+)")
    win_bat = after("bat first", r"Win\s+Bat\s+first\s+([0-9]+%)")
    win_bowl = after("bowl first", r"Win\s+Bowl\s+first\s+([0-9]+%)")
    venue_matches = after("venue matches", r"Venue\s+Stats\s+([0-9]+)\s+Matches")

    # Extended venue records (Highest/Lowest Total, Highest Chased, Lowest Defended)
    def _extract_venue_record(label_pat: str) -> str:
        m_rec = re.search(
            label_pat + r"\s+(?:by\s+([^\n]+?)\s+)?([0-9]+[-/][0-9]+)",
            text,
            re.I | re.S,
        )
        if not m_rec:
            return ""
        by_str = _clean(m_rec.group(1) or "")
        val_str = _clean(m_rec.group(2) or "")
        return f"{val_str} ({by_str})" if by_str else val_str

    highest_total = _extract_venue_record(r"Highest\s+Total")
    lowest_total = _extract_venue_record(r"Lowest\s+Total")
    highest_chased = _extract_venue_record(r"Highest\s+Chased")
    lowest_defended = _extract_venue_record(r"Lowest\s+Defended")

    record_parts = []
    if highest_total:
        record_parts.append(f"Highest: {highest_total}")
    if lowest_total:
        record_parts.append(f"Lowest: {lowest_total}")
    if highest_chased:
        record_parts.append(f"Chased: {highest_chased}")
    if lowest_defended:
        record_parts.append(f"Defended: {lowest_defended}")
    venue_records = "  •  ".join(record_parts)

    # Weather extraction
    temp_val = after("temp", r"([0-9]+(?:\.[0-9]+)?\s*°\s*C)")
    hum_val = after("humidity", r"([0-9]+%)\s*\(?Humidity\)?")
    rain_val = after("rain", r"([0-9]+\s*%)\s*(?:Chance|chance)")
    cond_val = after("weather cond", r"expected\s+to\s+remain\s+([A-Za-z ]+?)\s+with")
    if not cond_val:
        m_cond = re.search(r"\b(Hazy sunshine|Clear sky|Partly cloudy|Mostly cloudy|Overcast|Sunny|Light rain|Scattered showers)\b", text, re.I)
        cond_val = _clean(m_cond.group(1)) if m_cond else ""
    weather_parts = []
    if temp_val:
        weather_parts.append(temp_val.replace(" ", ""))
    if cond_val:
        weather_parts.append(cond_val)
    if hum_val:
        weather_parts.append(f"{hum_val} Humidity")
    if rain_val:
        weather_parts.append(f"{rain_val.replace(' ', '')} Rain")
    weather_note = " • ".join(weather_parts)

    # Pace vs Spin wickets
    pace_wkts, spin_wkts = _parse_crex_pace_spin(text)

    # Recent Matches at Venue
    recent_matches_list = _parse_crex_recent_matches(text)
    recent_matches = "\n".join(recent_matches_list)

    # Team Comparison (Overall / On Venue)
    team_comp_list = _parse_crex_team_comparison(text)
    team_comparison = "\n".join(team_comp_list)

    toss_note = "Bat first " + win_bat + " • Bowl first " + win_bowl if win_bat or win_bowl else ""
    pitch_parts = []
    if avg_2nd:
        pitch_parts.append(f"Avg 2nd Inns: {avg_2nd}")
    if pace_wkts and spin_wkts:
        pitch_parts.append(f"Pace {pace_wkts} vs Spin {spin_wkts}")
    if weather_note:
        pitch_parts.append(weather_note)
    pitch_note = " • ".join(pitch_parts)

    return {
        "team_a": team_a or "TEAM A", "team_b": team_b or "TEAM B",
        "competition": after("series", r"([^\n]+tour of[^\n]+20\d{2})"),
        "date_venue": date_venue, "ground": ground,
        "h2h_score": h2h, "h2h_label": h2h_label.upper() if h2h_label else "CREX H2H",
        "h2h_note": (f"CREX sample: {venue_matches} venue matches" if venue_matches else ""),
        "form_a": form_a, "form_b": form_b, "avg_score": avg_1st, "avg_2nd_score": avg_2nd,
        "toss_note": toss_note, "pace_wkts": pace_wkts, "spin_wkts": spin_wkts,
        "pitch_note": pitch_note,
        "weather_note": weather_note,
        "venue_records": venue_records,
        "recent_matches": recent_matches,
        "team_comparison": team_comparison,
        "venue_stats": {
            "venue": ground, "matches": venue_matches,
            "average_1st_innings": avg_1st, "average_2nd_innings": avg_2nd,
            "win_bat_first": win_bat, "win_bowl_first": win_bowl,
            "highest_total": highest_total, "lowest_total": lowest_total,
            "highest_chased": highest_chased, "lowest_defended": lowest_defended,
            "pace_wickets": pace_wkts, "spin_wickets": spin_wkts,
            "weather": weather_note,
            "recent_matches": recent_matches_list,
            "team_comparison": team_comp_list,
            "source": "CREX match HTML"
        },
        "crex_extracted_fields": {
            "venue_matches": venue_matches, "average_1st_innings": avg_1st,
            "average_2nd_innings": avg_2nd, "win_bat_first": win_bat,
            "win_bowl_first": win_bowl, "pace_wkts": pace_wkts,
            "spin_wkts": spin_wkts, "weather": weather_note,
            "recent_matches_count": len(recent_matches_list),
            "team_comparison_rows": len(team_comp_list),
        }
    }

def parse_source_bundle(crex: dict, icc: dict) -> dict:
    extracted = _crex_state_bundle(crex) if crex.get("ok") else {}
    visible = _crex_visible_bundle(crex) if crex.get("ok") else {}
    for key, value in visible.items():
        if value not in (None, "", [], {}):
            extracted[key] = value

    # Resolve team names from CREX URL slug when available.
    match_slug = next((part for part in urlparse(crex.get("url", "")).path.lower().split("/") if "-vs-" in part), "")
    pair = re.search(r"([a-z]{2,5})-vs-([a-z]{2,5})", match_slug)
    if pair:
        extracted["team_a"] = TEAM_ALIASES.get(pair.group(1), extracted.get("team_a") or "TEAM A")
        extracted["team_b"] = TEAM_ALIASES.get(pair.group(2), extracted.get("team_b") or "TEAM B")

    icc_data = icc.get("icc_players") or {}
    icc_players = icc_data.get("players") or []
    cb_data = icc.get("cricbuzz_squads") or {}

    # Re-parse Cricbuzz with CREX team hints if initial fetch had no hints and failed to split.
    if icc.get("ok") and icc.get("html") and not cb_data.get("has_squads") and extracted.get("team_a") and extracted.get("team_b"):
        cb_data = parse_cricbuzz_squads(
            icc["html"], icc.get("url", ""),
            team_a_hint=extracted.get("team_a", ""),
            team_b_hint=extracted.get("team_b", ""),
        )
        icc["cricbuzz_squads"] = cb_data

    t1_name = cb_data.get("team1_name") or ""
    t2_name = cb_data.get("team2_name") or ""
    t1_players = cb_data.get("team1_players") or []
    t2_players = cb_data.get("team2_players") or []

    # If CREX wasn't provided, adopt team names directly from Cricbuzz.
    if not extracted.get("team_a") or extracted.get("team_a") == "TEAM A":
        if t1_name:
            extracted["team_a"] = t1_name
    if not extracted.get("team_b") or extracted.get("team_b") == "TEAM B":
        if t2_name:
            extracted["team_b"] = t2_name

    # Align Cricbuzz team1/team2 with Team A / Team B boxes.
    team_a_label = extracted.get("team_a") or t1_name or "TEAM A"
    team_b_label = extracted.get("team_b") or t2_name or "TEAM B"
    # Populate each team independently when at least one side was extracted.
    if t1_players or t2_players:
        if _teams_match(team_a_label, t2_name) and _teams_match(team_b_label, t1_name):
            players_a_objs, players_b_objs = t2_players, t1_players
        else:
            players_a_objs, players_b_objs = t1_players, t2_players
        extracted["players_a"] = [p.get("display_name") or p["name"] for p in players_a_objs]
        extracted["players_b"] = [p.get("display_name") or p["name"] for p in players_b_objs]
    else:
        players_a_objs, players_b_objs = [], []
        extracted["players_a"] = []
        extracted["players_b"] = []

    # Build normalized name -> portrait URL and role lookups for UI & graphics rendering.
    player_images = {}
    player_roles = {}
    for p in (players_a_objs + players_b_objs + cb_data.get("players", []) + icc_players):
        img = p.get("image") or ""
        role = _clean(p.get("role") or "")
        for candidate in (p.get("name", ""), p.get("display_name", "")):
            norm_key = _normalize_player_key(candidate)
            if not norm_key:
                continue
            if img:
                player_images.setdefault(norm_key, img)
            if role:
                player_roles.setdefault(norm_key, role)

    return {
        **extracted,
        "team_a": team_a_label,
        "team_b": team_b_label,
        "players_a_objs": players_a_objs,
        "players_b_objs": players_b_objs,
        "player_images": player_images,
        "player_roles": player_roles,
        "cricbuzz_players": cb_data.get("players", []),
        "cricbuzz_lineup_available": bool(cb_data.get("has_squads")),
        "cricbuzz_note": cb_data.get("note", ""),
        "icc_players": icc_players,
        "icc_lineup_available": bool(icc_data.get("has_lineup")),
        "icc_note": icc_data.get("note", ""),
        "raw_excerpt": (crex.get("text", "")[:4000] if crex.get("ok") else "") + "\n" +
                       (icc.get("text", "")[:2000] if icc.get("ok") else ""),
        "sources_ok": sum(bool(x.get("ok")) for x in (crex, icc)),
        "source_errors": [x.get("error") for x in (crex, icc) if not x.get("ok")],
    }


def _normalize_player_key(label: str) -> str:
    """Normalize a player line (e.g. 'WK — Rohit Sharma (C)') for portrait matching."""
    text = _clean(label)
    text = re.sub(r"^(?:WK|BAT|AR|ALL|BOWL)\s*[—–\-:]\s*", "", text, flags=re.I)
    text = re.sub(r"\s*\([^)]*\)", "", text)
    text = re.sub(r"[^a-z ]+", " ", text.lower())
    return re.sub(r"\s+", " ", text).strip()


def _fetch_portrait_image(url: str, cache: dict | None = None) -> Image.Image | None:
    """Download and cache a player portrait image for 16:9 card rendering."""
    if not url:
        return None
    if cache is not None and url in cache:
        return cache[url]
    try:
        image_headers = {
            **HEADERS,
            "Referer": "https://www.cricbuzz.com/",
            "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
        }
        resp = requests.get(url, headers=image_headers, timeout=(5, 15))
        resp.raise_for_status()
        img = Image.open(io.BytesIO(resp.content)).convert("RGBA")
        if cache is not None:
            cache[url] = img
        return img
    except Exception:
        if cache is not None:
            cache[url] = None
        return None


def _make_circular_portrait(img: Image.Image, size: int = 96, border_color=(255, 218, 120), border_width: int = 3) -> Image.Image:
    """Center-crop a player portrait into a crisp circular avatar with subtle 4K sharpening."""
    fitted = ImageOps.fit(img.convert("RGBA"), (size, size), method=Image.Resampling.LANCZOS, centering=(0.5, 0.25))
    # Subtle unsharp mask keeps upscaled 4K portraits razor-sharp without haloing
    rgb_sharp = fitted.convert("RGB").filter(ImageFilter.UnsharpMask(radius=1.1, percent=115, threshold=3))
    fitted = rgb_sharp.convert("RGBA")
    pad = max(2, border_width)
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).ellipse((pad, pad, size - pad - 1, size - pad - 1), fill=255)
    out = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    out.paste(fitted, (0, 0), mask)
    ImageDraw.Draw(out).ellipse((1, 1, size - 2, size - 2), outline=border_color, width=border_width)
    return out


# Render typography for 1080p playback and mobile viewing.
# Windows installations need Windows font files; the previous Linux-only paths
# silently fell back to Pillow's tiny bitmap default font on Windows.
TYPOGRAPHY_SCALE = 1.20


def _font(size: int, bold: bool = False):
    win_fonts = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts")
    windows_font = (
        ["arialbd.ttf", "segoeuib.ttf", "calibrib.ttf"]
        if bold else ["arial.ttf", "segoeui.ttf", "calibri.ttf"]
    )
    paths = [os.path.join(win_fonts, name) for name in windows_font] + [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf",
    ]
    render_size = max(12, int(round(size * TYPOGRAPHY_SCALE)))
    for font_path in paths:
        try:
            return ImageFont.truetype(font_path, render_size)
        except OSError:
            pass
    # Keep a readable scalable fallback where Pillow ships a TrueType font.
    try:
        return ImageFont.truetype("DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf", render_size)
    except OSError:
        return ImageFont.load_default()


def _fit_text(draw, text, max_width, start_size, bold=False, min_size=18):
    size = start_size
    while size > min_size:
        font = _font(size, bold)
        if draw.textbbox((0, 0), text, font=font)[2] <= max_width:            return font
        size -= 2
    return _font(min_size, bold)


def _wrap_text(draw, text: str, font, max_width: int, max_lines: int = 2) -> list[str]:
    words = _clean(text).split()
    if not words:
        return []
    lines = []
    cur = words[0]
    for w in words[1:]:
        test = f"{cur} {w}"
        if draw.textbbox((0, 0), test, font=font)[2] <= max_width:
            cur = test
        else:
            lines.append(cur)
            cur = w
            if len(lines) == max_lines - 1:
                break
    lines.append(cur)
    # Append remaining words truncated with ellipsis on final line if needed
    used = sum(len(l.split()) for l in lines)
    if used < len(words):
        tail = lines[-1] + " " + " ".join(words[used:])
        while len(tail) > 3 and draw.textbbox((0, 0), tail + "…", font=font)[2] > max_width:
            tail = tail[:-1].rstrip()
        lines[-1] = tail + "…"
    return lines[:max_lines]


YOUTUBE_COLOR_THEMES = {
    "YouTube Prime Broadcast (Electric Blue • Crimson • Gold)": {
        "intro": ((10, 32, 82), (4, 9, 24), (28, 118, 255), (255, 208, 70)),
        "team_a": ((76, 10, 28), (16, 4, 10), (226, 36, 60), (255, 210, 88)),
        "team_b": ((8, 36, 86), (4, 12, 30), (24, 136, 255), (92, 228, 255)),
        "h2h": ((14, 26, 76), (5, 9, 26), (42, 110, 255), (255, 208, 70)),
        "venue": ((7, 56, 56), (4, 18, 20), (18, 184, 152), (255, 212, 92)),
        "dream11": ((8, 60, 34), (4, 20, 12), (22, 184, 92), (255, 212, 71)),
    },
    "Stadium Night Neon (Violet • Electric Cyan • Amber)": {
        "intro": ((34, 14, 78), (8, 5, 24), (138, 62, 255), (255, 198, 58)),
        "team_a": ((74, 12, 54), (16, 4, 18), (236, 46, 126), (255, 212, 86)),
        "team_b": ((10, 32, 74), (5, 10, 26), (0, 186, 255), (104, 240, 255)),
        "h2h": ((28, 16, 72), (8, 6, 24), (112, 72, 255), (255, 204, 68)),
        "venue": ((10, 48, 62), (4, 16, 24), (16, 196, 186), (255, 216, 96)),
        "dream11": ((8, 54, 42), (4, 18, 16), (24, 198, 118), (255, 214, 78)),
    },
    "Championship Gold & Obsidian (Black • Metallic Gold • Ruby)": {
        "intro": ((26, 22, 14), (8, 8, 10), (218, 162, 34), (255, 216, 98)),
        "team_a": ((62, 12, 18), (14, 5, 8), (206, 36, 52), (255, 214, 96)),
        "team_b": ((16, 26, 44), (6, 10, 18), (52, 128, 214), (255, 216, 102)),
        "h2h": ((24, 22, 18), (7, 8, 12), (212, 158, 36), (255, 216, 98)),
        "venue": ((14, 38, 34), (5, 14, 14), (24, 148, 122), (255, 216, 98)),
        "dream11": ((12, 44, 26), (5, 16, 10), (30, 156, 84), (255, 218, 92)),
    },
    "Classic TV Broadcast (Star Blue • Broadcast Red • Gold)": {
        "intro": ((12, 36, 92), (6, 14, 34), (20, 102, 212), (255, 198, 64)),
        "team_a": ((64, 12, 24), (18, 6, 12), (192, 30, 46), (255, 212, 104)),
        "team_b": ((10, 34, 72), (5, 14, 30), (24, 112, 196), (112, 220, 255)),
        "h2h": ((14, 30, 74), (6, 12, 28), (36, 98, 202), (255, 206, 84)),
        "venue": ((10, 48, 48), (5, 18, 20), (22, 142, 118), (246, 216, 110)),
        "dream11": ((10, 52, 32), (5, 20, 12), (26, 146, 80), (255, 212, 78)),
    },
}


def _draw_gradient_bg(width: int, height: int, top_rgb: tuple, bot_rgb: tuple, glow_rgb: tuple, kind: str) -> Image.Image:
    """Create a 4K-ready broadcast studio backdrop with gradient, optional stadium texture, and light beams."""
    s = width / 1920.0
    strip = Image.new("RGB", (1, height))
    px = strip.load()
    for y in range(height):
        t = y / max(1, height - 1)
        px[0, y] = (
            int(top_rgb[0] * (1 - t) + bot_rgb[0] * t),
            int(top_rgb[1] * (1 - t) + bot_rgb[1] * t),
            int(top_rgb[2] * (1 - t) + bot_rgb[2] * t),
        )
    base = strip.resize((width, height), Image.Resampling.BILINEAR).convert("RGBA")

    stadium_candidates = [
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "the-football-stadium-is-empty-during-the-day-clean-grass-no-markings-copy-space-horizontal-format-photo.jpg"),
        "the-football-stadium-is-empty-during-the-day-clean-grass-no-markings-copy-space-horizontal-format-photo.jpg",
    ]
    for path in stadium_candidates:
        if os.path.isfile(path):
            try:
                st_img = ImageOps.fit(Image.open(path).convert("RGBA"), (width, height), method=Image.Resampling.LANCZOS)
                st_img = st_img.filter(ImageFilter.GaussianBlur(radius=max(4, int(6 * s))))
                alpha = st_img.getchannel("A").point(lambda _: 38)
                st_img.putalpha(alpha)
                base = Image.alpha_composite(base, st_img)
            except Exception:
                pass
            break

    overlay = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    od = ImageDraw.Draw(overlay)
    od.polygon([(0, 0), (int(width * 0.52), 0), (int(width * 0.34), height), (0, height)], fill=(*glow_rgb, 78))
    od.polygon([(int(width * 0.56), 0), (int(width * 0.63), 0), (int(width * 0.45), height), (int(width * 0.38), height)], fill=(255, 255, 255, 18))
    od.polygon([(int(width * 0.65), 0), (int(width * 0.675), 0), (int(width * 0.495), height), (int(width * 0.47), height)], fill=(*glow_rgb, 48))

    glow_layer = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow_layer)
    gd.ellipse((int(-220 * s), int(-260 * s), int(740 * s), int(440 * s)), fill=(*glow_rgb, 105))
    gd.ellipse((width - int(740 * s), int(-260 * s), width + int(220 * s), int(440 * s)), fill=(*glow_rgb, 88))
    if kind == "dream11":
        gd.ellipse((int(140 * s), int(210 * s), width - int(140 * s), height - int(90 * s)), outline=(255, 255, 255, 42), width=max(2, int(4 * s)))
        gd.ellipse((int(460 * s), int(310 * s), width - int(460 * s), height - int(180 * s)), outline=(255, 255, 255, 30), width=max(2, int(3 * s)))
        gd.rounded_rectangle(
            (width // 2 - int(42 * s), int(340 * s), width // 2 + int(42 * s), height - int(210 * s)),
            radius=int(12 * s), fill=(214, 186, 130, 38), outline=(255, 255, 255, 44), width=max(2, int(2 * s)),
        )
    glow_layer = glow_layer.filter(ImageFilter.GaussianBlur(radius=int((42 if kind != "dream11" else 6) * s)))
    base = Image.alpha_composite(base, overlay)
    base = Image.alpha_composite(base, glow_layer)
    return base


def _draw_glass_panel(base: Image.Image, box: tuple[int, int, int, int], radius: int = 20, fill=(10, 18, 32, 205), outline=(255, 212, 110, 180), width: int = 2, top_accent=None, scale: float = 1.0):
    """Draw a sleek translucent broadcast card onto an RGBA canvas."""
    overlay = Image.new("RGBA", base.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(overlay)
    x1, y1, x2, y2 = box
    dx, dy = int(5 * scale), int(8 * scale)
    d.rounded_rectangle((x1 + dx, y1 + dy, x2 + dx, y2 + dy), radius=radius, fill=(0, 0, 0, 115))
    d.rounded_rectangle((x1, y1, x2, y2), radius=radius, fill=fill, outline=outline, width=width)
    if top_accent:
        inset = int(18 * scale)
        d.rounded_rectangle((x1 + inset, y1 + max(2, int(2 * scale)), x2 - inset, y1 + max(5, int(7 * scale))), radius=max(2, int(3 * scale)), fill=top_accent)
    base.alpha_composite(overlay)


def _auto_build_dream11_lines(players_a_objs: list[dict], players_b_objs: list[dict]) -> list[str]:
    """Build a balanced editable 11-player fantasy XI from fetched Team A & Team B squads."""
    pool = []
    for side_idx, objs in enumerate((players_a_objs or [], players_b_objs or [])):
        for rank, p in enumerate(objs):
            role_raw = (p.get("role") or "").lower()
            if "wk" in role_raw or "keeper" in role_raw or "(wk" in (p.get("display_name") or "").lower():
                cat = "WK"
            elif "allrounder" in role_raw or "all-rounder" in role_raw:
                cat = "AR"
            elif "bowl" in role_raw:
                cat = "BOWL"
            else:
                cat = "BAT"
            pool.append({"name": p.get("name", ""), "cat": cat, "side": side_idx, "rank": rank})
    if not pool:
        return []

    chosen, used = [], set()

    def pick(cat: str, limit: int):
        cands = sorted([x for x in pool if x["cat"] == cat and x["name"].casefold() not in used], key=lambda x: (x["rank"], x["side"]))
        for c in cands:
            if len([z for z in chosen if z["cat"] == cat]) >= limit or len(chosen) >= 11:
                break
            chosen.append(c)
            used.add(c["name"].casefold())

    pick("WK", 2)
    pick("BAT", 4)
    pick("AR", 2)
    pick("BOWL", 3)
    for c in sorted(pool, key=lambda x: (x["rank"], x["side"])):
        if len(chosen) >= 11:
            break
        if c["name"].casefold() not in used:
            chosen.append(c)
            used.add(c["name"].casefold())

    order = {"WK": 0, "BAT": 1, "AR": 2, "BOWL": 3}
    chosen.sort(key=lambda x: (order.get(x["cat"], 9), x["side"], x["rank"]))
    lines = []
    for idx, p in enumerate(chosen[:11]):
        tag = " (C)" if idx == 0 else (" (VC)" if idx == 2 else "")
        lines.append(f"{p['cat']} — {p['name']}{tag}")
    return lines


def _extract_captain_portrait(players_text: str, player_images: dict, portrait_cache: dict | None) -> tuple[str, Image.Image | None]:
    lines = [x.strip() for x in (players_text or "").splitlines() if x.strip()]
    if not lines:
        return "", None
    captain_line = next((l for l in lines if re.search(r"\(C\b", l, re.I)), lines[0])
    img_url = player_images.get(_normalize_player_key(captain_line), "")
    img = _fetch_portrait_image(img_url, cache=portrait_cache) if img_url else None
    clean_name = re.sub(r"\s*\([^)]*\)", "", captain_line).strip()
    return clean_name, img


def _parse_form_tokens(form_text: str) -> list[str]:
    tokens = re.findall(r"\b(W|L|T|NR|D)\b", (form_text or "").upper())
    return tokens[:5]


def _draw_broadcast_chrome(base: Image.Image, title: str, subtitle_pill: str, accent: tuple, gold: tuple, footer_text: str):
    """Draw the 4K-scaled top TV broadcast header bar, centered headline, and clean lower-third ticker."""
    width, height = base.size
    s = width / 1920.0
    sc = lambda v: int(round(v * s))

    _draw_glass_panel(base, (sc(36), sc(26), width - sc(36), sc(102)), radius=sc(14), fill=(6, 12, 24, 222), outline=(*gold, 155), width=max(2, sc(2)), scale=s)
    draw = ImageDraw.Draw(base)
    draw.rounded_rectangle((sc(52), sc(40), sc(315), sc(88)), radius=sc(10), fill=(214, 26, 48, 255))
    draw.text((sc(74), sc(50)), "PREET SPORTS", font=_font(sc(26), True), fill=(255, 255, 255))
    draw.text((sc(336), sc(51)), "PRE-MATCH ANALYSIS", font=_font(sc(24), True), fill=gold)

    if subtitle_pill:
        pill_txt = subtitle_pill.upper()[:42]
        pf = _fit_text(draw, pill_txt, sc(520), sc(23), True, sc(16))
        pb = draw.textbbox((0, 0), pill_txt, font=pf)
        pw = (pb[2] - pb[0]) + sc(44)
        draw.rounded_rectangle((width - sc(54) - pw, sc(41), width - sc(54), sc(87)), radius=sc(10), fill=(*accent, 235), outline=(*gold, 210), width=max(2, sc(2)))
        draw.text((width - sc(54) - pw + sc(22), sc(51)), pill_txt, font=pf, fill=(255, 255, 255))

    tf = _fit_text(draw, title, width - sc(180), sc(62), True, sc(30))
    tb = draw.textbbox((0, 0), title, font=tf)
    tx = (width - (tb[2] - tb[0])) / 2
    ty = sc(122)
    draw.text((tx + sc(3), ty + sc(4)), title, font=tf, fill=(0, 0, 0, 185))
    draw.text((tx, ty), title, font=tf, fill=gold)
    line_w = min(tb[2] - tb[0] + sc(60), sc(620))
    draw.rounded_rectangle(((width - line_w) / 2, ty + tb[3] + sc(12), (width + line_w) / 2, ty + tb[3] + sc(18)), radius=sc(3), fill=accent)

    _draw_glass_panel(base, (sc(36), height - sc(74), width - sc(36), height - sc(24)), radius=sc(12), fill=(5, 10, 20, 230), outline=(*gold, 145), width=max(2, sc(2)), scale=s)
    draw = ImageDraw.Draw(base)
    draw.rounded_rectangle((sc(48), height - sc(63), sc(62), height - sc(35)), radius=sc(4), fill=gold)
    ft = _clean(footer_text) or "PREET SPORTS  •  MATCH PREVIEW  •  PROBABLE XI SUBJECT TO TOSS"
    ff = _fit_text(draw, ft, width - sc(160), sc(22), True, sc(15))
    draw.text((sc(78), height - sc(61)), ft, font=ff, fill=(238, 242, 250))


def render_card(kind: str, data: dict, width: int = 3840, height: int = 2160, portrait_cache: dict | None = None) -> Image.Image:
    """Render one native 4K UHD (or 1080p) YouTube TV-broadcast pre-analysis graphic."""
    s = width / 1920.0
    sc = lambda v: int(round(v * s))

    theme_name = data.get("color_theme") or next(iter(YOUTUBE_COLOR_THEMES))
    themes = YOUTUBE_COLOR_THEMES.get(theme_name) or next(iter(YOUTUBE_COLOR_THEMES.values()))
    top_rgb, bot_rgb, accent, gold = themes[kind]
    base = _draw_gradient_bg(width, height, top_rgb, bot_rgb, accent, kind)

    team_a = _clean(data.get("team_a") or "TEAM A")
    team_b = _clean(data.get("team_b") or "TEAM B")
    match_pill = f"{team_a} vs {team_b}"
    title_map = {
        "intro": "MATCH PREVIEW",
        "team_a": f"{team_a}  •  PROBABLE PLAYING XI",
        "team_b": f"{team_b}  •  PROBABLE PLAYING XI",
        "h2h": "HEAD TO HEAD  •  RECENT FORM",
        "venue": "PITCH REPORT  •  VENUE STATS",
        "dream11": "DREAM11 FANTASY PREDICTION",
    }
    footer_text = data.get("broadcast_footer") or f"PREET SPORTS  •  {team_a.upper()} VS {team_b.upper()} PRE-MATCH ANALYSIS  •  FINAL XI AT TOSS"
    _draw_broadcast_chrome(base, title_map[kind].upper(), match_pill, accent, gold, footer_text)
    draw = ImageDraw.Draw(base)

    player_images = data.get("player_images") or {}
    player_roles = data.get("player_roles") or {}
    include_portraits = data.get("include_portraits", True)

    if kind == "intro":
        cap_a_name, cap_a_img = _extract_captain_portrait(data.get("players_a", ""), player_images, portrait_cache) if include_portraits else ("", None)
        cap_b_name, cap_b_img = _extract_captain_portrait(data.get("players_b", ""), player_images, portrait_cache) if include_portraits else ("", None)

        left_box = (sc(80), sc(235), sc(835), sc(735))
        right_box = (sc(1085), sc(235), sc(1840), sc(735))
        _draw_glass_panel(base, left_box, radius=sc(26), fill=(12, 22, 46, 212), outline=(255, 208, 72, 215), width=max(2, sc(3)), top_accent=(226, 36, 60, 255), scale=s)
        _draw_glass_panel(base, right_box, radius=sc(26), fill=(10, 24, 52, 212), outline=(92, 224, 255, 215), width=max(2, sc(3)), top_accent=(24, 136, 255, 255), scale=s)
        draw = ImageDraw.Draw(base)

        for box, tname, cname, cimg, ring_col in (
            (left_box, team_a, cap_a_name, cap_a_img, (255, 208, 72)),
            (right_box, team_b, cap_b_name, cap_b_img, (92, 224, 255)),
        ):
            cx = (box[0] + box[2]) // 2
            cy = box[1] + sc(155)
            med_d = sc(220)
            if cimg is not None:
                av = _make_circular_portrait(cimg, size=med_d, border_color=ring_col, border_width=max(3, sc(4)))
                base.paste(av, (cx - med_d // 2, cy - med_d // 2), av)
                draw = ImageDraw.Draw(base)
            else:
                r = sc(105)
                draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=(20, 36, 68, 235), outline=ring_col, width=max(3, sc(5)))
                abbr = "".join(w[0] for w in tname.split()[:3]).upper()[:3]
                af = _font(sc(72), True)
                ab = draw.textbbox((0, 0), abbr, font=af)
                draw.text((cx - (ab[2] - ab[0]) / 2, cy - (ab[3] - ab[1]) / 2 - sc(8)), abbr, font=af, fill="white")

            tf = _fit_text(draw, tname.upper(), (box[2] - box[0]) - sc(64), sc(62), True, sc(28))
            tb = draw.textbbox((0, 0), tname.upper(), font=tf)
            draw.text((cx - (tb[2] - tb[0]) / 2, box[1] + sc(292)), tname.upper(), font=tf, fill=(255, 255, 255))

            if cname:
                sub = f"KEY PLAYER / CAPTAIN: {cname.upper()}"
                sf = _fit_text(draw, sub, (box[2] - box[0]) - sc(70), sc(22), True, sc(15))
                sb = draw.textbbox((0, 0), sub, font=sf)
                draw.rounded_rectangle((cx - (sb[2] - sb[0]) / 2 - sc(18), box[1] + sc(382), cx + (sb[2] - sb[0]) / 2 + sc(18), box[1] + sc(422)), radius=sc(12), fill=(20, 34, 62, 255))
                draw.text((cx - (sb[2] - sb[0]) / 2, box[1] + sc(389)), sub, font=sf, fill=ring_col)

        vcx, vcy = width // 2, sc(485)
        draw.ellipse((vcx - sc(86), vcy - sc(86), vcx + sc(86), vcy + sc(86)), fill=(12, 20, 38, 248), outline=gold, width=max(4, sc(6)))
        draw.ellipse((vcx - sc(74), vcy - sc(74), vcx + sc(74), vcy + sc(74)), outline=(255, 255, 255, 110), width=max(2, sc(2)))
        vf = _font(sc(68), True)
        vb = draw.textbbox((0, 0), "VS", font=vf)
        draw.text((vcx - (vb[2] - vb[0]) / 2, vcy - (vb[3] - vb[1]) / 2 - sc(8)), "VS", font=vf, fill=gold)

        _draw_glass_panel(base, (sc(120), sc(775), width - sc(120), sc(965)), radius=sc(22), fill=(8, 16, 32, 228), outline=(*gold, 190), width=max(2, sc(2)), scale=s)
        draw = ImageDraw.Draw(base)
        comp = _clean(data.get("competition") or "INTERNATIONAL CRICKET SERIES").upper()
        cf = _fit_text(draw, comp, width - sc(320), sc(34), True, sc(20))
        cb = draw.textbbox((0, 0), comp, font=cf)
        draw.text(((width - (cb[2] - cb[0])) / 2, sc(804)), comp, font=cf, fill=(255, 255, 255))

        dv = _clean(data.get("date_venue") or "DATE  •  TIME  •  VENUE")
        dvf = _fit_text(draw, dv, width - sc(320), sc(28), False, sc(18))
        dvb = draw.textbbox((0, 0), dv, font=dvf)
        draw.text(((width - (dvb[2] - dvb[0])) / 2, sc(868)), dv, font=dvf, fill=gold)

    elif kind in ("team_a", "team_b"):
        players = data.get("players_a" if kind == "team_a" else "players_b", [])
        if isinstance(players, str):
            players = [x.strip() for x in players.splitlines() if x.strip()]
        if not players:
            players = ["Squad list not entered — edit Team roster"]

        shown = players[:16]
        columns = 3 if len(shown) <= 12 else 4
        rows_total = (len(shown) + columns - 1) // columns
        margin_x = sc(70)
        gap_x = sc(24)
        gap_y = sc(20)
        top_y = sc(232)
        avail_h = (height - sc(102)) - top_y
        card_w = (width - 2 * margin_x - gap_x * (columns - 1)) // columns
        card_h = min(sc(158), (avail_h - gap_y * (rows_total - 1)) // max(1, rows_total))
        av_size = min(sc(104), card_h - sc(30))

        for i, raw_player in enumerate(shown):
            row, col = divmod(i, columns)
            x = margin_x + col * (card_w + gap_x)
            y = top_y + row * (card_h + gap_y)
            _draw_glass_panel(
                base, (x, y, x + card_w, y + card_h), radius=sc(18),
                fill=(10, 18, 30, 224), outline=(*gold, 185), width=max(2, sc(2)), top_accent=(*accent, 245), scale=s,
            )
            draw = ImageDraw.Draw(base)

            is_cap = bool(re.search(r"\bC\b", raw_player) and "(" in raw_player)
            is_wk = bool(re.search(r"\bWK\b", raw_player, re.I))
            clean_name = re.sub(r"\s*\([^)]*\)", "", _clean(raw_player)).strip() or _clean(raw_player)
            norm_k = _normalize_player_key(raw_player)
            role_txt = (player_roles.get(norm_k) or "").upper()

            draw.text((x + card_w - sc(46), y + sc(14)), f"{i + 1:02d}", font=_font(sc(18), True), fill=(*gold, 210))

            portrait_img = None
            if include_portraits and player_images:
                img_url = player_images.get(norm_k, "")
                if img_url:
                    portrait_img = _fetch_portrait_image(img_url, cache=portrait_cache)

            if portrait_img is not None:
                avatar = _make_circular_portrait(portrait_img, size=av_size, border_color=gold, border_width=max(2, sc(3)))
                base.paste(avatar, (x + sc(16), y + (card_h - av_size) // 2 + sc(2)), avatar)
                draw = ImageDraw.Draw(base)
                text_left = x + sc(28) + av_size
                text_max_w = card_w - av_size - sc(72)
            else:
                text_left = x + sc(24)
                text_max_w = card_w - sc(72)

            nf = _fit_text(draw, clean_name, text_max_w, sc(29), True, sc(18))
            name_y = y + (sc(34) if role_txt or is_cap or is_wk else (card_h - sc(32)) // 2)
            draw.text((text_left, name_y), clean_name, font=nf, fill=(255, 255, 255))

            badge_x = text_left
            badge_y = name_y + sc(42)
            if is_cap:
                draw.rounded_rectangle((badge_x, badge_y, badge_x + sc(42), badge_y + sc(26)), radius=sc(6), fill=(255, 204, 54, 255))
                draw.text((badge_x + sc(13), badge_y + sc(3)), "C", font=_font(sc(17), True), fill=(15, 18, 26))
                badge_x += sc(50)
            if is_wk:
                draw.rounded_rectangle((badge_x, badge_y, badge_x + sc(52), badge_y + sc(26)), radius=sc(6), fill=(72, 218, 255, 255))
                draw.text((badge_x + sc(10), badge_y + sc(3)), "WK", font=_font(sc(17), True), fill=(10, 18, 28))
                badge_x += sc(60)
            if role_txt:
                rf = _fit_text(draw, role_txt, (x + card_w - sc(16)) - badge_x, sc(18), True, sc(13))
                draw.text((badge_x, badge_y + sc(4)), role_txt, font=rf, fill=(198, 218, 238))

    elif kind == "h2h":
        label_txt = _clean(data.get("h2h_label") or "LAST 10 MEETINGS").upper()
        lf = _font(sc(26), True)
        lb = draw.textbbox((0, 0), label_txt, font=lf)
        lw = (lb[2] - lb[0]) + sc(56)
        draw.rounded_rectangle(((width - lw) / 2, sc(224), (width + lw) / 2, sc(274)), radius=sc(24), fill=(14, 28, 56, 255), outline=(*gold, 210), width=max(2, sc(2)))
        draw.text(((width - (lb[2] - lb[0])) / 2, sc(235)), label_txt, font=lf, fill=gold)

        raw_score = _clean(data.get("h2h_score") or "— - —")
        nums = re.findall(r"\d+", raw_score)
        s_a = int(nums[0]) if len(nums) >= 2 else None
        s_b = int(nums[1]) if len(nums) >= 2 else None

        _draw_glass_panel(base, (sc(120), sc(300), width - sc(120), sc(620)), radius=sc(26), fill=(10, 18, 36, 222), outline=(*gold, 190), width=max(2, sc(2)), scale=s)
        draw = ImageDraw.Draw(base)

        left_cx, right_cx = sc(470), width - sc(470)
        for cx, tname, score_val, col in (
            (left_cx, team_a.upper(), str(s_a) if s_a is not None else raw_score, (255, 206, 68)),
            (right_cx, team_b.upper(), str(s_b) if s_b is not None else "", (88, 220, 255)),
        ):
            tnf = _fit_text(draw, tname, sc(520), sc(44), True, sc(24))
            tnb = draw.textbbox((0, 0), tname, font=tnf)
            draw.text((cx - (tnb[2] - tnb[0]) / 2, sc(332)), tname, font=tnf, fill=(255, 255, 255))
            if score_val:
                sf = _font(sc(132), True)
                sb = draw.textbbox((0, 0), score_val, font=sf)
                draw.text((cx - (sb[2] - sb[0]) / 2, sc(386)), score_val, font=sf, fill=col)

        draw.line((width // 2, sc(330), width // 2, sc(510)), fill=(255, 255, 255, 75), width=max(2, sc(3)))
        wf = _font(sc(28), True)
        wb = draw.textbbox((0, 0), "H2H WINS", font=wf)
        draw.rounded_rectangle((width // 2 - sc(96), sc(420), width // 2 + sc(96), sc(468)), radius=sc(12), fill=(18, 32, 62, 248), outline=gold, width=max(2, sc(2)))
        draw.text((width // 2 - (wb[2] - wb[0]) / 2, sc(429)), "H2H WINS", font=wf, fill=gold)

        bar_x1, bar_x2, bar_y = sc(200), width - sc(200), sc(555)
        bar_w = bar_x2 - bar_x1
        draw.rounded_rectangle((bar_x1, bar_y, bar_x2, bar_y + sc(28)), radius=sc(14), fill=(25, 36, 58, 255))
        if s_a is not None and s_b is not None and (s_a + s_b) > 0:
            ratio_a = s_a / (s_a + s_b)
            split_x = bar_x1 + max(sc(40), min(bar_w - sc(40), int(bar_w * ratio_a)))
            draw.rounded_rectangle((bar_x1, bar_y, split_x, bar_y + sc(28)), radius=sc(14), fill=(250, 192, 46, 255))
            draw.rounded_rectangle((split_x + sc(4), bar_y, bar_x2, bar_y + sc(28)), radius=sc(14), fill=(48, 192, 255, 255))
            pct_a = f"{round(ratio_a * 100)}%"
            pct_b = f"{100 - round(ratio_a * 100)}%"
            draw.text((bar_x1 + sc(14), bar_y + sc(3)), pct_a, font=_font(sc(19), True), fill=(12, 16, 26))
            pb_box = draw.textbbox((0, 0), pct_b, font=_font(sc(19), True))
            draw.text((bar_x2 - (pb_box[2] - pb_box[0]) - sc(14), bar_y + sc(3)), pct_b, font=_font(sc(19), True), fill=(10, 18, 28))

        comp_lines = [x.strip() for x in str(data.get("team_comparison") or "").splitlines() if "|" in x]
        form_boxes = [] if comp_lines else [
            ((sc(120), sc(650), width // 2 - sc(22), sc(875)), f"{team_a.upper()}  •  LAST 5 FORM", data.get("form_a", ""), (255, 206, 68)),
            ((width // 2 + sc(22), sc(650), width - sc(120), sc(875)), f"{team_b.upper()}  •  LAST 5 FORM", data.get("form_b", ""), (88, 220, 255)),
        ]
        for box, heading, form_str, col in form_boxes:
            _draw_glass_panel(base, box, radius=sc(22), fill=(10, 18, 36, 222), outline=(*col, 180), width=max(2, sc(2)), scale=s)
            draw = ImageDraw.Draw(base)
            hf = _fit_text(draw, heading, (box[2] - box[0]) - sc(50), sc(26), True, sc(18))
            draw.text((box[0] + sc(32), box[1] + sc(24)), heading, font=hf, fill=col)
            tokens = _parse_form_tokens(form_str)
            if tokens:
                pill_d = sc(82)
                gap = sc(28)
                total_w = len(tokens) * pill_d + (len(tokens) - 1) * gap
                start_x = (box[0] + box[2] - total_w) // 2
                py = box[1] + sc(95)
                for idx, tok in enumerate(tokens):
                    px = start_x + idx * (pill_d + gap)
                    if tok == "W":
                        bg_c = (22, 182, 92, 255)
                    elif tok == "L":
                        bg_c = (224, 42, 58, 255)
                    else:
                        bg_c = (224, 158, 32, 255)
                    draw.ellipse((px, py, px + pill_d, py + pill_d), fill=bg_c, outline=(255, 255, 255, 225), width=max(2, sc(3)))
                    tf = _font(sc(38), True)
                    tb = draw.textbbox((0, 0), tok, font=tf)
                    draw.text((px + (pill_d - (tb[2] - tb[0])) / 2, py + (pill_d - (tb[3] - tb[1])) / 2 - sc(4)), tok, font=tf, fill=(255, 255, 255))
            else:
                draw.text((box[0] + sc(32), box[1] + sc(115)), _clean(form_str) or "Recent form not supplied", font=_font(sc(28), True), fill=(210, 220, 232))

        comp_lines = [x.strip() for x in str(data.get("team_comparison") or "").splitlines() if "|" in x]
        if comp_lines:
            # Render sleek Team Comparison strip inside the lower panel
            comp_box = (sc(120), sc(642), width - sc(120), sc(968))
            _draw_glass_panel(base, comp_box, radius=sc(22), fill=(8, 16, 34, 236), outline=(*gold, 195), width=max(2, sc(2)), top_accent=(*accent, 235), scale=s)
            draw = ImageDraw.Draw(base)
            hdr_f = _font(sc(24), True)
            draw.text((sc(156), sc(658)), f"{team_a.upper()}  VS  {team_b.upper()}  •  TEAM COMPARISON", font=hdr_f, fill=gold)
            # Show compact last-5 form badges on the top-right of the comparison header if present
            tok_a = _parse_form_tokens(data.get("form_a", ""))
            tok_b = _parse_form_tokens(data.get("form_b", ""))
            if tok_a or tok_b:
                form_summary = f"{team_a[:3].upper()}: {'-'.join(tok_a)}   |   {team_b[:3].upper()}: {'-'.join(tok_b)}"
                fsf = _fit_text(draw, form_summary, sc(700), sc(20), True, sc(14))
                fsb = draw.textbbox((0, 0), form_summary, font=fsf)
                draw.text((width - sc(156) - (fsb[2] - fsb[0]), sc(661)), form_summary, font=fsf, fill=(195, 224, 245))

            shown_rows = comp_lines[:5]
            row_top = sc(704)
            row_h = min(sc(50), (sc(952) - row_top) // max(1, len(shown_rows)))
            col_left_x = sc(240)
            col_mid_x = width // 2
            col_right_x = width - sc(240)

            for r_idx, row_str in enumerate(shown_rows):
                parts = [_clean(p) for p in row_str.split("|")]
                if len(parts) < 3:
                    continue
                metric_lbl, val_a, val_b = parts[0], parts[1], parts[2]
                ry = row_top + r_idx * row_h
                if r_idx % 2 == 0:
                    draw.rounded_rectangle((sc(148), ry, width - sc(148), ry + row_h - sc(6)), radius=sc(10), fill=(18, 32, 62, 165))

                # Numeric comparison highlight
                na = re.search(r"[0-9]+(?:\.[0-9]+)?", val_a)
                nb = re.search(r"[0-9]+(?:\.[0-9]+)?", val_b)
                fa_num = float(na.group(0)) if na else None
                fb_num = float(nb.group(0)) if nb else None
                col_a = (255, 212, 76) if (fa_num is not None and fb_num is not None and fa_num >= fb_num) else (225, 232, 244)
                col_b = (88, 224, 255) if (fa_num is not None and fb_num is not None and fb_num >= fa_num) else (225, 232, 244)

                vf = _font(sc(28), True)
                mf = _font(sc(23), True)
                va_b = draw.textbbox((0, 0), val_a, font=vf)
                vm_b = draw.textbbox((0, 0), metric_lbl.upper(), font=mf)
                vb_b = draw.textbbox((0, 0), val_b, font=vf)
                draw.text((col_left_x - (va_b[2] - va_b[0]) / 2, ry + sc(8)), val_a, font=vf, fill=col_a)
                draw.text((col_mid_x - (vm_b[2] - vm_b[0]) / 2, ry + sc(10)), metric_lbl.upper(), font=mf, fill=(195, 210, 232))
                draw.text((col_right_x - (vb_b[2] - vb_b[0]) / 2, ry + sc(8)), val_b, font=vf, fill=col_b)
        else:
            note_txt = _clean(data.get("h2h_note") or "")
            if note_txt:
                _draw_glass_panel(base, (sc(120), sc(902), width - sc(120), sc(970)), radius=sc(14), fill=(10, 20, 40, 215), outline=(*gold, 150), width=max(2, sc(2)), scale=s)
                draw = ImageDraw.Draw(base)
                nf = _fit_text(draw, note_txt, width - sc(300), sc(26), True, sc(18))
                nb = draw.textbbox((0, 0), note_txt, font=nf)
                draw.text(((width - (nb[2] - nb[0])) / 2, sc(920)), note_txt, font=nf, fill=gold)

    elif kind == "venue":
        # Top Venue + Weather Banner
        _draw_glass_panel(base, (sc(90), sc(226), width - sc(90), sc(348)), radius=sc(20), fill=(8, 26, 30, 228), outline=(*gold, 200), width=max(2, sc(2)), top_accent=(*accent, 245), scale=s)
        draw = ImageDraw.Draw(base)
        draw.text((sc(124), sc(242)), "MATCH VENUE / GROUND", font=_font(sc(20), True), fill=gold)
        ground_txt = _clean(data.get("ground") or "Venue details not supplied")
        weather_txt = _clean(data.get("weather_note") or "")
        ground_max_w = sc(1060) if weather_txt else (width - sc(256))
        gf = _fit_text(draw, ground_txt, ground_max_w, sc(38), True, sc(22))
        draw.text((sc(124), sc(274)), ground_txt, font=gf, fill=(255, 255, 255))
        if weather_txt:
            w_pill = (width - sc(640), sc(248), width - sc(122), sc(326))
            draw.rounded_rectangle(w_pill, radius=sc(16), fill=(14, 42, 52, 245), outline=(92, 224, 255, 210), width=max(2, sc(2)))
            draw.text((w_pill[0] + sc(18), w_pill[1] + sc(10)), "WEATHER FORECAST", font=_font(sc(15), True), fill=(92, 224, 255))
            wf = _fit_text(draw, weather_txt, (w_pill[2] - w_pill[0]) - sc(36), sc(22), True, sc(14))
            draw.text((w_pill[0] + sc(18), w_pill[1] + sc(36)), weather_txt, font=wf, fill=(255, 255, 255))

        # Middle Left: Scoring & Venue Records
        left_mid = (sc(90), sc(368), sc(935), sc(650))
        right_mid = (sc(985), sc(368), width - sc(90), sc(650))
        _draw_glass_panel(base, left_mid, radius=sc(20), fill=(8, 26, 30, 224), outline=(*gold, 185), width=max(2, sc(2)), scale=s)
        _draw_glass_panel(base, right_mid, radius=sc(20), fill=(8, 26, 30, 224), outline=(92, 224, 255, 185), width=max(2, sc(2)), scale=s)
        draw = ImageDraw.Draw(base)

        draw.text((sc(124), sc(388)), "VENUE SCORING & RECORDS", font=_font(sc(22), True), fill=gold)
        avg_raw = _clean(data.get("avg_score") or "—")
        avg_2nd_raw = _clean(data.get("avg_2nd_score") or "")
        draw.text((sc(124), sc(424)), "AVG 1ST INNS", font=_font(sc(17), True), fill=(195, 218, 224))
        draw.text((sc(124), sc(448)), avg_raw, font=_font(sc(74), True), fill=(255, 255, 255))

        if avg_2nd_raw:
            draw.text((sc(360), sc(424)), "AVG 2ND INNS", font=_font(sc(17), True), fill=(195, 218, 224))
            draw.text((sc(360), sc(448)), avg_2nd_raw, font=_font(sc(74), True), fill=(92, 224, 255))

        avg_num_m = re.search(r"\d+", avg_raw)
        if avg_num_m:
            avg_val = int(avg_num_m.group(0))
            label_tag = "HIGH-SCORING" if avg_val >= 280 else ("BALANCED SURFACE" if avg_val >= 220 else "BOWLER-FRIENDLY")
            draw.rounded_rectangle((sc(605), sc(448), sc(900), sc(496)), radius=sc(12), fill=(28, 42, 34, 255), outline=gold, width=max(2, sc(2)))
            ltf = _fit_text(draw, label_tag, sc(275), sc(20), True, sc(14))
            ltb = draw.textbbox((0, 0), label_tag, font=ltf)
            draw.text((sc(605) + (sc(295) - (ltb[2] - ltb[0])) / 2, sc(460)), label_tag, font=ltf, fill=gold)

        records_raw = _clean(data.get("venue_records") or "")
        if records_raw:
            rec_items = [x.strip() for x in records_raw.split("•") if x.strip()][:4]
            for r_idx, r_txt in enumerate(rec_items):
                rc, rr = r_idx % 2, r_idx // 2
                rx = sc(124) + rc * sc(392)
                ry = sc(544) + rr * sc(46)
                draw.rounded_rectangle((rx, ry, rx + sc(376), ry + sc(38)), radius=sc(9), fill=(16, 44, 48, 235), outline=(255, 212, 110, 110), width=1)
                rf = _fit_text(draw, r_txt, sc(352), sc(19), True, sc(13))
                draw.text((rx + sc(12), ry + sc(8)), r_txt, font=rf, fill=(240, 248, 250))
        elif avg_num_m:
            avg_val = int(avg_num_m.group(0))
            fill_ratio = max(0.15, min(1.0, avg_val / 350.0))
            draw.rounded_rectangle((sc(124), sc(572), sc(895), sc(598)), radius=sc(13), fill=(18, 44, 48, 255))
            draw.rounded_rectangle((sc(124), sc(572), sc(124) + int(sc(771) * fill_ratio), sc(598)), radius=sc(13), fill=(252, 202, 64, 255))

        # Middle Right: Toss & Chase Trend + Pace vs Spin Wicket Split
        draw.text((sc(1020), sc(388)), "TOSS TREND  &  PACE VS SPIN WICKETS", font=_font(sc(22), True), fill=(92, 224, 255))
        toss_raw = _clean(data.get("toss_note") or "")
        bat_m = re.search(r"bat\s*first\s*(\d+)%", toss_raw, re.I)
        bowl_m = re.search(r"bowl\s*first\s*(\d+)%", toss_raw, re.I)
        if bat_m or bowl_m:
            bat_p = int(bat_m.group(1)) if bat_m else 0
            bowl_p = int(bowl_m.group(1)) if bowl_m else 0
            for idx, (lbl, pct, col) in enumerate((("BAT FIRST WIN %", bat_p, (252, 202, 64)), ("BOWL FIRST / CHASE WIN %", bowl_p, (68, 218, 255)))):
                by = sc(426 + idx * 54)
                draw.text((sc(1020), by), lbl, font=_font(sc(18), True), fill=(224, 236, 242))
                pct_s = f"{pct}%"
                pb = draw.textbbox((0, 0), pct_s, font=_font(sc(20), True))
                draw.text((width - sc(124) - (pb[2] - pb[0]), by - sc(2)), pct_s, font=_font(sc(20), True), fill=col)
                draw.rounded_rectangle((sc(1020), by + sc(25), width - sc(124), by + sc(43)), radius=sc(9), fill=(18, 44, 48, 255))
                bw = max(sc(20), int((width - sc(124) - sc(1020)) * min(100, pct) / 100.0))
                draw.rounded_rectangle((sc(1020), by + sc(25), sc(1020) + bw, by + sc(43)), radius=sc(9), fill=col)
        else:
            tf = _fit_text(draw, toss_raw or "Toss trend not supplied", sc(760), sc(24), True, sc(16))
            draw.text((sc(1020), sc(445)), toss_raw or "Toss trend not supplied", font=tf, fill=(255, 255, 255))

        # Pace vs Spin split bar inside right_mid lower half
        pace_raw = _clean(data.get("pace_wkts") or "")
        spin_raw = _clean(data.get("spin_wkts") or "")
        p_num = re.search(r"\d+", pace_raw)
        s_num = re.search(r"\d+", spin_raw)
        if p_num and s_num and (int(p_num.group(0)) + int(s_num.group(0))) > 0:
            pv, sv = int(p_num.group(0)), int(s_num.group(0))
            pr = pv / (pv + sv)
            draw.text((sc(1020), sc(548)), f"PACE: {pace_raw}", font=_font(sc(26), True), fill=(255, 206, 68))
            st_lbl = f"SPIN: {spin_raw}"
            sb = draw.textbbox((0, 0), st_lbl, font=_font(sc(26), True))
            draw.text((width - sc(124) - (sb[2] - sb[0]), sc(548)), st_lbl, font=_font(sc(26), True), fill=(88, 220, 255))
            draw.rounded_rectangle((sc(1020), sc(588), width - sc(124), sc(616)), radius=sc(14), fill=(18, 44, 48, 255))
            bar_span = (width - sc(124)) - sc(1020)
            sx = sc(1020) + max(sc(30), min(bar_span - sc(30), int(bar_span * pr)))
            draw.rounded_rectangle((sc(1020), sc(588), sx, sc(616)), radius=sc(14), fill=(252, 202, 64, 255))
            draw.rounded_rectangle((sx + sc(4), sc(588), width - sc(124), sc(616)), radius=sc(14), fill=(68, 218, 255, 255))
        else:
            fallback_insight = "Prefer chasing captain & death-over pacers if bowling first dominates." if (bowl_m and bat_m and int(bowl_m.group(1)) > int(bat_m.group(1))) else "Balanced pace & spin attack recommended; confirm pitch strip at toss."
            pf = _font(sc(22), False)
            for idx, line in enumerate(_wrap_text(draw, fallback_insight, pf, sc(760), max_lines=2)):
                draw.text((sc(1020), sc(552 + idx * 32)), line, font=pf, fill=(228, 240, 242))

        # Bottom Section: Recent Matches at Venue (if present) + Pitch Report
        recent_lines = [x.strip() for x in str(data.get("recent_matches") or "").splitlines() if x.strip()][:3]
        if recent_lines:
            bot_panel = (sc(90), sc(672), width - sc(90), sc(968))
            _draw_glass_panel(base, bot_panel, radius=sc(20), fill=(8, 26, 30, 228), outline=(*gold, 175), width=max(2, sc(2)), scale=s)
            draw = ImageDraw.Draw(base)
            draw.text((sc(124), sc(690)), "RECENT MATCHES AT THIS VENUE", font=_font(sc(22), True), fill=gold)
            for r_idx, m_line in enumerate(recent_lines):
                ry = sc(728) + r_idx * sc(62)
                draw.rounded_rectangle((sc(124), ry, width - sc(124), ry + sc(52)), radius=sc(12), fill=(14, 38, 44, 235), outline=(92, 224, 255, 115), width=1)
                parts = [p.strip() for p in m_line.split("•")]
                score_part = parts[0] if len(parts) >= 1 else m_line
                res_part = parts[1] if len(parts) >= 2 else ""
                meta_part = parts[2] if len(parts) >= 3 else ""
                sf = _fit_text(draw, score_part, sc(880), sc(25), True, sc(16))
                draw.text((sc(146), ry + sc(12)), score_part, font=sf, fill=(255, 255, 255))
                if res_part:
                    rf = _fit_text(draw, res_part, sc(320), sc(22), True, sc(15))
                    rb = draw.textbbox((0, 0), res_part, font=rf)
                    draw.rounded_rectangle((sc(1055), ry + sc(9), sc(1085) + (rb[2] - rb[0]), ry + sc(43)), radius=sc(8), fill=(252, 202, 64, 255))
                    draw.text((sc(1070), ry + sc(14)), res_part, font=rf, fill=(14, 22, 26))
                if meta_part:
                    mf = _fit_text(draw, meta_part, sc(430), sc(20), False, sc(14))
                    mb = draw.textbbox((0, 0), meta_part, font=mf)
                    draw.text((width - sc(146) - (mb[2] - mb[0]), ry + sc(15)), meta_part, font=mf, fill=(180, 222, 234))
            pitch_txt = _clean(data.get("pitch_note") or "")
            if pitch_txt:
                pf = _fit_text(draw, "INSIGHT: " + pitch_txt, width - sc(260), sc(21), True, sc(14))
                draw.text((sc(124), sc(924)), "INSIGHT: " + pitch_txt, font=pf, fill=(255, 218, 120))
        else:
            bot_panel = (sc(90), sc(672), width - sc(90), sc(965))
            _draw_glass_panel(base, bot_panel, radius=sc(20), fill=(8, 26, 30, 224), outline=(*gold, 170), width=max(2, sc(2)), scale=s)
            draw = ImageDraw.Draw(base)
            draw.text((sc(124), sc(698)), "PITCH REPORT & KEY INSIGHT", font=_font(sc(24), True), fill=gold)
            pitch_txt = _clean(data.get("pitch_note") or "")
            if not pitch_txt:
                pitch_txt = "Expect good batting value early; check dew factor and final pitch report at toss."
            ptf = _font(sc(28), False)
            for idx, line in enumerate(_wrap_text(draw, pitch_txt, ptf, width - sc(260), max_lines=4)):
                draw.text((sc(124), sc(750 + idx * 44)), line, font=ptf, fill=(255, 255, 255))

    elif kind == "dream11":
        players = data.get("dream11_players", [])
        if isinstance(players, str):
            players = [x.strip() for x in players.splitlines() if x.strip()]
        if not players:
            players = _auto_build_dream11_lines(data.get("players_a_objs") or [], data.get("players_b_objs") or [])
        if not players:
            players = ["Use 'Auto-fill balanced Dream11 XI' in Section 6 to populate 11 picks"]

        role_colors = {
            "WK": (68, 218, 255),
            "BAT": (255, 208, 68),
            "AR": (255, 152, 62),
            "BOWL": (188, 136, 255),
        }
        shown = players[:12]
        columns = 3
        rows_total = (len(shown) + columns - 1) // columns
        margin_x = sc(84)
        gap_x = sc(28)
        gap_y = sc(22)
        top_y = sc(236)
        note_h = sc(76) if _clean(data.get("prediction_note") or "") else 0
        avail_h = (height - sc(102) - note_h) - top_y
        card_w = (width - 2 * margin_x - gap_x * (columns - 1)) // columns
        card_h = min(sc(156), (avail_h - gap_y * (rows_total - 1)) // max(1, rows_total))
        av_size = min(sc(104), card_h - sc(28))

        for i, raw_line in enumerate(shown):
            row, col = divmod(i, columns)
            x = margin_x + col * (card_w + gap_x)
            y = top_y + row * (card_h + gap_y)

            m_role = re.match(r"^(WK|BAT|AR|ALL|BOWL)\s*[—–\-:]\s*(.*)$", raw_line, re.I)
            role_tag = m_role.group(1).upper() if m_role else ""
            if role_tag == "ALL":
                role_tag = "AR"
            name_part = m_role.group(2).strip() if m_role else raw_line
            is_c = bool(re.search(r"\(C\)", name_part, re.I))
            is_vc = bool(re.search(r"\(VC\)", name_part, re.I))
            clean_name = re.sub(r"\s*\([^)]*\)", "", name_part).strip() or name_part
            r_col = role_colors.get(role_tag, gold)

            _draw_glass_panel(
                base, (x, y, x + card_w, y + card_h), radius=sc(20),
                fill=(8, 24, 18, 228), outline=(*(gold if is_c else r_col), 225), width=max(2, sc(3 if (is_c or is_vc) else 2)),
                top_accent=(*r_col, 245), scale=s,
            )
            draw = ImageDraw.Draw(base)

            portrait_img = None
            if include_portraits and player_images:
                img_url = player_images.get(_normalize_player_key(raw_line), "")
                if img_url:
                    portrait_img = _fetch_portrait_image(img_url, cache=portrait_cache)

            if portrait_img is not None:
                avatar = _make_circular_portrait(portrait_img, size=av_size, border_color=gold if is_c else r_col, border_width=max(2, sc(3)))
                base.paste(avatar, (x + sc(18), y + (card_h - av_size) // 2 + sc(2)), avatar)
                draw = ImageDraw.Draw(base)
                text_left = x + sc(32) + av_size
                text_max_w = card_w - av_size - sc(115)
            else:
                text_left = x + sc(26)
                text_max_w = card_w - sc(115)

            if role_tag:
                draw.rounded_rectangle((text_left, y + sc(24), text_left + sc(74), y + sc(52)), radius=sc(8), fill=(*r_col, 255))
                rf = _font(sc(18), True)
                rb = draw.textbbox((0, 0), role_tag, font=rf)
                draw.text((text_left + (sc(74) - (rb[2] - rb[0])) / 2, y + sc(28)), role_tag, font=rf, fill=(10, 18, 22))
                name_y = y + sc(66)
            else:
                name_y = y + (card_h - sc(34)) // 2

            nf = _fit_text(draw, clean_name, text_max_w, sc(30), True, sc(18))
            draw.text((text_left, name_y), clean_name, font=nf, fill=(255, 255, 255))

            if is_c or is_vc:
                badge_col = (255, 204, 52, 255) if is_c else (216, 228, 242, 255)
                badge_lbl = "C" if is_c else "VC"
                mult_lbl = "2x" if is_c else "1.5x"
                bd = sc(58)
                bx, by = x + card_w - sc(74), y + (card_h - bd) // 2
                draw.ellipse((bx, by, bx + bd, by + bd), fill=badge_col, outline=(255, 255, 255), width=max(2, sc(2)))
                bf = _font(sc(24 if is_c else 20), True)
                bb = draw.textbbox((0, 0), badge_lbl, font=bf)
                draw.text((bx + (bd - (bb[2] - bb[0])) / 2, by + sc(8)), badge_lbl, font=bf, fill=(14, 18, 24))
                mf = _font(sc(13), True)
                mb = draw.textbbox((0, 0), mult_lbl, font=mf)
                draw.text((bx + (bd - (mb[2] - mb[0])) / 2, by + sc(36)), mult_lbl, font=mf, fill=(14, 18, 24))

        pred_note = _clean(data.get("prediction_note") or "")
        if pred_note:
            _draw_glass_panel(base, (sc(84), height - sc(156), width - sc(84), height - sc(92)), radius=sc(14), fill=(6, 20, 15, 226), outline=(*gold, 180), width=max(2, sc(2)), scale=s)
            draw = ImageDraw.Draw(base)
            pf = _fit_text(draw, pred_note, width - sc(240), sc(25), True, sc(17))
            pb = draw.textbbox((0, 0), pred_note, font=pf)
            draw.text(((width - (pb[2] - pb[0])) / 2, height - sc(138)), pred_note, font=pf, fill=gold)

    return base.convert("RGB")



# ---------------------------------------------------------------------------
# PREET HINDI TTS (jollyjattjunktion-beep/tts) + SECTION & COMBINED MP4 ENGINE
# ---------------------------------------------------------------------------

def clean_preet_hindi_script(text: str) -> str:
    """Port of PreetHindiTTS Hindi Cricket Auto-Cleaner for natural cricket voiceovers."""
    s = str(text or "")
    # Strip SSML/pause/emotion tags like <#0.5#>, [pause 1s], [confident]
    s = re.sub(r"<#[^>]*#>", " ", s)
    s = re.sub(r"\[[^\]]*\]", " ", s)
    # Strip markdown formatting symbols
    s = re.sub(r"[*_`#>]+", " ", s)
    # Convert common cricket acronyms & brand names to Devanagari phonetics
    replacements = [
        (r"\bPREET\s+SPORTS\b", "प्रीत स्पोर्ट्स"),
        (r"\bT20(?:I|Is)?\b", "टी-ट्वेंटी"),
        (r"\bODIs?\b", "ओडीआई"),
        (r"\bNRR\b", "नेट रन रेट"),
        (r"\bIPL\b", "आईपीएल"),
        (r"\bH2H\b", "हेड टू हेड"),
        (r"\bDream11\b", "ड्रीम इलेवन"),
        (r"\bWK\b", "विकेटकीपर"),
        (r"\bXI\b", "इलेवन"),
        (r"\bVS\b", "वर्सेस"),
    ]
    for pat, rep in replacements:
        s = re.sub(pat, rep, s, flags=re.I)
    s = re.sub(r"\s+", " ", s).strip()
    s = re.sub(r"\s+([.,!?।])", r"\1", s)
    return s


GITHUB_PIPER_MODEL_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "models")
GITHUB_PIPER_ONNX_PATH = os.path.join(GITHUB_PIPER_MODEL_DIR, "preet_hindi.onnx")
GITHUB_PIPER_JSON_PATH = os.path.join(GITHUB_PIPER_MODEL_DIR, "preet_hindi.onnx.json")
DEFAULT_PREET_ONNX_URL = "https://github.com/jollyjattjunktion-beep/sports-thumbnail-generator/releases/download/v1.0-voice/preet_hindi.onnx"


_LAST_PIPER_DOWNLOAD_ERROR = ""


def _ensure_remote_piper_file(env_url_key: str, target_filename: str, default_url: str = "") -> str:
    """Download and cache the Piper model file once from env URL or saved default URL."""
    global _LAST_PIPER_DOWNLOAD_ERROR
    _LAST_PIPER_DOWNLOAD_ERROR = ""
    url = os.environ.get(env_url_key, "").strip() or default_url.strip()
    if not url:
        return ""
    last_err = ""
    for candidate_dir in (os.path.join(tempfile.gettempdir(), "preet_piper_model"), GITHUB_PIPER_MODEL_DIR):
        try:
            os.makedirs(candidate_dir, exist_ok=True)
            dest = os.path.join(candidate_dir, target_filename)
            if os.path.isfile(dest) and os.path.getsize(dest) > 1024 * 1024:
                return dest
            resp = None
            for verify_ssl in (True, False):
                try:
                    resp = requests.get(
                        url,
                        headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/126.0.0.0 Safari/537.36", "Accept": "*/*"},
                        timeout=(15, 300),
                        stream=True,
                        verify=verify_ssl,
                    )
                    resp.raise_for_status()
                    break
                except requests.exceptions.SSLError as ssl_e:
                    last_err = str(ssl_e)
                    resp = None
                    continue
            if resp is None:
                continue
            tmp_dest = dest + ".part"
            total = 0
            with open(tmp_dest, "wb") as out_f:
                for chunk in resp.iter_content(chunk_size=1024 * 512):
                    if chunk:
                        out_f.write(chunk)
                        total += len(chunk)
            resp.close()
            if total < 1024 * 100:
                last_err = f"Downloaded file from {url} was too small ({total} bytes) — server may have returned an HTML error page."
                continue
            os.replace(tmp_dest, dest)
            return dest
        except Exception as e:
            last_err = f"{type(e).__name__}: {e}"
            continue
    _LAST_PIPER_DOWNLOAD_ERROR = last_err
    return ""


def _find_local_piper_model(allow_download: bool = False) -> tuple[str, str]:
    """Locate saved preet_hindi.onnx and preet_hindi.onnx.json inside the GitHub repo (models/) or env paths."""
    env_onnx = os.environ.get("PREET_TTS_ONNX_PATH", "").strip()
    env_json = os.environ.get("PREET_TTS_JSON_PATH", "").strip()
    if env_onnx and os.path.isfile(env_onnx):
        cfg = env_json if (env_json and os.path.isfile(env_json)) else (
            env_onnx + ".json" if os.path.isfile(env_onnx + ".json") else (GITHUB_PIPER_JSON_PATH if os.path.isfile(GITHUB_PIPER_JSON_PATH) else "")
        )
        return env_onnx, cfg

    base_dir = os.path.dirname(os.path.abspath(__file__))
    search_dirs = [
        GITHUB_PIPER_MODEL_DIR,
        os.path.join(os.getcwd(), "models"),
        base_dir,
        os.getcwd(),
        os.path.join(tempfile.gettempdir(), "preet_piper_model"),
    ]
    found_onnx = ""
    found_cfg = ""
    for d in search_dirs:
        if not os.path.isdir(d):
            continue
        if not found_onnx:
            for fname in ("preet_hindi.onnx", "preet_hindi_voxsherpa.onnx"):
                p = os.path.join(d, fname)
                if os.path.isfile(p):
                    found_onnx = p
                    break
            if not found_onnx:
                for fname in sorted(os.listdir(d)):
                    if fname.lower().endswith(".onnx"):
                        found_onnx = os.path.join(d, fname)
                        break
        if not found_cfg:
            for cfg_name in ("preet_hindi.onnx.json", "preet_hindi_voxsherpa.onnx.json", "config.json"):
                p = os.path.join(d, cfg_name)
                if os.path.isfile(p):
                    found_cfg = p
                    break
            if not found_cfg and found_onnx and os.path.isfile(found_onnx + ".json"):
                found_cfg = found_onnx + ".json"

    if allow_download:
        if not found_onnx:
            found_onnx = _ensure_remote_piper_file("PREET_TTS_ONNX_URL", "preet_hindi.onnx", default_url=DEFAULT_PREET_ONNX_URL)
        if not found_cfg:
            found_cfg = _ensure_remote_piper_file("PREET_TTS_JSON_URL", "preet_hindi.onnx.json")

    return found_onnx, found_cfg


@st.cache_resource(show_spinner=False)
def _load_cached_piper_voice(onnx_path: str, config_path: str = ""):
    """Load Piper ONNX model once with low-RAM ONNX Runtime options for Render 512MB containers."""
    import onnxruntime as ort
    from piper.voice import PiperVoice

    gc.collect()
    orig_session = ort.InferenceSession

    def _low_mem_session(path_or_bytes, sess_options=None, providers=None, **kwargs):
        opts = sess_options or ort.SessionOptions()
        opts.enable_cpu_mem_arena = False
        opts.enable_mem_pattern = False
        opts.intra_op_num_threads = 1
        opts.inter_op_num_threads = 1
        return orig_session(path_or_bytes, sess_options=opts, providers=providers or ["CPUExecutionProvider"], **kwargs)

    ort.InferenceSession = _low_mem_session
    try:
        return PiperVoice.load(onnx_path, config_path=config_path or None)
    finally:
        ort.InferenceSession = orig_session


def synthesize_preet_voice(
    script_text: str,
    engine: str = "preet_piper",
    speed: float = 0.94,
    sentence_pause: float = 0.45,
    onnx_path: str = "",
    config_path: str = "",
    edge_voice: str = "hi-IN-MadhurNeural",
) -> tuple[bytes | None, str, str]:
    """
    Convert script text to audio bytes (WAV for Piper, MP3 for Edge-TTS).
    Returns (audio_bytes, extension, error_message).
    """
    cleaned = clean_preet_hindi_script(script_text)
    if not cleaned:
        return None, "", "Script is empty. Enter text before converting to audio."

    # 1. Custom Preet Hindi Piper (.onnx) voice (matching PreetHindiTTS settings: speed 0.94x => length_scale ~1.06)
    if engine == "preet_piper":
        if not onnx_path or not os.path.isfile(onnx_path):
            local_onnx, local_cfg = _find_local_piper_model(allow_download=True)
            onnx_path = onnx_path or local_onnx
            config_path = config_path or local_cfg
        if not onnx_path or not os.path.isfile(onnx_path):
            detail = f" (Download error from {os.environ.get('PREET_TTS_ONNX_URL') or DEFAULT_PREET_ONNX_URL}: {_LAST_PIPER_DOWNLOAD_ERROR})" if _LAST_PIPER_DOWNLOAD_ERROR else ""
            return None, "", (
                f"Could not load preet_hindi.onnx{detail}. Switch to Edge-TTS Hindi Neural or check the model URL."
            )
        try:
            gc.collect()
            voice = _load_cached_piper_voice(onnx_path, config_path or "")
            length_scale = round(1.0 / max(0.5, min(1.5, float(speed))), 3)
            buf = io.BytesIO()
            with wave.open(buf, "wb") as wf:
                try:
                    # piper-tts >= 1.3 SynthesisConfig API
                    from piper.config import SynthesisConfig
                    syn_cfg = SynthesisConfig(length_scale=length_scale)
                    voice.synthesize_wav(cleaned, wf, syn_config=syn_cfg)
                except Exception:
                    # piper-tts 1.2 API
                    voice.synthesize(cleaned, wf, length_scale=length_scale, sentence_silence=float(sentence_pause))
            data_bytes = buf.getvalue()
            if len(data_bytes) < 100:
                return None, "", "Piper generated empty audio. Check that preet_hindi.onnx.json matches the model."
            return data_bytes, "wav", ""
        except ImportError:
            return None, "", "piper-tts is not installed. Add `piper-tts` to requirements.txt or use Edge-TTS Hindi Neural."
        except Exception as exc:
            return None, "", f"Preet Piper TTS error: {exc}"

    # 2. Built-in Microsoft Edge-TTS Hindi Neural voice (instant, zero-upload fallback)
    try:
        import edge_tts

        rate_pct = int(round((float(speed) - 1.0) * 100))
        rate_str = f"{rate_pct:+d}%"

        async def _run_edge() -> bytes:
            comm = edge_tts.Communicate(cleaned, voice=edge_voice, rate=rate_str)
            chunks = []
            async for chunk in comm.stream():
                if chunk.get("type") == "audio":
                    chunks.append(chunk["data"])
            return b"".join(chunks)

        try:
            audio_bytes = asyncio.run(_run_edge())
        except RuntimeError:
            loop = asyncio.new_event_loop()
            try:
                audio_bytes = loop.run_until_complete(_run_edge())
            finally:
                loop.close()
        if not audio_bytes:
            return None, "", "Edge-TTS returned empty audio."
        return audio_bytes, "mp3", ""
    except ImportError:
        return None, "", "edge-tts is not installed. Add `edge-tts` to requirements.txt."
    except Exception as exc:
        return None, "", f"Edge-TTS error: {exc}"


def _resolve_ffmpeg_exe() -> str:
    """Return system ffmpeg or bundled imageio-ffmpeg binary."""
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return ""


def _build_default_slide_scripts(data: dict) -> dict[str, str]:
    """Auto-generate tailored Hindi/Hinglish Preet Sports scripts matching each of the 6 slides."""
    team_a = _clean(data.get("team_a") or "Team A")
    team_b = _clean(data.get("team_b") or "Team B")
    comp = _clean(data.get("competition") or f"{team_a} vs {team_b} मुकाबला")
    ground = _clean(data.get("ground") or "स्टेडियम")
    avg_score = _clean(data.get("avg_score") or "")
    toss_note = _clean(data.get("toss_note") or "")
    h2h_score = _clean(data.get("h2h_score") or "")

    def top_names(raw, count=6):
        lines = [re.sub(r"\s*\([^)]*\)", "", x).strip() for x in str(raw or "").splitlines() if x.strip()]
        lines = [re.sub(r"^(?:WK|BAT|AR|ALL|BOWL)\s*[—–\-:]\s*", "", l, flags=re.I) for l in lines]
        return ", ".join(lines[:count])

    pa_top = top_names(data.get("players_a"), 6)
    pb_top = top_names(data.get("players_b"), 6)
    d11_top = top_names(data.get("dream11_players"), 5)

    return {
        "intro": (
            f"नमस्कार दोस्तों, स्वागत है PREET SPORTS पर! आज हम बात करेंगे {comp} के बड़े मुकाबले की, "
            f"जहां {team_a} और {team_b} आमने-सामने होंगी {ground} में। "
            f"इस वीडियो में हम जानेंगे दोनों टीमों की संभावित प्लेइंग इलेवन, हेड टू हेड रिकॉर्ड, पिच रिपोर्ट और ड्रीम इलेवन प्रेडिक्शन।"
        ),
        "team_a": (
            f"सबसे पहले बात करते हैं {team_a} की संभावित प्लेइंग इलेवन की। "
            + (f"इस स्क्वाड के प्रमुख खिलाड़ी हैं {pa_top}। " if pa_top else "")
            + f"बल्लेबाजी और गेंदबाजी का संतुलन {team_a} के लिए इस मैच में निर्णायक रहेगा। फाइनल इलेवन टॉस के बाद कन्फर्म होगी।"
        ),
        "team_b": (
            f"अब नजर डालते हैं {team_b} की संभावित प्लेइंग इलेवन पर। "
            + (f"टीम के मुख्य चेहरे हैं {pb_top}। " if pb_top else "")
            + f"{team_b} के पास मैच पलटने वाले ऑलराउंडर और गेंदबाज मौजूद हैं जो मुकाबला रोमांचक बना सकते हैं।"
        ),
        "h2h": (
            f"हेड टू हेड और टीम कम्पैरिजन की बात करें, "
            + (f"तो पिछले मुकाबलों में स्कोर {h2h_score} रहा है। " if h2h_score else "तो दोनों टीमों के बीच हमेशा कांटे की टक्कर देखने को मिली है। ")
            + (f"टीम कम्पैरिजन के आंकड़े साफ दिखाते हैं कि दोनों टीमों के जीत प्रतिशत और औसत स्कोर में कड़ा मुकाबला है। " if _clean(data.get("team_comparison") or "") else "")
            + f"दोनों टीमों का हालिया फॉर्म बताता है कि शुरुआत के ओवर इस मैच की दिशा तय करेंगे।"
        ),
        "venue": (
            f"अब बात करते हैं पिच रिपोर्ट और वेन्यू स्टैट्स की। यह मैच {ground} में खेला जाएगा। "
            + (f"यहां पहली पारी का औसत स्कोर करीब {avg_score} रन है" + (f" और दूसरी पारी का औसत {data.get('avg_2nd_score')} रन है। " if _clean(data.get("avg_2nd_score") or "") else "। ") if avg_score else "")
            + (f"तेज और स्पिन गेंदबाजी के आंकड़े देखें तो पेसर्स ने {data.get('pace_wkts')} और स्पिनर्स ने {data.get('spin_wkts')} झटके हैं। " if (_clean(data.get("pace_wkts") or "") and _clean(data.get("spin_wkts") or "")) else "")
            + (f"टॉस ट्रेंड देखें तो {toss_note}। " if toss_note else "")
            + (f"मौसम की बात करें तो {data.get('weather_note')} रहने की उम्मीद है। " if _clean(data.get("weather_note") or "") else "")
            + "टॉस जीतने वाली टीम पिच और ओस को ध्यान में रखकर बड़ा फैसला ले सकती है।"
        ),
        "dream11": (
            f"अंत में बात करते हैं Dream11 फैंटेसी प्रेडिक्शन की। "
            + (f"हमारी संभावित टीम में प्रमुख पिक्स हैं {d11_top}। " if d11_top else "")
            + "कप्तान और उपकप्तान का चुनाव पिच रिपोर्ट और टॉस के बाद ही फाइनल करें। वीडियो पसंद आए तो PREET SPORTS को सब्सक्राइब जरूर करें!"
        ),
    }


def render_section_video(
    image,
    audio_bytes: bytes,
    audio_ext: str = "wav",
    video_size: tuple[int, int] = (1920, 1080),
    fade_sec: float = 0.35,
) -> tuple[bytes | None, str]:
    """Create a synced YouTube MP4 clip where the slide image displays for the exact audio duration."""
    ffmpeg = _resolve_ffmpeg_exe()
    if not ffmpeg:
        return None, "FFmpeg not found. Add `imageio-ffmpeg` to requirements.txt."
    if not audio_bytes:
        return None, "Generate or upload audio for this slide first."

    vw, vh = video_size
    with tempfile.TemporaryDirectory(prefix="preet_sec_") as tmpdir:
        img_path = os.path.join(tmpdir, "slide.png")
        aud_path = os.path.join(tmpdir, f"voice.{audio_ext or 'wav'}")
        out_path = os.path.join(tmpdir, "section.mp4")

        if isinstance(image, (bytes, bytearray)):
            with open(img_path, "wb") as f:
                f.write(image)
        else:
            slide = image.convert("RGB")
            if slide.size != (vw, vh):
                slide = slide.resize((vw, vh), Image.Resampling.LANCZOS)
            slide.save(img_path, format="PNG")
            del slide
        with open(aud_path, "wb") as f:
            f.write(audio_bytes)

        # Clean 16:9 H.264 + AAC 48kHz stereo MP4 with low-RAM FFmpeg flags for Render containers
        vf = f"scale={vw}:{vh}:flags=lanczos,format=yuv420p,fade=t=in:st=0:d={fade_sec:.2f}"
        af = "apad=pad_dur=0.5"
        cmd = [
            ffmpeg, "-y", "-threads", "2",
            "-loop", "1", "-framerate", "24", "-i", img_path,
            "-i", aud_path,
            "-vf", vf,
            "-af", af,
            "-c:v", "libx264", "-preset", "ultrafast", "-tune", "stillimage", "-crf", "21",
            "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
            "-shortest", "-movflags", "+faststart",
            out_path,
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        if proc.returncode != 0 or not os.path.isfile(out_path):
            return None, f"FFmpeg section render failed: {(proc.stderr or '')[-400:]}"
        with open(out_path, "rb") as f:
            return f.read(), ""


def combine_section_videos(section_mp4s: list[bytes]) -> tuple[bytes | None, str]:
    """Combine multiple section MP4 clips in order into one seamless YouTube MP4 video."""
    ffmpeg = _resolve_ffmpeg_exe()
    if not ffmpeg:
        return None, "FFmpeg not found. Add `imageio-ffmpeg` to requirements.txt."
    valid = [b for b in section_mp4s if b]
    if not valid:
        return None, "No section videos available to combine."
    if len(valid) == 1:
        return valid[0], ""

    with tempfile.TemporaryDirectory(prefix="preet_combine_") as tmpdir:
        list_path = os.path.join(tmpdir, "concat.txt")
        out_path = os.path.join(tmpdir, "combined.mp4")
        lines = []
        for idx, clip_bytes in enumerate(valid):
            clip_path = os.path.join(tmpdir, f"part_{idx:02d}.mp4")
            with open(clip_path, "wb") as f:
                f.write(clip_bytes)
            lines.append(f"file '{clip_path}'\n")
        with open(list_path, "w", encoding="utf-8") as f:
            f.writelines(lines)

        # Stream-copy concat works losslessly & instantly because all section clips share identical codecs/fps/sample rate
        cmd = [
            ffmpeg, "-y",
            "-f", "concat", "-safe", "0", "-i", list_path,
            "-c", "copy", "-movflags", "+faststart",
            out_path,
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        if proc.returncode != 0 or not os.path.isfile(out_path):
            # Fallback to re-encode if resolutions differed between sections
            cmd_re = [
                ffmpeg, "-y",
                "-f", "concat", "-safe", "0", "-i", list_path,
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
                "-movflags", "+faststart",
                out_path,
            ]
            proc = subprocess.run(cmd_re, capture_output=True, text=True, timeout=240)
            if proc.returncode != 0 or not os.path.isfile(out_path):
                return None, f"FFmpeg combine failed: {(proc.stderr or '')[-400:]}"
        with open(out_path, "rb") as f:
            return f.read(), ""


def show_match_preview_module():
    st.header("🎬 Match Preview Graphics Studio")
    st.caption("CREX match HTML + Cricbuzz squad page (player names and portraits) · six editable 16:9 graphics")
    st.session_state.setdefault("mp_team_a_edit", "TEAM A")
    st.session_state.setdefault("mp_team_b_edit", "TEAM B")
    st.session_state.setdefault("mp_players_a_edit", "")
    st.session_state.setdefault("mp_players_b_edit", "")
    st.session_state.setdefault("mp_portrait_cache", {})

    with st.expander("1. Match data sources", expanded=True):
        c1, c2 = st.columns(2)
        crex_url = c1.text_input("CREX match URL", placeholder="https://crex.com/cricket-live-score/...")
        icc_url = c2.text_input("Cricbuzz squads URL (player names + portraits)", placeholder="https://www.cricbuzz.com/cricket-match-squads/...")
        crex_pasted_html = st.text_area(
            "Paste CREX HTML code or copied page text (optional — extracts Venue Stats, Pace/Spin, Recent Matches & Team Comparison)",
            height=110,
            placeholder="Paste CREX page HTML or copied text (Venue Stats, Pace/Spin wickets, Recent Matches, Team Comparison)...",
            key="mp_crex_pasted_html",
        )
        if st.button("Fetch match sources", type="primary", use_container_width=True):
            with st.spinner("Fetching match pages..."):
                crex = fetch_match_source(crex_url) if crex_url.strip() else {"ok": False, "error": "CREX URL not entered"}
                if crex_pasted_html.strip():
                    pasted_blob = crex_pasted_html.strip()
                    if crex.get("ok"):
                        crex["html"] = (crex.get("html") or "") + "\n" + pasted_blob
                        crex["text"] = (crex.get("text") or "") + "\n" + pasted_blob
                        crex["title"] = (crex.get("title") or "CREX URL") + " + Pasted CREX HTML"
                    else:
                        crex = {
                            "ok": True,
                            "url": crex_url.strip() or "https://crex.com/pasted",
                            "title": "Pasted CREX HTML / Stats",
                            "html": pasted_blob,
                            "text": pasted_blob,
                            "crex_state": _json_from_crex_html(pasted_blob) if "<" in pasted_blob else {},
                        }
                icc = fetch_match_source(icc_url, source_type="cricbuzz") if icc_url.strip() else {"ok": False, "error": "Cricbuzz squads URL not entered"}
                bundle = parse_source_bundle(crex, icc)
                st.session_state["mp_crex"] = crex
                st.session_state["mp_icc"] = icc
                st.session_state["mp_bundle"] = bundle
                st.session_state["mp_team_a"] = bundle.get("team_a", "TEAM A")
                st.session_state["mp_team_b"] = bundle.get("team_b", "TEAM B")
                st.session_state["mp_team_a_edit"] = st.session_state["mp_team_a"]
                st.session_state["mp_team_b_edit"] = st.session_state["mp_team_b"]
                st.session_state["mp_players_a"] = "\n".join(bundle.get("players_a", []))
                st.session_state["mp_players_b"] = "\n".join(bundle.get("players_b", []))
                st.session_state["mp_players_a_edit"] = st.session_state["mp_players_a"]
                st.session_state["mp_players_b_edit"] = st.session_state["mp_players_b"]
                for field, target in (("h2h_score","mp_h2h_score"),("h2h_label","mp_h2h_label"),
                                      ("h2h_note","mp_h2h_note"),("form_a","mp_form_a"),
                                      ("form_b","mp_form_b"),("ground","mp_ground"),
                                      ("avg_score","mp_avg_score"),("avg_2nd_score","mp_avg_2nd_score"),
                                      ("pace_wkts","mp_pace_wkts"),("spin_wkts","mp_spin_wkts"),
                                      ("toss_note","mp_toss_note"),("pitch_note","mp_pitch_note"),
                                      ("weather_note","mp_weather_note"),("venue_records","mp_venue_records"),
                                      ("recent_matches","mp_recent_matches"),("team_comparison","mp_team_comparison"),
                                      ("competition","mp_competition"),("date_venue","mp_date_venue")):
                    if bundle.get(field) not in (None, ""):
                        st.session_state[target] = str(bundle[field])
        for key, label in (("mp_crex", "CREX"), ("mp_icc", "CRICBUZZ")):
            result = st.session_state.get(key)
            if result:
                (st.success if result.get("ok") else st.warning)(f"{label}: " + (result.get("title") or "Page fetched") if result.get("ok") else f"{label}: {result.get('error')}")
    bundle = st.session_state.get("mp_bundle", {})
    st.divider()
    st.subheader("2. Match information")
    a, b = st.columns(2)
    team_a = a.text_input("Team A", key="mp_team_a_edit")
    team_b = b.text_input("Team B", key="mp_team_b_edit")
    c, d = st.columns(2)
    competition = c.text_input("Tournament / series", value=st.session_state.get("mp_competition", ""))
    date_venue = d.text_input("Match date • time • venue", value=st.session_state.get("mp_date_venue", ""))
    with st.expander("3. Probable playing XIs — editable", expanded=True):
        p1, p2 = st.columns(2)
        players_a = p1.text_area(f"{team_a} players (one per line)", key="mp_players_a_edit", height=250, placeholder="Player 1\nPlayer 2\n...")
        players_b = p2.text_area(f"{team_b} players (one per line)", key="mp_players_b_edit", height=250, placeholder="Player 1\nPlayer 2\n...")
        st.caption("Cricbuzz squad names are imported automatically into Team A and Team B. A squad is not a confirmed playing XI; verify the final 11 at toss.")
        include_portraits = st.checkbox("Show fetched player portraits on Team A, Team B & Dream11 graphics", value=True, key="mp_include_portraits")

    # Show fetched Team A and Team B player portraits right below the squad boxes.
    players_a_objs = bundle.get("players_a_objs") or []
    players_b_objs = bundle.get("players_b_objs") or []
    cb_data = st.session_state.get("mp_icc", {}).get("cricbuzz_squads", {})
    if players_a_objs or players_b_objs:
        img_count = sum(bool(p.get("image")) for p in (players_a_objs + players_b_objs))
        st.success(
            f"Cricbuzz squads loaded ({cb_data.get('method', 'parsed')}): "
            f"{team_a} ({len(players_a_objs)}) • {team_b} ({len(players_b_objs)}) • "
            f"Player portraits: {img_count}"
        )
        with st.expander(f"Fetched player images — {team_a} & {team_b}", expanded=True):
            for group_label, group_players in ((team_a, players_a_objs), (team_b, players_b_objs)):
                if not group_players:
                    continue
                st.markdown(f"**{group_label} ({len(group_players)} players)**")
                portrait_cols = st.columns(5)
                for idx, player in enumerate(group_players):
                    with portrait_cols[idx % 5]:
                        portrait = _fetch_portrait_image(
                            player.get("image", ""),
                            cache=st.session_state.get("mp_portrait_cache", {}),
                        )
                        if portrait is not None:
                            st.image(portrait, width=84)
                        else:
                            st.caption("Portrait unavailable")
                        role_suffix = f"\n{player['role']}" if player.get("role") else ""
                        st.caption(f"{player.get('display_name') or player.get('name', '')}{role_suffix}")
    elif st.session_state.get("mp_icc", {}).get("ok"):
        st.warning("Cricbuzz squad extraction: " + (bundle.get("cricbuzz_note") or "No player profiles were extracted. A green source-fetch status only confirms the page loaded, not that player names were parsed."))

    with st.expander("4. Head-to-head & recent form", expanded=True):
        x1, x2, x3 = st.columns(3)
        h2h_score = x1.text_input("H2H score", value=st.session_state.get("mp_h2h_score", ""), placeholder="3 - 7")
        form_a = x2.text_input(f"{team_a} recent form", value=st.session_state.get("mp_form_a", ""), placeholder="L, L, L, W, W")
        form_b = x3.text_input(f"{team_b} recent form", value=st.session_state.get("mp_form_b", ""), placeholder="W, L, W, L, W")
        h2h_label = st.text_input("H2H sample label", value=st.session_state.get("mp_h2h_label", "LAST 10 MATCHES"))
        h2h_note = st.text_input("Additional H2H note", value=st.session_state.get("mp_h2h_note", ""))
        team_comparison = st.text_area(
            "Team comparison (Metric | Team A | Team B — auto-filled from CREX)",
            value=st.session_state.get("mp_team_comparison", ""),
            height=125,
            placeholder="Matches Played | 10 | 10\nWin % | 60% | 40%\nAvg Score | 283 | 270\nHighest Score | 406 | 430\nLowest Score | 89 | 114",
        )
    with st.expander("5. Pitch report, venue stats & recent matches", expanded=True):
        v1, v2, v3 = st.columns(3)
        ground = v1.text_input("Ground", value=st.session_state.get("mp_ground", ""))
        avg_score = v2.text_input("Average 1st innings", value=st.session_state.get("mp_avg_score", ""))
        avg_2nd_score = v3.text_input("Average 2nd innings", value=st.session_state.get("mp_avg_2nd_score", ""))
        v4, v5, v6 = st.columns(3)
        toss_note = v4.text_input("Toss / chase trend", value=st.session_state.get("mp_toss_note", ""))
        pace_wkts = v5.text_input("Pace wickets (CREX)", value=st.session_state.get("mp_pace_wkts", ""), placeholder="70 Wkt (67%)")
        spin_wkts = v6.text_input("Spin wickets (CREX)", value=st.session_state.get("mp_spin_wkts", ""), placeholder="35 Wkt (33%)")
        v7, v8 = st.columns(2)
        weather_note = v7.text_input("Weather forecast", value=st.session_state.get("mp_weather_note", ""), placeholder="26.8°C • Hazy sunshine • 72% Humidity • 0% Rain")
        venue_records = v8.text_input("Venue records (Highest / Lowest / Chased / Defended)", value=st.session_state.get("mp_venue_records", ""))
        pitch_note = st.text_input("Pitch report / insight", value=st.session_state.get("mp_pitch_note", ""))
        recent_matches = st.text_area(
            "Recent matches at venue (one per line — auto-filled from CREX)",
            value=st.session_state.get("mp_recent_matches", ""),
            height=105,
            placeholder="IND 271/1 (39.5) vs SA 270 (47.5) • IND Won • 3rd ODI, SA vs IND 2025",
        )
    st.session_state.setdefault("mp_dream11_edit", "")
    with st.expander("6. Dream11 prediction", expanded=True):
        if st.button("⚡ Auto-fill balanced Dream11 XI from fetched squads", use_container_width=True):
            auto_lines = _auto_build_dream11_lines(players_a_objs, players_b_objs)
            if auto_lines:
                st.session_state["mp_dream11_edit"] = "\n".join(auto_lines)
            else:
                st.warning("Fetch Cricbuzz squads first so players can be auto-filled.")
        dream11_players = st.text_area("Predicted XI (one player per line; add (C) / (VC) in text)", key="mp_dream11_edit", height=220, placeholder="WK — Player 1\nBAT — Player 2\nAR — Player 3 (C)\nBOWL — Player 4 (VC)")
        prediction_note = st.text_input("Selection / captaincy note", value="")
        broadcast_footer = st.text_input("Broadcast footer ticker (shown on slides)", value=f"PREET SPORTS  •  {team_a.upper()} VS {team_b.upper()} PRE-MATCH ANALYSIS  •  FINAL XI AT TOSS")
    bundle_text = bundle.get("raw_excerpt", "")
    if st.session_state.get("mp_icc", {}).get("ok"):
        cb_debug = (st.session_state["mp_icc"].get("cricbuzz_squads") or {})
        with st.expander("Cricbuzz extraction diagnostics"):
            st.write({
                "Parser method": cb_debug.get("method", ""),
                cb_debug.get("team1_name", "Team 1"): len(cb_debug.get("team1_players", [])),
                cb_debug.get("team2_name", "Team 2"): len(cb_debug.get("team2_players", [])),
                "Unassigned": len(cb_debug.get("unassigned", [])),
                "Portrait URLs found": cb_debug.get("image_count", 0),
            })
            st.write("Team markers detected")
            st.json(cb_debug.get("team_markers", []))
            st.write("First extracted player links")
            st.json(cb_debug.get("player_samples", []))
    if bundle.get("icc_note"):
        st.warning("ICC XI extraction: " + bundle["icc_note"])
    if bundle.get("icc_players"):
        st.success(f"ICC HTML player cards detected: {len(bundle['icc_players'])}")
        for player in bundle["icc_players"]:
            st.write(player.get("name", ""))
            if player.get("image"):
                st.image(player["image"], width=84)
    if bundle.get("venue_stats"):
        with st.expander("CREX venue data (raw extracted fields)"):
            st.json(bundle["venue_stats"])
    with st.expander("Fetched source text (for checking extraction)"):
        if bundle_text:
            st.text(bundle_text[:6000])
        else:
            st.info("Fetch one or both sources to view any readable page text.")
    data = {
        "team_a": team_a, "team_b": team_b, "competition": competition, "date_venue": date_venue,
        "players_a": players_a, "players_b": players_b,
        "players_a_objs": players_a_objs, "players_b_objs": players_b_objs,
        "player_images": bundle.get("player_images") or {},
        "player_roles": bundle.get("player_roles") or {},
        "include_portraits": include_portraits,
        "h2h_score": h2h_score,
        "form_a": form_a, "form_b": form_b, "h2h_label": h2h_label, "h2h_note": h2h_note,
        "team_comparison": team_comparison,
        "ground": ground, "avg_score": avg_score, "avg_2nd_score": avg_2nd_score, "toss_note": toss_note,
        "pace_wkts": pace_wkts, "spin_wkts": spin_wkts, "pitch_note": pitch_note,
        "weather_note": weather_note, "venue_records": venue_records, "recent_matches": recent_matches,
        "dream11_players": dream11_players, "prediction_note": prediction_note,
        "broadcast_footer": broadcast_footer,
        "source_flag": f"CREX + CRICBUZZ HTML FETCHED: {bundle.get('sources_ok',0)}/2  |  VERIFY XI / VENUE DATA BEFORE PUBLISHING",
    }
    st.divider()
    st.subheader("7. Generate the six-slide YouTube graphics")
    r1, r2 = st.columns(2)
    res_choice = r1.selectbox(
        "Export resolution",
        ["4K UHD (3840 × 2160) — YouTube Best", "Full HD (1920 × 1080) — Fast"],
        index=0,
        key="mp_export_resolution",
    )
    color_theme = r2.selectbox(
        "YouTube colour combination",
        list(YOUTUBE_COLOR_THEMES.keys()),
        index=0,
        key="mp_color_theme",
    )
    out_w, out_h = (3840, 2160) if res_choice.startswith("4K") else (1920, 1080)
    data["color_theme"] = color_theme
    kinds = ["intro", "team_a", "team_b", "h2h", "venue", "dream11"]
    names = ["01 Match intro", "02 Team A probable XI", "03 Team B probable XI", "04 Head-to-head", "05 Pitch & venue", "06 Dream11 prediction"]
    if st.button(f"✨ Render all 6 graphics ({out_w} × {out_h})", type="primary", use_container_width=True):
        with st.spinner(f"Rendering {out_w} × {out_h} YouTube PNG graphics..."):
            import zipfile
            cache = st.session_state.get("mp_portrait_cache", {})
            rendered = []
            zip_buffer = io.BytesIO()
            with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as archive:
                for kind, name in zip(kinds, names):
                    img_obj = render_card(kind, data, width=out_w, height=out_h, portrait_cache=cache)
                    png_buf = io.BytesIO()
                    img_obj.save(png_buf, format="PNG", compress_level=6)
                    png_bytes = png_buf.getvalue()
                    img_obj.close()
                    del img_obj, png_buf
                    rendered.append((kind, name, png_bytes))
                    archive.writestr(re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") + ".png", png_bytes)
                    gc.collect()
            st.session_state["mp_rendered"] = rendered
            st.session_state["mp_rendered_zip"] = zip_buffer.getvalue()
            # Auto-populate default slide scripts if empty
            defaults = _build_default_slide_scripts(data)
            for k, txt in defaults.items():
                if not st.session_state.get(f"mp_script_{k}"):
                    st.session_state[f"mp_script_{k}"] = txt

    st.session_state.setdefault("mp_slide_audio", {})
    st.session_state.setdefault("mp_slide_video", {})
    st.session_state.setdefault("mp_combined_video", None)
    st.session_state.setdefault("mp_piper_onnx_path", "")
    st.session_state.setdefault("mp_piper_cfg_path", "")

    if st.session_state.get("mp_rendered"):
        st.divider()
        st.subheader("8. Preet Hindi TTS Voiceover & YouTube Video Studio")
        with st.expander("🎙️ Voice & Video Settings (Preet Hindi Piper .onnx / Edge-TTS)", expanded=True):
            local_onnx, local_cfg = _find_local_piper_model()
            v1, v2, v3 = st.columns(3)
            tts_mode_label = v1.selectbox(
                "Voice engine",
                [
                    "Preet Hindi Piper (.onnx — jollyjattjunktion-beep/tts)",
                    "Edge-TTS Hindi Neural (hi-IN-MadhurNeural)",
                    "Edge-TTS Hindi Female (hi-IN-SwaraNeural)",
                ],
                index=0 if (local_onnx or DEFAULT_PREET_ONNX_URL) else 1,
                key="mp_tts_engine",
            )
            tts_speed = v2.slider("Voice speed (Preet default 0.94x)", 0.75, 1.25, 0.94, 0.02, key="mp_tts_speed")
            vid_res_label = v3.selectbox(
                "Video export resolution",
                ["Full HD (1920 × 1080) — Fast", "4K UHD (3840 × 2160) — YouTube 4K"],
                index=0,
                key="mp_video_res",
            )
            vid_size = (3840, 2160) if vid_res_label.startswith("4K") else (1920, 1080)

            if tts_mode_label.startswith("Preet Hindi Piper"):
                if local_onnx and local_cfg:
                    st.success(f"Preet Hindi voice loaded from GitHub repo: `models/{os.path.basename(local_onnx)}` + `models/{os.path.basename(local_cfg)}`")
                elif local_onnx:
                    st.success(f"Preet Hindi voice loaded from GitHub repo: `models/{os.path.basename(local_onnx)}`")
                elif local_cfg:
                    st.success(
                        f"Preet Hindi voice ready: `models/{os.path.basename(local_cfg)}` + saved model URL "
                        f"(`{os.environ.get('PREET_TTS_ONNX_URL') or DEFAULT_PREET_ONNX_URL}` — auto-downloads once when you click Convert Script to Audio)."
                    )
                else:
                    st.info(
                        "Saved GitHub model path: `models/preet_hindi.onnx` + `models/preet_hindi.onnx.json` "
                        "(or set `PREET_TTS_ONNX_URL` in Render Environment Variables)."
                    )

            if st.button("📝 Auto-write Hindi/Hinglish scripts for all 6 images", use_container_width=True):
                defaults = _build_default_slide_scripts(data)
                for k, txt in defaults.items():
                    st.session_state[f"mp_script_{k}"] = txt
                st.success("All 6 section scripts updated from fetched match data.")

        engine_key = "preet_piper" if tts_mode_label.startswith("Preet Hindi Piper") else "edge_tts"
        edge_voice_id = "hi-IN-SwaraNeural" if "Swara" in tts_mode_label else "hi-IN-MadhurNeural"

        rendered_items = st.session_state["mp_rendered"]
        # Handle legacy 2-tuple session state cleanly if present
        norm_rendered = []
        for idx, item in enumerate(rendered_items):
            if len(item) == 3:
                norm_rendered.append(item)
            else:
                norm_rendered.append((kinds[idx] if idx < len(kinds) else f"slide_{idx}", item[0], item[1]))

        for kind, name, image in norm_rendered:
            slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
            st.session_state.setdefault(f"mp_script_{kind}", _build_default_slide_scripts(data).get(kind, ""))
            with st.expander(name, expanded=True):
                if isinstance(image, (bytes, bytearray)):
                    png_data = bytes(image)
                else:
                    _b = io.BytesIO()
                    image.save(_b, format="PNG", compress_level=6)
                    png_data = _b.getvalue()
                st.image(png_data, use_container_width=True)
                st.download_button(
                    f"Download {name} PNG", data=png_data,
                    file_name=slug + ".png", mime="image/png",
                    use_container_width=True, key="dl_" + slug,
                )

                # Per-image script box + Audio Convert + Section Video builder
                script_val = st.text_area(
                    f"Script for {name} (spoken while this image is shown)",
                    key=f"mp_script_{kind}",
                    height=105,
                    placeholder="Enter Hindi / Hinglish narration for this slide...",
                )
                b1, b2 = st.columns(2)
                if b1.button(f"🎙️ Convert Script to Audio ({name})", key=f"btn_aud_{kind}", use_container_width=True):
                    with st.spinner(f"Generating voiceover for {name}..."):
                        a_bytes, a_ext, a_err = synthesize_preet_voice(
                            script_val,
                            engine=engine_key,
                            speed=tts_speed,
                            onnx_path=local_onnx,
                            config_path=local_cfg,
                            edge_voice=edge_voice_id,
                        )
                        if a_err:
                            st.error(a_err)
                        else:
                            st.session_state["mp_slide_audio"][kind] = (a_bytes, a_ext)
                            st.success(f"Audio ready for {name} ({a_ext.upper()}).")

                # Allow uploading a WAV/MP3 created in the PreetHindiTTS Android app directly
                up_aud = st.file_uploader(
                    f"Or upload WAV/MP3 from PreetHindiTTS app ({name})",
                    type=["wav", "mp3", "m4a"],
                    key=f"up_aud_{kind}",
                )
                if up_aud is not None:
                    ext = up_aud.name.rsplit(".", 1)[-1].lower() if "." in up_aud.name else "wav"
                    st.session_state["mp_slide_audio"][kind] = (up_aud.getvalue(), ext)

                audio_entry = st.session_state["mp_slide_audio"].get(kind)
                if audio_entry:
                    a_bytes, a_ext = audio_entry
                    st.audio(a_bytes, format=f"audio/{'mpeg' if a_ext == 'mp3' else a_ext}")
                    st.download_button(
                        f"⬇️ Download {name} Audio (.{a_ext})",
                        data=a_bytes, file_name=f"{slug}.{a_ext}",
                        mime="audio/mpeg" if a_ext == "mp3" else "audio/wav",
                        use_container_width=True, key=f"dl_aud_{kind}",
                    )

                if b2.button(f"🎬 Make Section Video ({name})", key=f"btn_vid_{kind}", use_container_width=True):
                    # Auto-generate audio first if user clicked Make Section Video directly
                    if not st.session_state["mp_slide_audio"].get(kind):
                        with st.spinner(f"Generating audio for {name}..."):
                            a_bytes, a_ext, a_err = synthesize_preet_voice(
                                script_val,
                                engine=engine_key,
                                speed=tts_speed,
                                onnx_path=local_onnx,
                                config_path=local_cfg,
                                edge_voice=edge_voice_id,
                            )
                            if a_err:
                                st.error(a_err)
                            else:
                                st.session_state["mp_slide_audio"][kind] = (a_bytes, a_ext)
                    audio_entry = st.session_state["mp_slide_audio"].get(kind)
                    if audio_entry:
                        with st.spinner(f"Rendering {vid_size[0]}×{vid_size[1]} MP4 for {name}..."):
                            v_bytes, v_err = render_section_video(image, audio_entry[0], audio_entry[1], video_size=vid_size)
                            if v_err:
                                st.error(v_err)
                            else:
                                st.session_state["mp_slide_video"][kind] = v_bytes
                                st.success(f"Section video ready for {name}!")

                sec_vid = st.session_state["mp_slide_video"].get(kind)
                if sec_vid:
                    st.video(sec_vid)
                    st.download_button(
                        f"⬇️ Download {name} Video (MP4)",
                        data=sec_vid, file_name=f"{slug}.mp4", mime="video/mp4",
                        use_container_width=True, key=f"dl_vid_{kind}",
                    )

        st.divider()
        st.subheader("9. Combine all sections into one YouTube video")
        c_all1, c_all2 = st.columns(2)
        if c_all1.button("🎙️ Convert All 6 Scripts to Audio", use_container_width=True):
            with st.spinner("Generating voiceovers for all 6 sections..."):
                ok_n = 0
                for kind, name, _ in norm_rendered:
                    s_txt = st.session_state.get(f"mp_script_{kind}", "")
                    a_bytes, a_ext, a_err = synthesize_preet_voice(
                        s_txt, engine=engine_key, speed=tts_speed,
                        onnx_path=local_onnx,
                        config_path=local_cfg,
                        edge_voice=edge_voice_id,
                    )
                    if a_err:
                        st.warning(f"{name}: {a_err}")
                    else:
                        st.session_state["mp_slide_audio"][kind] = (a_bytes, a_ext)
                        ok_n += 1
                if ok_n:
                    st.success(f"Generated audio for {ok_n}/{len(norm_rendered)} sections.")

        if c_all2.button("🎬 Build & Combine All Sections Into 1 Video (MP4)", type="primary", use_container_width=True):
            with st.spinner(f"Building missing section clips & combining into one {vid_size[0]}×{vid_size[1]} YouTube MP4..."):
                clips_in_order = []
                for kind, name, image in norm_rendered:
                    sec_clip = st.session_state["mp_slide_video"].get(kind)
                    if not sec_clip:
                        audio_entry = st.session_state["mp_slide_audio"].get(kind)
                        if not audio_entry:
                            s_txt = st.session_state.get(f"mp_script_{kind}", "")
                            if s_txt.strip():
                                a_bytes, a_ext, a_err = synthesize_preet_voice(
                                    s_txt, engine=engine_key, speed=tts_speed,
                                    onnx_path=local_onnx,
                                    config_path=local_cfg,
                                    edge_voice=edge_voice_id,
                                )
                                if not a_err and a_bytes:
                                    st.session_state["mp_slide_audio"][kind] = (a_bytes, a_ext)
                                    audio_entry = (a_bytes, a_ext)
                                else:
                                    st.warning(f"Skipped {name}: {a_err}")
                        if audio_entry:
                            sec_clip, v_err = render_section_video(image, audio_entry[0], audio_entry[1], video_size=vid_size)
                            if not v_err and sec_clip:
                                st.session_state["mp_slide_video"][kind] = sec_clip
                            else:
                                st.warning(f"Skipped {name}: {v_err}")
                    if sec_clip:
                        clips_in_order.append(sec_clip)
                if clips_in_order:
                    combined_bytes, c_err = combine_section_videos(clips_in_order)
                    if c_err:
                        st.error(c_err)
                    else:
                        st.session_state["mp_combined_video"] = combined_bytes
                        st.success(f"Combined {len(clips_in_order)} sections into one synced YouTube MP4!")
                else:
                    st.error("No section videos were generated. Check your voice settings or scripts above.")

        if st.session_state.get("mp_combined_video"):
            st.video(st.session_state["mp_combined_video"])
            st.download_button(
                "⬇️ Download Complete Combined YouTube Video (MP4)",
                data=st.session_state["mp_combined_video"],
                file_name=f"preet-sports-{re.sub(r'[^a-z0-9]+', '-', (team_a + '-vs-' + team_b).lower()).strip('-')}-preview.mp4",
                mime="video/mp4",
                type="primary",
                use_container_width=True,
                key="dl_combined_mp4",
            )

        zip_bytes = st.session_state.get("mp_rendered_zip")
        if not zip_bytes:
            import zipfile
            zip_buffer = io.BytesIO()
            with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as archive:
                for _, name, image in norm_rendered:
                    if isinstance(image, (bytes, bytearray)):
                        raw_png = bytes(image)
                    else:
                        png = io.BytesIO()
                        image.save(png, format="PNG", compress_level=6)
                        raw_png = png.getvalue()
                    archive.writestr(re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") + ".png", raw_png)
            zip_bytes = zip_buffer.getvalue()
            st.session_state["mp_rendered_zip"] = zip_bytes
        st.download_button("⬇️ Download complete 6-graphic ZIP", data=zip_bytes, file_name="preet-sports-match-preview-graphics.zip", mime="application/zip", use_container_width=True)

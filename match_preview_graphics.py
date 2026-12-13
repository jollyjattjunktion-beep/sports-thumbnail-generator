# PREET SPORTS — Match Preview Graphics
# Additive module for the existing Streamlit thumbnail studio.
# Sources: CREX + Cricbuzz pages. Parsed values remain editable and are marked as
# extracted only when found in page text; the module never fills missing stats with guesses.

from __future__ import annotations

import io
import json
import re
from datetime import datetime
from urllib.parse import urlparse

import requests
import streamlit as st
from bs4 import BeautifulSoup
from PIL import Image, ImageDraw, ImageFont

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9",
}
TIMEOUT = (8, 22)


def _clean(value: str) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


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
    # ICC player cards commonly expose a player name in alt/title and a portrait URL.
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
    # Do not parse generic ICC navigation, labels or arbitrary names as an XI.
    return {"players": players, "text": text[:30000],
            "has_lineup": bool(players), "note": "" if players else
            "ICC HTML contains a client-rendered match widget placeholder, not the scorecard XI. The page URL alone did not expose player rows or portraits in its static HTML."}


def parse_cricbuzz_squads(html: str, page_url: str = "") -> dict:
    """Parse Cricbuzz squads by walking explicit IND/SL section markers in DOM order."""
    from urllib.parse import urljoin

    soup = BeautifulSoup(html, "html.parser")
    players, seen = [], set()

    def marker_team(node):
        raw = _clean(node.get_text(" ", strip=True)).lower()
        # Only exact short section labels count. Searching inside arbitrary DIV
        # text caused every player card under a broad Sri Lanka container to be
        # labelled Sri Lanka. Remove counters and common heading suffixes first.
        label = re.sub(r"\\s*\\(\\d+\\)\\s*$", "", raw)
        label = re.sub(r"\\s+(?:squad|players|team)\\s*$", "", label)
        label = re.sub(r"[^a-z ]+", " ", label)
        label = re.sub(r"\\s+", " ", label).strip()
        if label in {"ind", "india"}:
            return "India"
        if label in {"sl", "sri lanka"}:
            return "Sri Lanka"
        return ""

    def image_for(anchor):
        node = anchor
        for _ in range(8):
            if node is None:
                break
            img = node.find("img") if hasattr(node, "find") else None
            if img:
                src = (img.get("data-src") or img.get("data-lazy-src") or
                       img.get("data-original") or img.get("src") or img.get("srcset") or "")
                if src:
                    src = src.split(",")[0].strip().split(" ")[0]
                    if src.startswith("//"):
                        src = "https:" + src
                    return urljoin(page_url, src)
            node = node.parent
        return ""

    current_team = ""
    team_markers = []
    # Process labels and player links in their actual document order. Record the
    # actual markers seen so a bad source layout is diagnosable from the UI.
    for node in soup.find_all(["h1", "h2", "h3", "h4", "h5", "h6", "div", "section", "span", "a"]):
        if node.name != "a":
            # Ignore generic containers; only headings or short leaf-like labels
            # can switch the active team section.
            if node.name in {"div", "section", "span"} and len(_clean(node.get_text(" ", strip=True))) > 35:
                continue
            team = marker_team(node)
            if team:
                current_team = team
                team_markers.append({"team": team, "tag": node.name,
                                     "class": " ".join(node.get("class", []))[:100],
                                     "text": _clean(node.get_text(" ", strip=True))[:80]})
            continue

        href = node.get("href", "")
        if not re.search(r"/(?:profiles|players)/", href, re.I):
            continue
        label = _clean(node.get_text(" ", strip=True))
        # Some player cards put the role next to the name; strip role labels only.
        name = re.sub(r"\s+(?:WK[- ]?Batter|Batter|Bowler|Batting Allrounder|Bowling Allrounder)$", "", label, flags=re.I)
        name = re.sub(r"\s*\([^)]*\)\s*$", "", name).strip()
        if not name or len(name) > 55 or name.lower() in {"squad", "support staff", "players"}:
            continue
        key = (current_team, name.casefold())
        if key in seen:
            continue
        seen.add(key)
        players.append({
            "name": name, "team": current_team or "Unassigned",
            "image": image_for(node), "profile_url": urljoin(page_url, href),
            "status": "Cricbuzz squad page"
        })

    # Attach lazy-loaded portraits by alt/title, including data-srcset variants.
    for img in soup.find_all("img"):
        name = _clean(img.get("alt") or img.get("title") or "")
        src = (img.get("src") or img.get("data-src") or img.get("data-lazy-src")
               or img.get("data-original") or img.get("srcset") or "")
        if not name or not src:
            continue
        src = src.split(",")[0].strip().split(" ")[0]
        full_src = urljoin(page_url, src)
        match = next((p for p in players if p["name"].casefold() == name.casefold()), None)
        if match and not match.get("image"):
            match["image"] = full_src

    india = [p for p in players if p["team"] == "India"]
    sri_lanka = [p for p in players if p["team"] == "Sri Lanka"]
    unassigned = [p for p in players if p["team"] == "Unassigned"]
    return {
        "players": players, "india": india, "sri_lanka": sri_lanka,
        "unassigned": unassigned,
        "team_markers": team_markers[:30],
        "player_samples": [{"name": p["name"], "team": p["team"],
                            "has_image": bool(p.get("image")),
                            "profile_url": p.get("profile_url", "")}
                           for p in players[:20]],
        "image_count": sum(bool(p.get("image")) for p in players),
        "has_squads": bool(india and sri_lanka),
        "note": "" if india and sri_lanka else
            f"Cricbuzz HTML fetched, but only {len(india)} India and {len(sri_lanka)} Sri Lanka player profiles were confidently grouped ({len(unassigned)} unassigned). The app will not put a mixed list into either team box."
    }



def _crex_state_bundle(crex: dict) -> dict:
    state = crex.get("crex_state") or {}
    meta_rows = state.get("https://stats.crickapi.com/live/getMatchMetaData") or []
    meta = meta_rows[0] if meta_rows else {}
    sv = state.get("https://api.goscorer.com/api/v3/getSV3") or {}
    iv = state.get("https://api.goscorer.com/api/v3/getIV4?key=" + str((state.get("match-10MF") or {}).get("fkey", ""))) or {}
    # Mapping endpoint carries team/player/venue/series names keyed by CREX IDs.
    mapping = state.get("https://oc.crickapi.com/mapping/getHomeMapDatamatchinfo") or {}
    names = {str(x.get("f_key")): x.get("n") for x in mapping.get("p", []) if isinstance(x, dict)}
    team_map = {str(x.get("f_key")): x for x in mapping.get("t", []) if isinstance(x, dict)}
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
        # Team membership can be inferred only when player key occurs in the CREX
        # match player-comparison string; that list is a squad pool, not a confirmed XI.
        player_rows.append({"name": player_name, "crex_id": key, "image": "",
                            "team": "", "status": "CREX squad pool; XI not confirmed"})
    recent_form = ""  # CREX tf is a compact combined form code; do not mislabel it as one team's recent results.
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
    # Preserve section boundaries rather than flattening every label into one string.
    lines = [_clean(x) for x in soup.stripped_strings]
    lines = [x for x in lines if x]
    text = "\n".join(lines)
    title = _clean(crex.get("title", ""))
    header = title + " " + " ".join(lines[:35])

    # Prefer the stable CREX URL slug (e.g. ind-vs-sl) over a greedy title regex.
    slug = urlparse(crex.get("url", "")).path.lower().split("/")
    match_slug = next((part for part in slug if "-vs-" in part), "")
    code_pair = re.search(r"(?:^|/)([a-z]{2,4})-vs-([a-z]{2,4})(?:-|$)", match_slug)
    aliases = {
        "ind": "India", "in": "India", "sl": "Sri Lanka", "sri": "Sri Lanka",
        "aus": "Australia", "eng": "England", "pak": "Pakistan", "ban": "Bangladesh",
        "sa": "South Africa", "nz": "New Zealand", "wi": "West Indies",
        "afg": "Afghanistan", "zim": "Zimbabwe", "ire": "Ireland", "ned": "Netherlands"
    }
    team_a = aliases.get(code_pair.group(1), "") if code_pair else ""
    team_b = aliases.get(code_pair.group(2), "") if code_pair else ""
    # Fallback to short uppercase match codes printed in CREX HTML.
    if not team_a or not team_b:
        m = re.search(r"#\\s*([A-Z]{2,4})\\s+vs\\s+([A-Z]{2,4}),", text)
        if m:
            team_a = team_a or aliases.get(m.group(1).lower(), m.group(1))
            team_b = team_b or aliases.get(m.group(2).lower(), m.group(2))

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
    form_b = ""
    # Team form appears under '& Team Form (Last 5 matches)' with W/L markers.
    form_section = re.search(r"& Team Form\s*\(Last 5 matches\)(.*?)(?:vs Head to Head)", text, re.I | re.S)
    if form_section:
        section = form_section.group(1)
        chunks = re.split(r"(?m)^([^\n]+)$", section)
        # Extract compact consecutive W/L tokens and assign by order to the two teams.
        forms = re.findall(r"(?<![A-Za-z])([WL](?:\s+[WL]){4})(?![A-Za-z])", section)
        if len(forms) >= 1: form_a = _clean(forms[0]).replace(" ", ", ")
        if len(forms) >= 2: form_b = _clean(forms[1]).replace(" ", ", ")

    avg_1st = after("average first innings", r"Avg 1st Inns\s*\n([0-9]+)")
    avg_2nd = after("average second innings", r"Avg 2st Inns\s*\n([0-9]+)")
    win_bat = after("bat first", r"Win Bat first\s*([0-9]+%)")
    win_bowl = after("bowl first", r"Win Bowl first\s*([0-9]+%)")
    venue_matches = after("venue matches", r"Venue Stats\s*\n([0-9]+)\s*\nMatches")
    toss_note = "Bat first " + win_bat + " • Bowl first " + win_bowl if win_bat or win_bowl else ""
    return {
        "team_a": team_a or "TEAM A", "team_b": team_b or "TEAM B",
        "competition": after("series", r"([^\n]+tour of[^\n]+20\d{2})"),
        "date_venue": date_venue, "ground": ground,
        "h2h_score": h2h, "h2h_label": h2h_label.upper() if h2h_label else "CREX H2H",
        "h2h_note": (f"CREX sample: {venue_matches} venue matches" if venue_matches else ""),
        "form_a": form_a, "form_b": form_b, "avg_score": avg_1st,
        "toss_note": toss_note, "pace_wkts": "", "spin_wkts": "",
        "pitch_note": (f"Average 2nd innings: {avg_2nd}" if avg_2nd else ""),
        "venue_stats": {
            "venue": ground, "matches": venue_matches,
            "average_1st_innings": avg_1st, "average_2nd_innings": avg_2nd,
            "win_bat_first": win_bat, "win_bowl_first": win_bowl,
            "source": "CREX match HTML"
        },
        "crex_extracted_fields": {
            "venue_matches": venue_matches, "average_1st_innings": avg_1st,
            "average_2nd_innings": avg_2nd, "win_bat_first": win_bat,
            "win_bowl_first": win_bowl
        }
    }


def parse_source_bundle(crex: dict, icc: dict) -> dict:
    extracted = _crex_state_bundle(crex) if crex.get("ok") else {}
    visible = _crex_visible_bundle(crex) if crex.get("ok") else {}
    # Visible CREX page sections are authoritative for the fields explicitly printed
    # on the page; embedded API payload remains a fallback for additional stats.
    for key, value in visible.items():
        if value not in (None, "", [], {}):
            extracted[key] = value
    icc_data = icc.get("icc_players") or {}
    icc_players = icc_data.get("players") or []
    cb_data = icc.get("cricbuzz_squads") or {}
    india_players = cb_data.get("india") or []
    sl_players = cb_data.get("sri_lanka") or []
    # Resolve display names from the CREX URL even if CREX embedded state has no team fields.
    match_slug = next((part for part in urlparse(crex.get("url", "")).path.lower().split("/") if "-vs-" in part), "")
    pair = re.search(r"([a-z]{2,4})-vs-([a-z]{2,4})", match_slug)
    aliases = {"ind":"India","in":"India","sl":"Sri Lanka","sri":"Sri Lanka","aus":"Australia",
               "eng":"England","pak":"Pakistan","ban":"Bangladesh","sa":"South Africa",
               "nz":"New Zealand","wi":"West Indies","afg":"Afghanistan","zim":"Zimbabwe",
               "ire":"Ireland","ned":"Netherlands"}
    if pair:
        extracted["team_a"] = aliases.get(pair.group(1), extracted.get("team_a") or "TEAM A")
        extracted["team_b"] = aliases.get(pair.group(2), extracted.get("team_b") or "TEAM B")
    # Preserve independently verified groups even if one side is missing; never
    # dump all extracted links into a single team's box.
    if extracted.get("team_a") == "Sri Lanka":
        extracted["players_a"] = [p["name"] for p in sl_players]
        extracted["players_b"] = [p["name"] for p in india_players]
    else:
        extracted["players_a"] = [p["name"] for p in india_players]
        extracted["players_b"] = [p["name"] for p in sl_players]
    return {
        **extracted,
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

def _font(size: int, bold: bool = False):
    paths = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf",
    ]
    for path in paths:
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            pass
    return ImageFont.load_default()


def _fit_text(draw, text, max_width, start_size, bold=False, min_size=18):
    size = start_size
    while size > min_size:
        font = _font(size, bold)
        if draw.textbbox((0, 0), text, font=font)[2] <= max_width:
            return font
        size -= 2
    return _font(min_size, bold)


def render_card(kind: str, data: dict, width: int = 1920, height: int = 1080) -> Image.Image:
    """Render one branded 16:9 frame. Colours/layout intentionally differ by panel."""
    palettes = {
        "intro": ((9, 16, 37), (20, 92, 150), (255, 190, 64)),
        "team_a": ((45, 10, 20), (170, 34, 42), (255, 218, 150)),
        "team_b": ((8, 28, 55), (22, 92, 145), (160, 225, 255)),
        "h2h": ((14, 24, 55), (35, 75, 145), (255, 218, 120)),
        "venue": ((10, 42, 45), (25, 125, 105), (235, 230, 170)),
        "dream11": ((8, 40, 28), (20, 120, 72), (255, 213, 80)),
    }
    bg, accent, gold = palettes[kind]
    image = Image.new("RGB", (width, height), bg)
    draw = ImageDraw.Draw(image)
    # Broad diagonal ambient panels + restrained broadcast frame.
    draw.polygon([(0, 0), (width * .56, 0), (width * .38, height), (0, height)], fill=accent)
    draw.rectangle((26, 26, width - 26, height - 26), outline=gold, width=5)
    draw.text((70, 45), "PREET SPORTS  •  MATCH PREVIEW", font=_font(28, True), fill=(255, 255, 255))
    title_map = {
        "intro": "MATCH PREVIEW", "team_a": f"{data['team_a']}  PROBABLE PLAYING XI",
        "team_b": f"{data['team_b']}  PROBABLE PLAYING XI", "h2h": "HEAD TO HEAD  •  RECENT FORM",
        "venue": "PITCH REPORT  •  VENUE STATS", "dream11": "DREAM11 FANTASY PREDICTION",
    }
    title = title_map[kind].upper()
    title_font = _fit_text(draw, title, width - 150, 66, True, 32)
    box = draw.textbbox((0, 0), title, font=title_font)
    draw.text(((width - (box[2]-box[0]))/2, 142), title, font=title_font, fill=gold, stroke_width=2, stroke_fill=(10, 10, 15))
    team_a, team_b = data["team_a"], data["team_b"]
    if kind == "intro":
        y = 400
        for name, x in ((team_a, 180), (team_b, width - 180)):
            f = _fit_text(draw, name.upper(), 600, 76, True)
            b = draw.textbbox((0, 0), name.upper(), font=f)
            draw.text((x - (b[2]-b[0])/2, y), name.upper(), font=f, fill="white")
        draw.text((width/2 - 58, 390), "VS", font=_font(90, True), fill=gold)
        draw.text((width/2 - 250, 590), _clean(data.get("competition", "TOURNAMENT / SERIES")), font=_font(35, True), fill="white")
        draw.text((width/2 - 330, 665), _clean(data.get("date_venue", "DATE  •  VENUE")), font=_font(32), fill=gold)
        draw.text((width/2 - 235, 850), "MATCH ANALYSIS  |  PRE-MATCH", font=_font(29, True), fill="white")
    elif kind in ("team_a", "team_b", "dream11"):
        players = data.get("players_a" if kind == "team_a" else "players_b" if kind == "team_b" else "dream11_players", [])
        if isinstance(players, str): players = [x.strip() for x in players.splitlines() if x.strip()]
        if not players: players = ["Player details not available — edit roster"]
        columns = 4 if kind != "dream11" else 3
        cell_w = (width - 180) // columns
        for i, player in enumerate(players[:15 if kind == "dream11" else 18]):
            row, col = divmod(i, columns)
            x = 90 + col * cell_w
            y = 280 + row * 175
            draw.rounded_rectangle((x, y, x + cell_w - 24, y + 135), radius=18, fill=(12, 19, 30), outline=gold, width=3)
            player = _clean(player)[:34]
            f = _fit_text(draw, player, cell_w - 55, 32, True, 18)
            bb = draw.textbbox((0, 0), player, font=f)
            draw.text((x + (cell_w - 24 - (bb[2]-bb[0]))/2, y + 48), player, font=f, fill="white")
        draw.text((90, 980), "PLAYER NAMES / ROLES ARE EDITABLE BEFORE EXPORT", font=_font(22, True), fill=gold)
    elif kind == "h2h":
        draw.text((width/2 - 310, 320), _clean(data.get("h2h_label", "LAST 10 MEETINGS")), font=_font(38, True), fill="white")
        score = _clean(data.get("h2h_score", "—  :  —"))
        sf = _font(150, True); sb = draw.textbbox((0,0), score, font=sf)
        draw.text(((width-(sb[2]-sb[0]))/2, 405), score, font=sf, fill=gold)
        draw.text((160, 700), f"{team_a}:  {_clean(data.get('form_a','Not supplied'))}", font=_font(38, True), fill="white")
        draw.text((width/2 + 40, 700), f"{team_b}:  {_clean(data.get('form_b','Not supplied'))}", font=_font(38, True), fill="white")
        draw.text((160, 825), _clean(data.get("h2h_note", "Head-to-head data not verified")), font=_font(28), fill=gold)
    elif kind == "venue":
        entries = [
            ("GROUND", data.get("ground", "Not supplied")), ("AVG 1ST INNINGS", data.get("avg_score", "Not supplied")),
            ("PACE WICKETS", data.get("pace_wkts", "Not supplied")), ("SPIN WICKETS", data.get("spin_wkts", "Not supplied")),
            ("TOSS / CHASE", data.get("toss_note", "Not supplied")), ("PITCH", data.get("pitch_note", "Not supplied")),
        ]
        for i, (label, value) in enumerate(entries):
            col, row = i % 2, i // 2
            x, y = 100 + col * 860, 290 + row * 205
            draw.rounded_rectangle((x, y, x+760, y+155), radius=18, fill=(9, 29, 34), outline=gold, width=3)
            draw.text((x+28, y+20), label, font=_font(27, True), fill=gold)
            value = _clean(value)[:65]
            draw.text((x+28, y+76), value, font=_fit_text(draw, value, 700, 34, True, 20), fill="white")
    # Footer source stamp is honest and makes missing verification visible.
    source_flag = _clean(data.get("source_flag", "SOURCE CHECK REQUIRED"))
    draw.rectangle((26, height-83, width-26, height-26), fill=(5, 9, 18))
    draw.text((55, height-69), source_flag[:110], font=_font(22, True), fill=gold)
    return image


def show_match_preview_module():
    st.header("🎬 Match Preview Graphics Studio")
    st.caption("CREX match HTML + Cricbuzz squad page (player names and portraits) · six editable 16:9 graphics")
    with st.expander("1. Match data sources", expanded=True):
        c1, c2 = st.columns(2)
        crex_url = c1.text_input("CREX match URL", placeholder="https://crex.com/cricket-live-score/...")
        icc_url = c2.text_input("Cricbuzz squads URL (player names + portraits)", placeholder="https://www.cricbuzz.com/cricket-match-squads/...")
        if st.button("Fetch match sources", type="primary", use_container_width=True):
            with st.spinner("Fetching match pages..."):
                crex = fetch_match_source(crex_url) if crex_url.strip() else {"ok": False, "error": "CREX URL not entered"}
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
                                      ("avg_score","mp_avg_score"),("pace_wkts","mp_pace_wkts"),
                                      ("spin_wkts","mp_spin_wkts"),("toss_note","mp_toss_note"),("pitch_note","mp_pitch_note"),("competition","mp_competition"),
                                      ("date_venue","mp_date_venue")):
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
    team_a = a.text_input("Team A", value=st.session_state.get("mp_team_a", "TEAM A"), key="mp_team_a_edit")
    team_b = b.text_input("Team B", value=st.session_state.get("mp_team_b", "TEAM B"), key="mp_team_b_edit")
    c, d = st.columns(2)
    competition = c.text_input("Tournament / series", value=st.session_state.get("mp_competition", ""))
    date_venue = d.text_input("Match date • time • venue", value=st.session_state.get("mp_date_venue", ""))
    with st.expander("3. Probable playing XIs — editable", expanded=True):
        p1, p2 = st.columns(2)
        players_a = p1.text_area(f"{team_a} players (one per line)", key="mp_players_a_edit", height=250, placeholder="Player 1\nPlayer 2\n...")
        players_b = p2.text_area(f"{team_b} players (one per line)", key="mp_players_b_edit", height=250, placeholder="Player 1\nPlayer 2\n...")
        st.caption("Cricbuzz squad names are imported automatically. A squad is not a confirmed playing XI; verify the final 11 at toss.")
    with st.expander("4. Head-to-head & recent form", expanded=True):
        x1, x2, x3 = st.columns(3)
        h2h_score = x1.text_input("H2H score", value=st.session_state.get("mp_h2h_score", ""), placeholder="3 - 7")
        form_a = x2.text_input(f"{team_a} recent form", value=st.session_state.get("mp_form_a", ""), placeholder="L, L, L, W, W")
        form_b = x3.text_input(f"{team_b} recent form", value=st.session_state.get("mp_form_b", ""), placeholder="W, L, W, L, W")
        h2h_label = st.text_input("H2H sample label", value=st.session_state.get("mp_h2h_label", "LAST 10 MATCHES"))
        h2h_note = st.text_input("Additional H2H note", value=st.session_state.get("mp_h2h_note", ""))
    with st.expander("5. Pitch report & venue stats", expanded=True):
        v1, v2, v3 = st.columns(3)
        ground = v1.text_input("Ground", value=st.session_state.get("mp_ground", ""))
        avg_score = v2.text_input("Average 1st innings", value=st.session_state.get("mp_avg_score", ""))
        toss_note = v3.text_input("Toss / chase trend", value=st.session_state.get("mp_toss_note", ""))
        v4, v5, v6 = st.columns(3)
        pace_wkts = v4.text_input("CREX bowling split (f)", value=st.session_state.get("mp_pace_wkts", ""))
        spin_wkts = v5.text_input("CREX bowling split (s)", value=st.session_state.get("mp_spin_wkts", ""))
        pitch_note = v6.text_input("Pitch report", value=st.session_state.get("mp_pitch_note", ""))
    with st.expander("6. Dream11 prediction", expanded=True):
        dream11_players = st.text_area("Predicted XI (one player per line; add (C) / (VC) in text)", height=220, placeholder="WK — Player 1\nBAT — Player 2\nAR — Player 3 (C)\nBOWL — Player 4 (VC)")
        prediction_note = st.text_input("Selection / captaincy note", value="")
    bundle_text = bundle.get("raw_excerpt", "")
    cb_players = bundle.get("cricbuzz_players", [])
    if bundle.get("cricbuzz_players"):
        cb_data = st.session_state.get("mp_icc", {}).get("cricbuzz_squads", {})
        st.info(f"Cricbuzz extraction: India {len(cb_data.get('india', []))} • Sri Lanka {len(cb_data.get('sri_lanka', []))} • Unassigned {len(cb_data.get('unassigned', []))} • Portrait URLs {cb_data.get('image_count', 0)}")
        for group_label, group_players in (("India", cb_data.get("india", [])),
                                           ("Sri Lanka", cb_data.get("sri_lanka", [])),
                                           ("Unassigned — needs source verification", cb_data.get("unassigned", []))):
            if not group_players:
                continue
            st.markdown(f"**{group_label} player portraits**")
            portrait_cols = st.columns(5)
            for idx, player in enumerate(group_players):
                with portrait_cols[idx % 5]:
                    if player.get("image"):
                        st.image(player["image"], width=76)
                    else:
                        st.caption("Portrait unavailable")
                    st.caption(player.get("name", ""))
    else:
        st.warning("Cricbuzz squad extraction: " + (bundle.get("cricbuzz_note") or "No player profiles were extracted. A green source-fetch status only confirms the page loaded, not that player names were parsed."))
    if st.session_state.get("mp_icc", {}).get("ok"):
        cb_debug = (st.session_state["mp_icc"].get("cricbuzz_squads") or {})
        with st.expander("Cricbuzz extraction diagnostics (share this if still blank)"):
            st.write({"India": len(cb_debug.get("india", [])),
                      "Sri Lanka": len(cb_debug.get("sri_lanka", [])),
                      "Unassigned": len(cb_debug.get("unassigned", [])),
                      "Portrait URLs found": cb_debug.get("image_count", 0)})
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
        "players_a": players_a, "players_b": players_b, "h2h_score": h2h_score,
        "form_a": form_a, "form_b": form_b, "h2h_label": h2h_label, "h2h_note": h2h_note,
        "ground": ground, "avg_score": avg_score, "toss_note": toss_note,
        "pace_wkts": pace_wkts, "spin_wkts": spin_wkts, "pitch_note": pitch_note,
        "dream11_players": dream11_players, "prediction_note": prediction_note,
        "source_flag": f"CREX + ICC HTML FETCHED: {bundle.get('sources_ok',0)}/2  |  VERIFY XI / VENUE DATA BEFORE PUBLISHING",
    }
    st.divider()
    st.subheader("7. Generate the six-slide graphics")
    kinds = ["intro", "team_a", "team_b", "h2h", "venue", "dream11"]
    names = ["01 Match intro", "02 Team A probable XI", "03 Team B probable XI", "04 Head-to-head", "05 Pitch & venue", "06 Dream11 prediction"]
    if st.button("✨ Render all 6 graphics", type="primary", use_container_width=True):
        with st.spinner("Rendering 1920 × 1080 PNG graphics..."):
            rendered = [(name, render_card(kind, data)) for kind, name in zip(kinds, names)]
            st.session_state["mp_rendered"] = rendered
    for name, image in st.session_state.get("mp_rendered", []):
        with st.expander(name, expanded=True):
            st.image(image, use_container_width=True)
            buf = io.BytesIO(); image.save(buf, format="PNG", optimize=True)
            st.download_button(f"Download {name} PNG", data=buf.getvalue(), file_name=re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") + ".png", mime="image/png", use_container_width=True, key="dl_" + name)
    if st.session_state.get("mp_rendered"):
        import zipfile
        zip_buffer = io.BytesIO()
        with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            for name, image in st.session_state["mp_rendered"]:
                png = io.BytesIO(); image.save(png, format="PNG", optimize=True)
                archive.writestr(re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") + ".png", png.getvalue())
        st.download_button("⬇️ Download complete 6-graphic ZIP", data=zip_buffer.getvalue(), file_name="preet-sports-match-preview-graphics.zip", mime="application/zip", type="primary", use_container_width=True)

#!/usr/bin/env python3
"""Fetch CricketData currentMatches, pick a preferred match, write flat live.json."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / "config" / "preferences.json"
OUT_PATH = ROOT / "docs" / "live.json"
STATE_PATH = ROOT / "docs" / "state.json"
ENV_PATH = ROOT / ".env"
API_BASE = "https://api.cricapi.com/v1"
PAGE_SIZE = 25
USER_AGENT = "metrov-cricket-tile/1.0 (+github-actions)"

# CricketData Lifetime Free = 100 hits/day.
# Strategy for 15-minute score updates inside that budget:
#   - Cheap refresh: match_info(id) ≈ 1 hit  → most runs
#   - Discovery:     currentMatches pages ≈ 1 hit each → rare
# Selection: LIVE by preference first; if none, COMPLETED by preference (skip upcoming).
LIST_PAGE_HIT_COST = 1
INFO_HIT_COST = 1
HIT_RESERVE = 5
DISCOVERY_MIN_INTERVAL_SEC = 3 * 60 * 60  # re-scan for a better/live match


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None


def load_dotenv() -> None:
    if not ENV_PATH.exists():
        return
    for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip("'").strip('"')
        if key and key not in os.environ:
            os.environ[key] = value


def load_config() -> dict:
    with CONFIG_PATH.open(encoding="utf-8") as f:
        return json.load(f)


def load_previous_live() -> dict:
    if not OUT_PATH.exists():
        return {}
    try:
        return json.loads(OUT_PATH.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}


def load_state() -> dict:
    if not STATE_PATH.exists():
        return {}
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}


def save_state(state: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def can_afford(info: dict, cost: int) -> bool:
    remaining = hits_remaining(info)
    if remaining is None:
        return True
    return remaining >= cost + HIT_RESERVE


def hits_remaining(info: dict) -> int | None:
    limit = info.get("hitsLimit")
    today = info.get("hitsToday")
    if limit is None or today is None:
        return None
    try:
        return int(limit) - int(today)
    except (TypeError, ValueError):
        return None


def http_get_json(url: str, timeout: int = 45) -> dict:
    """GET JSON via urllib, with curl fallback for broken local SSL stores."""
    try:
        req = urllib.request.Request(
            url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"}
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        return json.loads(raw)
    except Exception:
        import subprocess

        completed = subprocess.run(
            [
                "curl",
                "-fsS",
                "-A",
                USER_AGENT,
                "-H",
                "Accept: application/json",
                "--max-time",
                str(timeout),
                url,
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        return json.loads(completed.stdout)


def fetch_all_matches(api_key: str) -> tuple[list[dict], dict]:
    matches: list[dict] = []
    info: dict = {}
    offset = 0
    seen_ids: set[str] = set()

    while True:
        remaining = hits_remaining(info)
        if remaining is not None and remaining <= HIT_RESERVE:
            break

        qs = urllib.parse.urlencode({"apikey": api_key, "offset": offset})
        url = f"{API_BASE}/currentMatches?{qs}"
        payload = http_get_json(url)
        if payload.get("status") != "success":
            raise RuntimeError(f"API failure at offset={offset}: {payload}")

        info = payload.get("info") or info
        page = payload.get("data") or []
        if not page:
            break

        for match in page:
            mid = str(match.get("id") or "")
            if mid and mid in seen_ids:
                continue
            if mid:
                seen_ids.add(mid)
            matches.append(match)

        total = int(info.get("totalRows") or 0)
        offset += PAGE_SIZE
        if offset >= total or len(page) < PAGE_SIZE:
            break
        if offset > 200:
            break

    return matches, info


def fetch_match_info(api_key: str, match_id: str) -> tuple[dict | None, dict]:
    qs = urllib.parse.urlencode({"apikey": api_key, "id": match_id, "offset": 0})
    url = f"{API_BASE}/match_info?{qs}"
    payload = http_get_json(url)
    info = payload.get("info") or {}
    if payload.get("status") != "success":
        return None, info
    data = payload.get("data")
    return (data if isinstance(data, dict) else None), info


def needs_discovery(state: dict, previous: dict) -> bool:
    pinned = str(state.get("pinned_match_id") or previous.get("match_id") or "")
    if not pinned:
        return True
    if previous.get("status") in {"COMPLETED", "NONE", "UNKNOWN"}:
        return True
    if previous.get("matchEnded") is True:
        return True
    last = parse_iso(str(state.get("last_discovery") or ""))
    now = datetime.now(timezone.utc)
    return last is None or (now - last).total_seconds() >= DISCOVERY_MIN_INTERVAL_SEC


def norm(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def team_blob(match: dict) -> str:
    parts: list[str] = []
    for t in match.get("teams") or []:
        parts.append(str(t))
    for t in match.get("teamInfo") or []:
        if isinstance(t, dict):
            parts.append(str(t.get("name") or ""))
            parts.append(str(t.get("shortname") or ""))
    parts.append(str(match.get("name") or ""))
    return norm(" | ".join(parts))


def series_blob(match: dict) -> str:
    return norm(str(match.get("name") or ""))


def contains_any(haystack: str, needles: list[str]) -> bool:
    return any(norm(n) in haystack for n in needles if n)


def is_india_senior_men(blob: str) -> bool:
    if "india a" in blob or "india women" in blob or "india womens" in blob:
        return False
    if "india u19" in blob or "india under-19" in blob or "india under 19" in blob:
        return False
    if re.search(r"\bind[- ]?w\b", blob):
        return False
    # Men's senior: plain India / IND, not clearly a youth/women/A side.
    if re.search(r"\bindia\b", blob) or re.search(r"\bind\b", blob):
        # Exclude common non-senior phrases already handled; also IND-W style.
        if "women" in blob or "u19" in blob or "under-19" in blob or " under 19" in blob:
            return False
        if re.search(r"\bindia a\b", blob) or re.search(r"\bind[- ]?a\b", blob):
            return False
        return True
    return False


def is_india_others(blob: str) -> bool:
    markers = [
        "india a",
        "india women",
        "india womens",
        "india women's",
        "india u19",
        "india under-19",
        "india under 19",
        "ind-a",
        "ind a",
        "ind-w",
        "ind w",
    ]
    return contains_any(blob, markers) or (
        "india" in blob and ("women" in blob or "u19" in blob or " under-19" in blob)
    )


def is_mumbai_indians(blob: str) -> bool:
    return "mumbai indians" in blob or re.search(r"\bmi\b", blob) is not None


def is_other_ipl(blob: str, cfg: dict) -> bool:
    if "ipl" in blob or "indian premier league" in blob:
        return True
    if contains_any(blob, cfg.get("ipl_teams") or []):
        return True
    # Alias match only when IPL context is plausible to avoid DC/RR false positives.
    if "premier league" in blob or "ipl" in blob:
        return contains_any(blob, cfg.get("ipl_aliases") or [])
    return contains_any(blob, [t for t in (cfg.get("ipl_teams") or []) if t != "Mumbai Indians"])


def is_wpl(blob: str, cfg: dict) -> bool:
    return contains_any(blob, cfg.get("wpl_markers") or [])


def is_indian_domestic(blob: str, cfg: dict) -> bool:
    return contains_any(blob, cfg.get("indian_domestic_markers") or [])


def is_nation(blob: str, nation: str) -> bool:
    n = norm(nation)
    return bool(re.search(rf"\b{re.escape(n)}\b", blob))


def is_womens_international(blob: str, cfg: dict) -> bool:
    if "women" not in blob and "womens" not in blob and "women's" not in blob:
        return False
    if is_wpl(blob, cfg) or is_indian_domestic(blob, cfg):
        return False
    return True


def is_associate_international(blob: str, cfg: dict) -> bool:
    full = [norm(x) for x in (cfg.get("full_member_nations") or [])]
    # Treat as associate if any non-full-member national side appears and it looks international.
    internationalish = any(
        x in blob
        for x in ["t20i", "odi", "test", "tour of", "tri-series", "world cup", "qualifier", "asia cup"]
    )
    if not internationalish and " vs " not in blob and " v " not in blob:
        # still allow if name looks like nation vs nation from team list
        pass

    # Heuristic: match involves known associate names commonly in CricAPI.
    associates = [
        "nepal",
        "uae",
        "united arab emirates",
        "oman",
        "namibia",
        "scotland",
        "netherlands",
        "usa",
        "united states",
        "canada",
        "thailand",
        "uganda",
        "kenya",
        "hong kong",
        "singapore",
        "malaysia",
        "papua new guinea",
        "png",
        "jersey",
        "guernsey",
        "italy",
        "germany",
        "philippines",
        "kuwait",
        "bahrain",
        "qatar",
        "saudi",
        "uzbekistan",
        "bhutan",
        "maldives",
    ]
    has_associate = contains_any(blob, associates)
    has_full = any(n in blob for n in full)
    return has_associate and (internationalish or not is_indian_domestic(blob, cfg))


def classify_rank(match: dict, cfg: dict) -> tuple[int, str]:
    blob = team_blob(match) + " " + series_blob(match)

    if is_india_senior_men(blob) and not is_india_others(blob):
        return 1, "india"
    if is_mumbai_indians(blob) and not is_wpl(blob, cfg):
        return 2, "mumbai_indians"
    if is_india_others(blob):
        return 3, "india_others"
    if is_other_ipl(blob, cfg) and not is_mumbai_indians(blob) and not is_wpl(blob, cfg):
        return 4, "other_ipl"
    if is_nation(blob, "australia") and "women" not in blob:
        return 5, "australia"
    if is_nation(blob, "england") and "women" not in blob:
        return 6, "england"
    if is_nation(blob, "south africa") and "women" not in blob:
        return 7, "south_africa"
    if is_wpl(blob, cfg):
        return 8, "wpl"
    if is_indian_domestic(blob, cfg):
        return 9, "indian_domestic"
    if is_associate_international(blob, cfg) and "women" not in blob:
        return 10, "associate_international"
    if is_womens_international(blob, cfg):
        return 11, "womens_international"
    return 99, "other"


def match_phase(match: dict) -> str:
    started = bool(match.get("matchStarted"))
    ended = bool(match.get("matchEnded"))
    if started and not ended:
        return "LIVE"
    if not started and not ended:
        return "UPCOMING"
    if started and ended:
        return "COMPLETED"
    return "UNKNOWN"


def abbreviate(name: str) -> str:
    name = (name or "").strip()
    if not name:
        return "-"
    # Prefer provider shortname-like tokens; otherwise initials of words.
    words = [w for w in re.split(r"[\s/]+", name) if w]
    if len(words) == 1:
        return words[0][:4].upper()
    ignore = {"of", "the", "and", "a", "an"}
    initials = "".join(w[0] for w in words if w.lower() not in ignore)
    return (initials or name[:4]).upper()[:5]


def short_name_for(match: dict, team_name: str) -> str:
    for info in match.get("teamInfo") or []:
        if not isinstance(info, dict):
            continue
        if norm(str(info.get("name") or "")) == norm(team_name):
            sn = info.get("shortname")
            if sn:
                return str(sn)
            break
    return abbreviate(team_name)


def full_name(match: dict, index: int) -> str:
    # Prefer teams[] order — teamInfo order is not always aligned.
    teams = match.get("teams") or []
    if index < len(teams) and teams[index]:
        return str(teams[index])
    info = match.get("teamInfo") or []
    if index < len(info) and isinstance(info[index], dict) and info[index].get("name"):
        return str(info[index]["name"])
    return f"Team {index + 1}"


def format_innings(score_obj: dict | None) -> tuple[str, str]:
    if not score_obj:
        return "-/-", "-"
    r = score_obj.get("r")
    w = score_obj.get("w")
    o = score_obj.get("o")
    score = f"{r}/{w}" if r is not None and w is not None else "-/-"
    overs = str(o) if o is not None else "-"
    return score, overs


def latest_score_for_team(match: dict, team_name: str) -> dict | None:
    scores = match.get("score") or []
    if not scores:
        return None
    tnorm = norm(team_name)
    hits = []
    for s in scores:
        inn = norm(str(s.get("inning") or ""))
        if tnorm and tnorm in inn:
            hits.append(s)
    if hits:
        return hits[-1]
    return None


def flatten(
    match: dict,
    preference_id: str,
    api_info: dict,
    others: list[str] | None = None,
) -> dict:
    phase = match_phase(match)
    t1 = full_name(match, 0)
    t2 = full_name(match, 1)
    s1_obj = latest_score_for_team(match, t1)
    s2_obj = latest_score_for_team(match, t2)
    # Only fall back by position when mapping failed and enough innings exist.
    scores = match.get("score") or []
    if s1_obj is None and s2_obj is None and scores:
        s1_obj = scores[0]
        if len(scores) >= 2:
            s2_obj = scores[1]

    score1, overs1 = format_innings(s1_obj)
    score2, overs2 = format_innings(s2_obj)
    others = others or ["-", "-", "-"]
    while len(others) < 3:
        others.append("-")

    title = f"{t1} vs {t2}"
    name = str(match.get("name") or title)

    return {
        "status": phase,
        "match": title,
        "detail": name,
        "format": str(match.get("matchType") or "").upper() or "-",
        "team1": short_name_for(match, t1),
        "team1_name": t1,
        "score1": score1,
        "overs1": overs1,
        "team2": short_name_for(match, t2),
        "team2_name": t2,
        "score2": score2,
        "overs2": overs2,
        "summary": str(match.get("status") or ""),
        "other1": others[0] or "-",
        "other2": others[1] or "-",
        "other3": others[2] or "-",
        "venue": str(match.get("venue") or ""),
        "preference": preference_id,
        "match_id": str(match.get("id") or ""),
        "updated": utc_now(),
        "matchEnded": bool(match.get("matchEnded")),
        "mode": api_info.get("_mode") or "unknown",
        "source": "cricapi",
        "hitsToday": api_info.get("hitsToday"),
        "hitsLimit": api_info.get("hitsLimit"),
        "totalRows": api_info.get("totalRows"),
    }


def empty_payload(reason: str, api_info: dict | None = None) -> dict:
    api_info = api_info or {}
    return {
        "status": "NONE",
        "match": "No match",
        "detail": reason,
        "format": "-",
        "team1": "-",
        "team1_name": "-",
        "score1": "-/-",
        "overs1": "-",
        "team2": "-",
        "team2_name": "-",
        "score2": "-/-",
        "overs2": "-",
        "summary": reason,
        "other1": "-",
        "other2": "-",
        "other3": "-",
        "venue": "",
        "preference": "none",
        "match_id": "",
        "updated": utc_now(),
        "matchEnded": False,
        "mode": api_info.get("_mode") or "empty",
        "source": "cricapi",
        "hitsToday": api_info.get("hitsToday"),
        "hitsLimit": api_info.get("hitsLimit"),
        "totalRows": api_info.get("totalRows"),
    }


def rank_displayable(matches: list[dict], cfg: dict) -> list[tuple[dict, str]]:
    """LIVE by preference first; if none, COMPLETED by preference (newest within a tier).

    Upcoming matches are skipped for tile display.
    """
    live: list[tuple[int, str, dict, str]] = []
    completed: list[tuple[int, str, dict, str]] = []
    for match in matches:
        phase = match_phase(match)
        pref_rank, pref_id = classify_rank(match, cfg)
        dt = str(match.get("dateTimeGMT") or match.get("date") or "")
        if phase == "LIVE":
            live.append((pref_rank, dt, match, pref_id))
        elif phase == "COMPLETED":
            completed.append((pref_rank, dt, match, pref_id))

    if live:
        live.sort(key=lambda x: (x[0], x[1]))
        return [(m, pid) for _, _, m, pid in live]

    # Preference ascending; within the same tier, newest completed first.
    completed.sort(key=lambda x: x[1], reverse=True)
    completed.sort(key=lambda x: x[0])
    return [(m, pid) for _, _, m, pid in completed]


def pick_match(matches: list[dict], cfg: dict) -> tuple[dict | None, str]:
    ranked = rank_displayable(matches, cfg)
    if not ranked:
        return None, "none"
    return ranked[0]


def compact_score_line(match: dict) -> str:
    """One-line score for secondary matches on the flip face."""
    phase = match_phase(match)
    t1 = full_name(match, 0)
    t2 = full_name(match, 1)
    s1 = short_name_for(match, t1)
    s2 = short_name_for(match, t2)
    s1_obj = latest_score_for_team(match, t1)
    s2_obj = latest_score_for_team(match, t2)
    scores = match.get("score") or []
    if s1_obj is None and s2_obj is None and scores:
        s1_obj = scores[0]
        if len(scores) >= 2:
            s2_obj = scores[1]
    score1, _ = format_innings(s1_obj)
    score2, _ = format_innings(s2_obj)
    if phase == "LIVE":
        return f"LIVE {s1} {score1} · {s2} {score2}"
    status = str(match.get("status") or "Done")
    short_status = status if len(status) <= 42 else status[:39] + "…"
    return f"{s1} vs {s2} — {short_status}"


def pick_other_matches(matches: list[dict], primary_id: str, cfg: dict, limit: int = 3) -> list[str]:
    """Other live matches first (by preference), then completed (by preference)."""
    live: list[tuple[int, str, dict]] = []
    completed: list[tuple[int, str, dict]] = []
    for match in matches:
        mid = str(match.get("id") or "")
        if mid and mid == primary_id:
            continue
        phase = match_phase(match)
        pref_rank, _ = classify_rank(match, cfg)
        dt = str(match.get("dateTimeGMT") or match.get("date") or "")
        if phase == "LIVE":
            live.append((pref_rank, dt, match))
        elif phase == "COMPLETED":
            completed.append((pref_rank, dt, match))

    live.sort(key=lambda x: (x[0], x[1]))
    completed.sort(key=lambda x: x[1], reverse=True)
    completed.sort(key=lambda x: x[0])

    lines: list[str] = []
    for _, _, match in live + completed:
        lines.append(compact_score_line(match))
        if len(lines) >= limit:
            break
    while len(lines) < limit:
        lines.append("-")
    return lines


def write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def main() -> int:
    load_dotenv()
    api_key = os.environ.get("CRICAPI_KEY", "").strip()
    if not api_key:
        print("CRICAPI_KEY env var is required (or set it in .env)", file=sys.stderr)
        return 2

    cfg = load_config()
    previous = load_previous_live()
    state = load_state()
    info: dict = {
        "hitsToday": previous.get("hitsToday"),
        "hitsLimit": previous.get("hitsLimit") or 100,
    }
    chosen: dict | None = None
    matches: list[dict] = []
    pref_id = str(previous.get("preference") or "other")
    mode = "refresh"
    others = [
        str(previous.get("other1") or "-"),
        str(previous.get("other2") or "-"),
        str(previous.get("other3") or "-"),
    ]

    try:
        if needs_discovery(state, previous) and can_afford(info, LIST_PAGE_HIT_COST):
            mode = "discovery"
            matches, info = fetch_all_matches(api_key)
            chosen, pref_id = pick_match(matches, cfg)
            state["last_discovery"] = utc_now()
            if chosen:
                state["pinned_match_id"] = str(chosen.get("id") or "")
            print(f"Discovery scanned {len(matches)} matches")
        else:
            pinned = str(state.get("pinned_match_id") or previous.get("match_id") or "")
            if not pinned:
                mode = "discovery"
                matches, info = fetch_all_matches(api_key)
                chosen, pref_id = pick_match(matches, cfg)
                state["last_discovery"] = utc_now()
                if chosen:
                    state["pinned_match_id"] = str(chosen.get("id") or "")
            elif not can_afford(info, INFO_HIT_COST):
                print("Hit budget too low; keeping previous live.json", file=sys.stderr)
                save_state(state)
                return 0
            else:
                mode = "refresh"
                data, info = fetch_match_info(api_key, pinned)
                if not data:
                    # Pin is stale — rediscover next.
                    state["pinned_match_id"] = ""
                    matches, info = fetch_all_matches(api_key)
                    mode = "discovery-fallback"
                    chosen, pref_id = pick_match(matches, cfg)
                    state["last_discovery"] = utc_now()
                    if chosen:
                        state["pinned_match_id"] = str(chosen.get("id") or "")
                else:
                    chosen = data
                    # Keep preference label from prior discovery when refreshing.
                    if previous.get("match_id") == pinned and previous.get("preference"):
                        pref_id = str(previous.get("preference"))
                    else:
                        _, pref_id = classify_rank(chosen, cfg)
                    # If the pinned match finished, clear pin so the next run rediscovers.
                    if match_phase(chosen) == "COMPLETED":
                        state["pinned_match_id"] = ""
    except (
        urllib.error.URLError,
        urllib.error.HTTPError,
        TimeoutError,
        json.JSONDecodeError,
        RuntimeError,
        subprocess.CalledProcessError,
    ) as exc:
        print(f"Fetch failed: {exc}", file=sys.stderr)
        if OUT_PATH.exists():
            print(f"Leaving existing {OUT_PATH} unchanged", file=sys.stderr)
        else:
            write_json(OUT_PATH, empty_payload(f"Fetch failed: {exc}"))
        return 1

    if not chosen:
        payload = empty_payload("No matches returned", {**info, "_mode": mode})
        write_json(OUT_PATH, payload)
        save_state(state)
        print(f"Wrote {OUT_PATH} | no matches | mode={mode} | hitsToday={info.get('hitsToday')}")
        return 0

    match_id = str(chosen.get("id") or "")
    if matches:
        others = pick_other_matches(matches, match_id, cfg, limit=3)

    info = {**info, "_mode": mode}
    payload = flatten(chosen, pref_id, info, others=others)
    write_json(OUT_PATH, payload)
    save_state(state)
    print(
        f"Wrote {OUT_PATH} | mode={mode} | status={payload.get('status')} | "
        f"match={payload.get('match')} | preference={payload.get('preference')} | "
        f"hitsToday={info.get('hitsToday')} | other1={payload.get('other1')}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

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
from datetime import datetime, timedelta, time, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / "config" / "preferences.json"
OUT_PATH = ROOT / "docs" / "live.json"
STATE_PATH = ROOT / "docs" / "state.json"
ENV_PATH = ROOT / ".env"
API_BASE = "https://api.cricapi.com/v1"
PAGE_SIZE = 25
USER_AGENT = "metrov-cricket-tile/1.0 (+github-actions)"

# CricketData Lifetime Free = 100 hits/day.
# Strategy:
#   - Actions wake often (≈5m); script skips most ticks (0 hits).
#   - Idle when nothing LIVE (until warm-up / scheduled wakes).
#   - Cheap refresh: match_info(id) ≈ 1 hit at an adaptive interval while LIVE.
#   - Discovery: currentMatches pages ≈ 1 hit each → rare / multi-LIVE soft refresh.
# Selection: LIVE by preference first; if none, COMPLETED by preference (skip upcoming).
LIST_PAGE_HIT_COST = 1
INFO_HIT_COST = 1
HIT_RESERVE = 5
DISCOVERY_MIN_INTERVAL_SEC = 3 * 60 * 60  # used only when flip still has LIVE
IDLE_DISCOVERY_INTERVAL_SEC = 6 * 60 * 60  # safety probe when slate is idle
UPCOMING_DISCOVERY_BUFFER_SEC = 2 * 60  # rediscover 2m after a preferred upcoming start
WARMUP_BEFORE_START_SEC = 10 * 60  # peek 10m before preferred upcoming start
# ICC daytime Test: 2h + 40m lunch + 2h + 20m tea + 2h. Resume wakes after breaks:
TEST_SESSION2_RESUME_SEC = (2 * 60 + 40) * 60 + UPCOMING_DISCOVERY_BUFFER_SEC  # +2h40m +2m
TEST_SESSION3_RESUME_SEC = (5 * 60) * 60 + UPCOMING_DISCOVERY_BUFFER_SEC  # +5h +2m
TEST_MATCH_MAX_DAYS = 5  # reuse Day-1 clock for Days 2–5
# Completed flip recency: intl Tests use start+N so multi-day finishes aren't buried by same-day LOIs.
# +3 ≈ Day 4 calendar date from Day-1 start (5-day Tests that go the distance need preference ties).
INTL_TEST_FLIP_RECENCY_DAYS = 3

# Adaptive refresh (match_info) cadence — burn budget across remaining LIVE hours.
NORMAL_REFRESH_SEC = 15 * 60
MIN_FAST_REFRESH_SEC = 5 * 60  # floor when budget allows "as fast as possible"
FAST_SHORT_BLOCK_MAX_SEC = 8 * 60  # ceiling in a short remaining LIVE block (e.g. one T20)
TEST_SESSION_REFRESH_SEC = 15 * 60  # Tests in-session floor
TEST_SESSION_SLOW_SEC = 20 * 60  # Tests in-session ceiling when budget healthy
MAX_STRETCH_REFRESH_SEC = 30 * 60
# Expected LIVE wall-clock for limited overs (from start); Tests use session remainder.
EXPECTED_T20_LIVE_MIN = 210  # ~3.5h
EXPECTED_ODI_LIVE_MIN = 480  # ~8h
EXPECTED_DEFAULT_LOI_MIN = 240
TEST_OPEN_SESSION_LIVE_MIN = 120  # cap for an open Test session block
LIVE_OVERRUN_EXTENSION_MIN = 45  # still LIVE past estimate → keep a short tail
SHORT_LIVE_BLOCK_MAX_MIN = 4 * 60  # ≤4h remaining → allow 5–8m band
# While ≥2 allowlisted LIVE and flip still has LIVE, shared scan ~45m.
MULTI_LIVE_DISCOVERY_SEC = 45 * 60
# Front-only preferred LIVE (flip completed / no in-play flip): still probe so
# later allowlisted matches aren't missed until idle_probe_6h.
FRONT_ONLY_LIVE_DISCOVERY_SEC = 60 * 60
# Lunch/tea/stumps: don't sleep solely on ICC session clock (scores can change).
BREAK_STUMPS_PROBE_SEC = 45 * 60
DISCOVERY_PAGE_ESTIMATE = 3  # hits reserved per expected discovery

# Skip CricketData calls overnight IST to save the 100 hits/day budget.
IST = ZoneInfo("Asia/Kolkata")
ACTIVE_START_IST = time(7, 30)   # first hit ~07:30 IST
ACTIVE_END_IST = time(0, 30)     # last hit ~00:30 IST (inclusive)

# Prefs eligible for faster-than-baseline match_info (ordered by preference).
FAST_REFRESH_PREFS = {
    "india_men_intl",
    "mumbai_indians",
    "india_intl_others",  # India Women / U19 / A
    "ipl",
    "mi_wpl",
    "intl_major",  # narrowed to AUS/ENG/SA/NZ/WI at runtime
    "intl_womens",
}
FAST_INTL_MAJOR_NATIONS = (
    "Australia",
    "England",
    "South Africa",
    "New Zealand",
    "West Indies",
)


def in_active_ist_window(now: datetime | None = None) -> bool:
    """True from 07:30 IST through 00:30 IST (inclusive); quiet after that until 07:30."""
    local = (now or datetime.now(timezone.utc)).astimezone(IST)
    t = local.time()
    # Window wraps midnight: active if t >= 07:30 OR t <= 00:30
    return t >= ACTIVE_START_IST or t <= ACTIVE_END_IST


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


def can_afford(info: dict, cost: int, reserve: int | None = None) -> bool:
    remaining = hits_remaining(info)
    if remaining is None:
        return True
    if reserve is None:
        reserve = HIT_RESERVE
    return remaining >= cost + reserve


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


def fetch_all_matches(api_key: str, reserve: int | None = None) -> tuple[list[dict], dict]:
    matches: list[dict] = []
    info: dict = {}
    offset = 0
    seen_ids: set[str] = set()
    if reserve is None:
        reserve = HIT_RESERVE

    while True:
        remaining = hits_remaining(info)
        # Before the first page, info is empty — always attempt at least one page.
        if info and remaining is not None and remaining <= reserve:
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


def match_start_dt(match: dict) -> datetime | None:
    return parse_iso(str(match.get("dateTimeGMT") or match.get("date") or ""))


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def soonest_preferred_upcoming_start(
    matches: list[dict], cfg: dict
) -> datetime | None:
    """Earliest start among allowlisted UPCOMING matches."""
    soonest: datetime | None = None
    for match in matches:
        if match_phase(match) != "UPCOMING":
            continue
        rank, _ = classify_rank(match, cfg)
        if rank >= 999:
            continue
        start = match_start_dt(match)
        if start is None:
            continue
        start = _as_utc(start)
        if soonest is None or start < soonest:
            soonest = start
    return soonest


def soonest_preferred_upcoming_wake(matches: list[dict], cfg: dict) -> datetime | None:
    """Earliest (start + 2m) among allowlisted UPCOMING matches."""
    start = soonest_preferred_upcoming_start(matches, cfg)
    if start is None:
        return None
    return start + timedelta(seconds=UPCOMING_DISCOVERY_BUFFER_SEC)


def soonest_preferred_warmup_wake(matches: list[dict], cfg: dict) -> datetime | None:
    """Earliest (start − 10m) warm-up discovery among allowlisted UPCOMING."""
    start = soonest_preferred_upcoming_start(matches, cfg)
    if start is None:
        return None
    return start - timedelta(seconds=WARMUP_BEFORE_START_SEC)


def soonest_test_session_wake(
    matches: list[dict], cfg: dict, now: datetime | None = None
) -> datetime | None:
    """Earliest ICC session-resume wake among preferred LIVE/UPCOMING Tests.

    Reuses Day-1 start clock each day for up to 5 days:
      session 2 ≈ start + 2h40m + 2m (after lunch)
      session 3 ≈ start + 5h + 2m (after tea)
    Days 2–5 also wake at that day's start + 2m (morning session after stumps).
    Day-night Tests are not given a separate schedule.
    """
    now = _as_utc(now or datetime.now(timezone.utc))
    soonest: datetime | None = None
    for match in matches:
        phase = match_phase(match)
        if phase not in {"LIVE", "UPCOMING"}:
            continue
        if infer_match_format(match) != "TEST":
            continue
        rank, _ = classify_rank(match, cfg)
        if rank >= 999:
            continue
        start = match_start_dt(match)
        if start is None:
            continue
        start = _as_utc(start)

        for day_offset in range(TEST_MATCH_MAX_DAYS):
            day = start.date() + timedelta(days=day_offset)
            day_start = datetime(
                day.year,
                day.month,
                day.day,
                start.hour,
                start.minute,
                start.second,
                tzinfo=timezone.utc,
            )
            offsets: list[int] = [
                TEST_SESSION2_RESUME_SEC,
                TEST_SESSION3_RESUME_SEC,
            ]
            # Day 1 start+2m comes from upcoming wake; later days need morning resume.
            if day_offset >= 1:
                offsets.insert(0, UPCOMING_DISCOVERY_BUFFER_SEC)
            for off in offsets:
                wake = day_start + timedelta(seconds=off)
                if wake <= now:
                    continue
                if soonest is None or wake < soonest:
                    soonest = wake
    return soonest


def count_allowlisted_live(matches: list[dict], cfg: dict) -> int:
    n = 0
    for match in matches:
        if match_phase(match) != "LIVE":
            continue
        rank, _ = classify_rank(match, cfg)
        if rank < 999:
            n += 1
    return n


def any_allowlisted_live_on_pause(matches: list[dict], cfg: dict) -> bool:
    """True when any allowlisted LIVE is on lunch/tea/stumps/rain/etc."""
    for match in matches:
        if match_phase(match) != "LIVE":
            continue
        if live_pause_rank(match) == 0:
            continue
        rank, _ = classify_rank(match, cfg)
        if rank < 999:
            return True
    return False


def count_flip_allowlisted_live(
    matches: list[dict], cfg: dict, primary_id: str
) -> int:
    """Allowlisted in-play LIVE on flip (excludes front pin and any pause)."""
    n = 0
    for match in matches:
        mid = str(match.get("id") or "")
        if mid and mid == primary_id:
            continue
        if match_phase(match) != "LIVE":
            continue
        # Lunch/tea/stumps/etc. are not "live" for flip dot / multi-LIVE cadence.
        if live_pause_rank(match) > 0:
            continue
        rank, _ = classify_rank(match, cfg)
        if rank < 999:
            n += 1
    return n


def update_slate_schedule_state(
    state: dict, matches: list[dict], cfg: dict
) -> None:
    """Persist live counts, flip-LIVE flag, live-minutes estimate, and next start."""
    primary = str(state.get("pinned_match_id") or "")
    state["allowlisted_live_count"] = count_allowlisted_live(matches, cfg)
    flip_n = count_flip_allowlisted_live(matches, cfg, primary)
    state["flip_has_live"] = flip_n > 0
    start = soonest_preferred_upcoming_start(matches, cfg)
    if start is not None:
        state["next_preferred_start_at"] = (
            start.astimezone(timezone.utc)
            .replace(microsecond=0)
            .isoformat()
            .replace("+00:00", "Z")
        )
    else:
        state["next_preferred_start_at"] = ""
    update_live_minutes_state(state, matches, cfg)


def expected_limited_overs_minutes(fmt: str) -> int:
    f = (fmt or "").upper().replace(" ", "")
    if f in {"T20", "T20I", "IT20"}:
        return EXPECTED_T20_LIVE_MIN
    if f in {"ODI", "LISTA"}:
        return EXPECTED_ODI_LIVE_MIN
    return EXPECTED_DEFAULT_LOI_MIN


def _merge_time_intervals(
    intervals: list[tuple[datetime, datetime]],
) -> list[tuple[datetime, datetime]]:
    if not intervals:
        return []
    ordered = sorted((_as_utc(s), _as_utc(e)) for s, e in intervals if e > s)
    if not ordered:
        return []
    merged: list[tuple[datetime, datetime]] = [ordered[0]]
    for start, end in ordered[1:]:
        prev_s, prev_e = merged[-1]
        if start <= prev_e:
            merged[-1] = (prev_s, max(prev_e, end))
        else:
            merged.append((start, end))
    return merged


def _intervals_minutes_from(
    intervals: list[tuple[datetime, datetime]], now: datetime
) -> float:
    now = _as_utc(now)
    total = 0.0
    for start, end in _merge_time_intervals(intervals):
        a = max(start, now)
        if end > a:
            total += (end - a).total_seconds() / 60.0
    return total


def _test_open_session_end(
    match: dict, cfg: dict, now: datetime
) -> datetime | None:
    """Estimated end of the current open Test session (next lunch/tea/stumps wake)."""
    now = _as_utc(now)
    status = str(match.get("status") or "")
    if is_stumps_status(status) or is_live_break_status(status):
        return None
    # Prefer the next scheduled session wake for this slate; fall back to +2h.
    wake = soonest_test_session_wake([match], cfg, now)
    if wake is not None and _as_utc(wake) > now:
        end = _as_utc(wake)
        cap = now + timedelta(minutes=TEST_OPEN_SESSION_LIVE_MIN)
        return min(end, cap)
    return now + timedelta(minutes=TEST_OPEN_SESSION_LIVE_MIN)


def estimate_match_live_interval(
    match: dict, cfg: dict, now: datetime | None = None
) -> tuple[datetime, datetime] | None:
    """Remaining LIVE wall-clock interval for an allowlisted match (UTC)."""
    now = _as_utc(now or datetime.now(timezone.utc))
    rank, _ = classify_rank(match, cfg)
    if rank >= 999:
        return None
    phase = match_phase(match)
    fmt = infer_match_format(match)
    start = match_start_dt(match)
    start_utc = _as_utc(start) if start is not None else None

    if phase == "COMPLETED":
        return None

    if fmt == "TEST":
        if phase != "LIVE":
            # Upcoming Test: only today's first session block after start (not full 5 days).
            if phase != "UPCOMING" or start_utc is None or start_utc > now + timedelta(days=1):
                return None
            if start_utc.astimezone(IST).date() > now.astimezone(IST).date():
                return None
            sess_end = start_utc + timedelta(minutes=TEST_OPEN_SESSION_LIVE_MIN)
            if sess_end <= now:
                return None
            return max(start_utc, now), sess_end
        end = _test_open_session_end(match, cfg, now)
        if end is None or end <= now:
            return None
        return now, end

    # Limited overs / other.
    dur = expected_limited_overs_minutes(fmt)
    if phase == "LIVE":
        if start_utc is not None:
            end = start_utc + timedelta(minutes=dur)
        else:
            end = now + timedelta(minutes=dur)
        if end <= now:
            # Still LIVE past heuristic end — keep a short overrun tail.
            end = now + timedelta(minutes=LIVE_OVERRUN_EXTENSION_MIN)
        return now, end

    if phase == "UPCOMING":
        if start_utc is None:
            return None
        # Only count starts that fall in today's IST active window (or already due).
        start_ist_date = start_utc.astimezone(IST).date()
        today_ist = now.astimezone(IST).date()
        if start_ist_date > today_ist:
            return None
        end = start_utc + timedelta(minutes=dur)
        if end <= now:
            return None
        return max(start_utc, now), end

    return None


def update_live_minutes_state(
    state: dict, matches: list[dict], cfg: dict, now: datetime | None = None
) -> None:
    """Recompute union of remaining LIVE minutes for today; stamp as_of now."""
    now = _as_utc(now or datetime.now(timezone.utc))
    intervals: list[tuple[datetime, datetime]] = []
    for match in matches:
        iv = estimate_match_live_interval(match, cfg, now)
        if iv is not None:
            intervals.append(iv)
    merged = _merge_time_intervals(intervals)
    live_min = _intervals_minutes_from(merged, now)
    state["live_minutes_remaining"] = int(round(live_min))
    state["live_minutes_as_of"] = (
        now.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    )
    if merged:
        end = max(e for _, e in merged)
        state["live_window_end_at"] = (
            end.replace(microsecond=0).isoformat().replace("+00:00", "Z")
        )
    else:
        state["live_window_end_at"] = ""


def effective_live_minutes_remaining(
    state: dict, now: datetime | None = None
) -> float:
    """Decay stamped live_minutes_remaining by elapsed time since as_of/discovery."""
    now = _as_utc(now or datetime.now(timezone.utc))
    base = float(state.get("live_minutes_remaining") or 0)
    stamped = parse_iso(
        str(state.get("live_minutes_as_of") or state.get("last_discovery") or "")
    )
    if stamped is None:
        return base
    elapsed = max(0.0, (now - _as_utc(stamped)).total_seconds() / 60.0)
    return max(0.0, base - elapsed)


def nudge_live_minutes_for_pin(
    state: dict, match: dict, cfg: dict, now: datetime | None = None
) -> None:
    """After match_info: extend/clear LIVE minutes for the pin without full discovery."""
    now = _as_utc(now or datetime.now(timezone.utc))
    phase = match_phase(match)
    cur = effective_live_minutes_remaining(state, now)
    if phase == "COMPLETED":
        # Pin finished — don't invent slate minutes; morning/next discovery will rebuild.
        if cur > 0:
            state["live_minutes_remaining"] = 0
            state["live_minutes_as_of"] = (
                now.replace(microsecond=0).isoformat().replace("+00:00", "Z")
            )
            state["live_window_end_at"] = ""
        return
    if phase != "LIVE":
        return
    iv = estimate_match_live_interval(match, cfg, now)
    if iv is None:
        # Break/stumps → no in-session minutes for pin refresh.
        status = str(match.get("status") or "")
        if is_stumps_status(status) or is_live_break_status(status):
            state["live_minutes_remaining"] = 0
            state["live_minutes_as_of"] = (
                now.replace(microsecond=0).isoformat().replace("+00:00", "Z")
            )
        return
    pin_min = _intervals_minutes_from([iv], now)
    # Keep the larger of decayed slate estimate vs this pin's remaining session/LOI.
    new_min = max(cur, pin_min)
    state["live_minutes_remaining"] = int(round(new_min))
    state["live_minutes_as_of"] = (
        now.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    )
    end = iv[1]
    prev_end = parse_iso(str(state.get("live_window_end_at") or ""))
    if prev_end is None or end > _as_utc(prev_end):
        state["live_window_end_at"] = (
            end.replace(microsecond=0).isoformat().replace("+00:00", "Z")
        )


def maybe_advance_break_probe(
    state: dict, match: dict, now: datetime | None = None
) -> None:
    """If match_info sees lunch/tea/stumps, don't wait solely for session-resume.

    Pulls next_discovery_at forward to now+45m when the scheduled wake is later
    (covers the case where last discovery was still in-play).
    """
    if match_phase(match) != "LIVE":
        return
    if live_pause_rank(match) == 0:
        return
    now = _as_utc(now or datetime.now(timezone.utc))
    probe_at = now + timedelta(seconds=BREAK_STUMPS_PROBE_SEC)
    next_at = parse_iso(str(state.get("next_discovery_at") or ""))
    if next_at is not None and _as_utc(next_at) <= probe_at:
        return
    state["next_discovery_at"] = (
        probe_at.astimezone(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )
    state["next_discovery_reason"] = "break_stumps_probe_45m"


def schedule_next_discovery(state: dict, matches: list[dict], cfg: dict) -> None:
    """Set next_discovery_at from warm-up, start+2m, Test sessions, idle/multi probes."""
    now = datetime.now(timezone.utc)
    update_slate_schedule_state(state, matches, cfg)
    candidates: list[tuple[datetime, str]] = []

    warmup = soonest_preferred_warmup_wake(matches, cfg)
    if warmup is not None:
        warmup = _as_utc(warmup)
        if warmup < now:
            warmup = now
        candidates.append((warmup, "warmup_t_minus_10m"))

    wake = soonest_preferred_upcoming_wake(matches, cfg)
    if wake is not None:
        wake = _as_utc(wake)
        if wake < now:
            wake = now
        candidates.append((wake, "upcoming_plus_2m"))

    test_wake = soonest_test_session_wake(matches, cfg, now)
    if test_wake is not None:
        candidates.append((_as_utc(test_wake), "test_session_resume"))

    last = parse_iso(str(state.get("last_discovery") or "")) or now
    last = _as_utc(last)
    live_count = int(state.get("allowlisted_live_count") or 0)
    flip_has = bool(state.get("flip_has_live"))

    if live_count == 0:
        # Nothing LIVE — probe every 6h until warm-up / upcoming wakes fire.
        candidates.append(
            (last + timedelta(seconds=IDLE_DISCOVERY_INTERVAL_SEC), "idle_probe_6h")
        )
    elif live_count >= 2 and flip_has:
        # Shared scan keeps flip LIVE fresh; no extra 3h when flip is all completed.
        candidates.append(
            (last + timedelta(seconds=MULTI_LIVE_DISCOVERY_SEC), "multi_live_45m")
        )
    elif flip_has:
        candidates.append(
            (last + timedelta(seconds=DISCOVERY_MIN_INTERVAL_SEC), "interval_3h")
        )
    elif live_count >= 1:
        # Preferred LIVE only on front (flip completed / paused-only) — keep scanning
        # so a later allowlisted LIVE (e.g. India Women) isn't missed for hours.
        candidates.append(
            (
                last + timedelta(seconds=FRONT_ONLY_LIVE_DISCOVERY_SEC),
                "front_only_live_60m",
            )
        )

    # Lunch/tea/stumps: probe sooner than ICC session-resume alone (draw/score drift).
    if any_allowlisted_live_on_pause(matches, cfg):
        candidates.append(
            (
                last + timedelta(seconds=BREAK_STUMPS_PROBE_SEC),
                "break_stumps_probe_45m",
            )
        )

    if not candidates:
        candidates.append(
            (last + timedelta(seconds=IDLE_DISCOVERY_INTERVAL_SEC), "idle_probe_6h")
        )

    nxt, reason = min(candidates, key=lambda x: x[0])
    state["next_discovery_at"] = (
        nxt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    )
    state["next_discovery_reason"] = reason


def needs_ist_morning_discovery(state: dict, now: datetime | None = None) -> bool:
    """True once per IST calendar day until the first discovery after 07:30 IST.

    Quiet window blocks API before 07:30 IST, so the first active-window tick
    runs a mandatory currentMatches scan. That refreshes flip scores and arms
    Test session-resume wakes for the rest of the day.
    """
    now_ist = _as_utc(now or datetime.now(timezone.utc)).astimezone(IST)
    # Only meaningful once the active window has opened (mirrors main() gate).
    if not in_active_ist_window(now_ist):
        return False
    last = parse_iso(str(state.get("last_discovery") or ""))
    if last is None:
        return True
    last_ist = _as_utc(last).astimezone(IST)
    return last_ist.date() < now_ist.date()


def needs_discovery(state: dict, previous: dict) -> bool:
    """Full currentMatches scan when due; otherwise cheap match_info on the pin.

    Due when: no discovery yet today IST (mandatory ~07:30), no pin, scheduled
    next_discovery_at reached, COMPLETED pin not yet rediscovered, or ≥2
    allowlisted LIVE with flip LIVE and scan older than 45m.
    Wakes include warm-up T−10m, preferred upcoming start+2m, Test sessions,
    front-only LIVE ~60m, and break/stumps probes ~45m.
    """
    pinned = str(state.get("pinned_match_id") or previous.get("match_id") or "")
    if not pinned:
        return True

    now = datetime.now(timezone.utc)
    if needs_ist_morning_discovery(state, now):
        return True

    next_at = parse_iso(str(state.get("next_discovery_at") or ""))
    if next_at is not None:
        next_at = _as_utc(next_at)
        if now >= next_at:
            return True

    last = parse_iso(str(state.get("last_discovery") or ""))
    if last is None:
        return True
    last = _as_utc(last)

    # After a match completes, rediscover once to pick the next LIVE / idle slate.
    if str(previous.get("status") or "") == "COMPLETED":
        updated = parse_iso(str(previous.get("updated") or ""))
        if updated is not None and last < _as_utc(updated):
            return True

    age = (now - last).total_seconds()
    live_count = int(state.get("allowlisted_live_count") or 0)
    flip_has = bool(state.get("flip_has_live"))
    # Multi-LIVE shared scan only while flip still has LIVE.
    if live_count >= 2 and flip_has and age >= MULTI_LIVE_DISCOVERY_SEC:
        return True

    # Fallback when next_discovery_at was never set (legacy state).
    if next_at is None:
        if live_count == 0 and age >= IDLE_DISCOVERY_INTERVAL_SEC:
            return True
        if flip_has and age >= DISCOVERY_MIN_INTERVAL_SEC:
            return True
        if (
            live_count >= 1
            and not flip_has
            and age >= FRONT_ONLY_LIVE_DISCOVERY_SEC
        ):
            return True
    return False


def minutes_until_active_end(now: datetime | None = None) -> float:
    """Minutes left in the IST active window (until 00:30 IST)."""
    local = (now or datetime.now(timezone.utc)).astimezone(IST)
    if not in_active_ist_window(local):
        return 0.0
    if local.time() <= ACTIVE_END_IST:
        end = datetime.combine(local.date(), ACTIVE_END_IST, tzinfo=IST)
    else:
        # 07:30–23:59 → window ends at next calendar day's 00:30 IST.
        end = datetime.combine(
            local.date() + timedelta(days=1), ACTIVE_END_IST, tzinfo=IST
        )
    return max(0.0, (end - local).total_seconds() / 60.0)


def is_stumps_status(status: str) -> bool:
    """True when status text is end-of-day stumps (not lunch/tea)."""
    return bool(re.search(r"\bstumps?\b", status or "", flags=re.I))


def match_window_mode(state: dict, previous: dict) -> str:
    """Classify slate into idle / warm-up / live / break / stumps for skip gating."""
    status = str(previous.get("status") or "")
    fmt = str(previous.get("format") or "").upper()
    summary = str(previous.get("summary") or "")
    live_count = int(state.get("allowlisted_live_count") or 0)

    if status == "LIVE":
        if fmt == "TEST" and is_stumps_status(summary):
            return "stumps"
        if fmt == "TEST" and is_live_break_status(summary):
            return "break"
        if pref_eligible_for_fast_refresh(previous):
            return "live_test" if fmt == "TEST" else "live_fast"
        return "live_normal"

    if live_count > 0:
        # State knows LIVE exist but front pin isn't LIVE — discovery should repick.
        return "discover_pending"

    now = datetime.now(timezone.utc)
    next_start = parse_iso(str(state.get("next_preferred_start_at") or ""))
    if next_start is not None:
        next_start = _as_utc(next_start)
        warmup_at = next_start - timedelta(seconds=WARMUP_BEFORE_START_SEC)
        end_warmup = next_start + timedelta(seconds=UPCOMING_DISCOVERY_BUFFER_SEC)
        if warmup_at <= now < end_warmup:
            return "warmup"

    return "idle"


def pref_eligible_for_fast_refresh(previous: dict) -> bool:
    pref = str(previous.get("preference") or "")
    if pref not in FAST_REFRESH_PREFS:
        return False
    if pref != "intl_major":
        return True
    blob = norm(
        f"{previous.get('match') or ''} {previous.get('detail') or ''} "
        f"{previous.get('team1_name') or ''} {previous.get('team2_name') or ''}"
    )
    return any(norm(n) in blob for n in FAST_INTL_MAJOR_NATIONS)


def estimate_discovery_hit_buffer(state: dict, active_left_min: float) -> int:
    """Reserve hits for upcoming discoveries so refresh cadence can't starve them."""
    live_count = int(state.get("allowlisted_live_count") or 0)
    flip_has = bool(state.get("flip_has_live"))
    if live_count == 0:
        n = max(1, int(active_left_min / 360.0) + 1)  # ~6h idle probes
    elif live_count >= 2 and flip_has:
        n = max(1, int(active_left_min / 45.0) + 1)
    elif flip_has:
        n = max(1, int(active_left_min / 180.0) + 1)
    else:
        # Front-only LIVE — rare discovery (upcoming / session wakes).
        n = max(1, int(active_left_min / 360.0) + 1)
    n += 1
    return min(30, n * DISCOVERY_PAGE_ESTIMATE)


def compute_refresh_interval_sec(
    state: dict, previous: dict, info: dict
) -> tuple[int, str]:
    """Choose match_info cadence from remaining LIVE hours + hit budget.

    interval ≈ live_minutes_remaining / usable_hits, clamped:
      - short LIVE block (≤4h) priority LOI → 5–8m when budget allows
      - Tests → 15–20m
      - otherwise → 5–20m (priority) or ~15–20m (non-priority)
    Stretches toward 30m if hits are scarce. No LIVE minutes → idle cadence.
    """
    try:
        hits_today = int(info.get("hitsToday") or 0)
    except (TypeError, ValueError):
        hits_today = 0
    try:
        hits_limit = int(info.get("hitsLimit") or 100)
    except (TypeError, ValueError):
        hits_limit = 100
    hits_left = max(0, hits_limit - hits_today - HIT_RESERVE)
    active_left_min = minutes_until_active_end()
    if active_left_min <= 0:
        return NORMAL_REFRESH_SEC, "quiet_or_ended"

    live_min = effective_live_minutes_remaining(state)
    status = str(previous.get("status") or "")
    fmt = str(previous.get("format") or "").upper()
    priority = status == "LIVE" and pref_eligible_for_fast_refresh(previous)
    # Pin still LIVE but estimate decayed to 0 (overrun / stale stamp) → short tail.
    if live_min <= 0 and status == "LIVE" and fmt != "TEST":
        live_min = float(LIVE_OVERRUN_EXTENSION_MIN)
    elif live_min <= 0 and status == "LIVE" and fmt == "TEST":
        summary = str(previous.get("summary") or "")
        if not is_stumps_status(summary) and not is_live_break_status(summary):
            live_min = float(TEST_OPEN_SESSION_LIVE_MIN)

    discovery_buffer = estimate_discovery_hit_buffer(
        state, live_min if live_min > 0 else active_left_min
    )
    refresh_budget = max(0, hits_left - discovery_buffer)

    def stretch_interval() -> tuple[int, str]:
        if refresh_budget <= 0:
            return MAX_STRETCH_REFRESH_SEC, "budget_exhausted"
        span = live_min if live_min > 0 else active_left_min
        raw = int((span * 60.0) / max(1, refresh_budget))
        return min(max(raw, NORMAL_REFRESH_SEC), MAX_STRETCH_REFRESH_SEC), "budget_stretch"

    if live_min <= 0:
        return NORMAL_REFRESH_SEC, "no_live_minutes"

    if refresh_budget <= 0:
        return stretch_interval()

    raw = int((live_min * 60.0) / max(1, refresh_budget))
    short_block = live_min <= SHORT_LIVE_BLOCK_MAX_MIN

    if not priority:
        lo, hi = NORMAL_REFRESH_SEC, TEST_SESSION_SLOW_SEC
        interval = min(max(raw, lo), hi)
        if refresh_budget < max(1.0, live_min / 15.0):
            return stretch_interval()
        return interval, "live_hours_normal"

    if fmt == "TEST":
        lo, hi = TEST_SESSION_REFRESH_SEC, TEST_SESSION_SLOW_SEC
        interval = min(max(raw, lo), hi)
        if refresh_budget < max(1.0, live_min / 20.0):
            return stretch_interval()
        return interval, "live_hours_test"

    # Priority limited overs: maximize speed from remaining LIVE hours.
    if short_block:
        lo, hi = MIN_FAST_REFRESH_SEC, FAST_SHORT_BLOCK_MAX_SEC
        reason = "live_hours_fast_short"
    else:
        lo, hi = MIN_FAST_REFRESH_SEC, TEST_SESSION_SLOW_SEC  # 5–20m
        reason = "live_hours_fast"
    interval = min(max(raw, lo), hi)
    if refresh_budget < max(1.0, live_min / (hi / 60.0)):
        return stretch_interval()
    return interval, reason


def should_skip_api_tick(
    state: dict, previous: dict, info: dict, *, force: bool
) -> tuple[bool, int, str]:
    """Whether this Actions wake should make zero CricketData calls."""
    mode = match_window_mode(state, previous)
    state["match_window_mode"] = mode
    interval, reason = compute_refresh_interval_sec(state, previous, info)
    if mode in {"idle", "stumps", "break", "warmup"}:
        # No match_info while idle / on Test break; discovery wakes still fire.
        reason = mode
    state["refresh_interval_sec"] = interval
    state["refresh_interval_reason"] = reason
    if force:
        return False, interval, reason
    # Discovery due → never skip (warm-up / multi-match / schedule wakes).
    if needs_discovery(state, previous):
        return False, interval, "discovery_due"

    if mode == "discover_pending":
        return False, interval, "discover_pending"

    if mode in {"idle", "stumps", "break", "warmup"}:
        return True, interval, mode

    last_hit = parse_iso(
        str(state.get("last_api_hit_at") or previous.get("updated") or "")
    )
    if last_hit is None:
        return False, interval, reason
    last_hit = _as_utc(last_hit)
    age = (datetime.now(timezone.utc) - last_hit).total_seconds()
    if age >= interval:
        return False, interval, reason
    return True, interval, reason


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


def is_nation(blob: str, nation: str) -> bool:
    n = norm(nation)
    if n == "uae":
        return "uae" in blob or "united arab emirates" in blob
    if n in {"usa", "united states"}:
        return bool(re.search(r"\b(usa|united states|united states of america)\b", blob))
    if n == "west indies":
        return "west indies" in blob or re.search(r"\bwi\b", blob) is not None
    if n == "new zealand":
        return "new zealand" in blob or re.search(r"\bnz\b", blob) is not None
    if n == "south africa":
        return "south africa" in blob or re.search(r"\bsa\b", blob) is not None
    if n == "sri lanka":
        return "sri lanka" in blob or re.search(r"\bsl\b", blob) is not None
    return bool(re.search(rf"\b{re.escape(n)}\b", blob))


def has_any_nation(blob: str, nations: list[str]) -> bool:
    return any(is_nation(blob, n) for n in nations)


def is_wpl(blob: str, cfg: dict) -> bool:
    return contains_any(blob, cfg.get("wpl_markers") or [])


def is_ipl(blob: str, cfg: dict) -> bool:
    if contains_any(blob, cfg.get("ipl_markers") or []):
        return True
    if is_wpl(blob, cfg):
        return False
    # Team-name hit only with IPL context, or explicit IPL team + premier league.
    if contains_any(blob, cfg.get("ipl_teams") or []) and (
        "ipl" in blob or "indian premier league" in blob or "premier league" in blob
    ):
        return True
    return False


def is_indian_domestic(blob: str, cfg: dict) -> bool:
    return contains_any(blob, cfg.get("indian_domestic_markers") or [])


def _domestic_team_hit(blob: str, names: list[str]) -> bool:
    for name in names:
        n = norm(name)
        if not n:
            continue
        if re.search(rf"\b{re.escape(n)}\b", blob):
            return True
    return False


def preferred_domestic_tier(blob: str, cfg: dict) -> str | None:
    """Within Indian domestic: Mumbai first, then Maharashtra; else None."""
    if not is_indian_domestic(blob, cfg):
        return None
    if is_ipl(blob, cfg) or is_wpl(blob, cfg):
        return None
    pref = cfg.get("preferred_domestic_teams") or {}
    mumbai = list(pref.get("mumbai") or ["Mumbai"])
    maha = list(pref.get("maharashtra") or ["Maharashtra"])
    # Avoid treating IPL "Mumbai Indians" as the Ranji Mumbai side.
    if _domestic_team_hit(blob, mumbai) and "mumbai indians" not in blob:
        return "mumbai_domestic"
    if _domestic_team_hit(blob, maha):
        return "maharashtra_domestic"
    return None


def is_blocked_local(blob: str, cfg: dict) -> bool:
    if contains_any(blob, cfg.get("blocklist_markers") or []):
        # Don't block if it's clearly IPL/WPL/allowed domestic/international.
        if is_ipl(blob, cfg) or is_wpl(blob, cfg) or is_indian_domestic(blob, cfg):
            return False
        return True
    return False


def looks_international(blob: str, match: dict) -> bool:
    mt = norm(str(match.get("matchType") or ""))
    if mt in {"test", "odi", "t20", "t20i"}:
        # Franchise leagues also use t20 — require national/tour cues or nation names.
        pass
    cues = [
        "tour of",
        "world cup",
        "world cup qualifier",
        "champions trophy",
        "asia cup",
        "tri-series",
        "tri series",
        "bilateral",
        "t20i",
        "odi series",
        "test series",
        "test match",
        "women's odi",
        "womens odi",
        "women's t20",
        "womens t20",
    ]
    if contains_any(blob, cues):
        return True
    # Nation vs nation in the title.
    return " tour " in blob or " vs " in blob or " v " in blob


def is_india_others(blob: str, cfg: dict) -> bool:
    if contains_any(blob, cfg.get("india_others_markers") or []):
        return True
    if "india" in blob and any(
        x in blob for x in ("women", "u19", "under-19", "under 19", " rising", "india a", "ind-a", "ind a")
    ):
        return True
    return False


def is_womens_match(blob: str) -> bool:
    return "women" in blob or "womens" in blob or "women's" in blob


def is_intl_womens(blob: str, match: dict, cfg: dict) -> bool:
    """Non-India women's internationals (India Women stays rank 3)."""
    if is_wpl(blob, cfg) or is_ipl(blob, cfg) or is_indian_domestic(blob, cfg):
        return False
    if not is_womens_match(blob):
        return False
    if is_india_others(blob, cfg):
        return False
    return has_any_nation(blob, allowed_nations(cfg)) and looks_international(blob, match)


def is_india_men_intl(blob: str, match: dict, cfg: dict) -> bool:
    if is_ipl(blob, cfg) or is_wpl(blob, cfg) or is_indian_domestic(blob, cfg):
        return False
    if is_india_others(blob, cfg):
        return False
    if not (re.search(r"\bindia\b", blob) or re.search(r"\bind\b", blob)):
        return False
    if "women" in blob or "u19" in blob or "under-19" in blob or "india a" in blob:
        return False
    return looks_international(blob, match)


def is_mumbai_indians_ipl(blob: str, cfg: dict) -> bool:
    if is_wpl(blob, cfg):
        return False
    if not ("mumbai indians" in blob or re.search(r"\bmi\b", blob)):
        return False
    return is_ipl(blob, cfg) or "mumbai indians" in blob


def is_mumbai_indians_wpl(blob: str, cfg: dict) -> bool:
    if not is_wpl(blob, cfg):
        return False
    return "mumbai indians" in blob or re.search(r"\bmi\b", blob) is not None


def allowed_nations(cfg: dict) -> list[str]:
    return (
        ["India"]
        + list(cfg.get("intl_major_nations") or [])
        + list(cfg.get("intl_other_nations") or [])
    )


def is_allowed_match(match: dict, cfg: dict) -> bool:
    blob = team_blob(match) + " " + series_blob(match)
    if is_blocked_local(blob, cfg):
        return False
    if is_ipl(blob, cfg) or is_wpl(blob, cfg) or is_indian_domestic(blob, cfg):
        return True
    # International involving an allowed nation.
    if has_any_nation(blob, allowed_nations(cfg)) and looks_international(blob, match):
        return True
    return False


def classify_rank(match: dict, cfg: dict) -> tuple[int, str]:
    """LIVE preference rank. Rank 999 = excluded (local / out of scope)."""
    blob = team_blob(match) + " " + series_blob(match)
    if not is_allowed_match(match, cfg):
        return 999, "excluded"

    # 1 India men international
    if is_india_men_intl(blob, match, cfg):
        return 1, "india_men_intl"
    # 2 Mumbai Indians (IPL)
    if is_mumbai_indians_ipl(blob, cfg):
        return 2, "mumbai_indians"
    # 3 India U19 / A / Women / Rising (international, not WPL franchise)
    if is_india_others(blob, cfg) and not is_wpl(blob, cfg) and not is_ipl(blob, cfg):
        return 3, "india_intl_others"
    # 4 Other IPL
    if is_ipl(blob, cfg):
        return 4, "ipl"
    # 5 Mumbai Indians WPL
    if is_mumbai_indians_wpl(blob, cfg):
        return 5, "mi_wpl"
    # 6 Major internationals (men)
    if (
        not is_womens_match(blob)
        and has_any_nation(blob, cfg.get("intl_major_nations") or [])
        and looks_international(blob, match)
    ):
        return 6, "intl_major"
    # 7 Other WPL
    if is_wpl(blob, cfg):
        return 7, "wpl"
    # 8 Other internationals (men)
    if (
        not is_womens_match(blob)
        and has_any_nation(blob, cfg.get("intl_other_nations") or [])
        and looks_international(blob, match)
    ):
        return 8, "intl_other"
    # 9–11 Indian domestic: Mumbai → Maharashtra → others
    if is_indian_domestic(blob, cfg):
        tier = preferred_domestic_tier(blob, cfg)
        if tier == "mumbai_domestic":
            return 9, "mumbai_domestic"
        if tier == "maharashtra_domestic":
            return 10, "maharashtra_domestic"
        return 11, "indian_domestic"
    # 12 International women's (non-India; India Women is rank 3)
    if is_intl_womens(blob, match, cfg):
        return 12, "intl_womens"

    return 999, "excluded"


def classify_rank_completed_front(match: dict, cfg: dict) -> tuple[int, str]:
    """Front tile when no LIVE: International (men+women) → IPL; never domestic/WPL."""
    blob = team_blob(match) + " " + series_blob(match)
    if not is_allowed_match(match, cfg):
        return 999, "excluded"
    # Never show domestic (or WPL) on completed front.
    if is_indian_domestic(blob, cfg) or is_wpl(blob, cfg):
        return 999, "excluded"

    # --- Internationals first ---
    if is_india_men_intl(blob, match, cfg):
        return 1, "india_men_intl"
    if is_india_others(blob, cfg) and not is_ipl(blob, cfg):
        return 2, "india_intl_others"
    if (
        not is_womens_match(blob)
        and has_any_nation(blob, cfg.get("intl_major_nations") or [])
        and looks_international(blob, match)
    ):
        return 3, "intl_major"
    if (
        not is_womens_match(blob)
        and has_any_nation(blob, cfg.get("intl_other_nations") or [])
        and looks_international(blob, match)
    ):
        return 4, "intl_other"
    if is_intl_womens(blob, match, cfg):
        return 5, "intl_womens"

    # --- Then IPL ---
    if is_mumbai_indians_ipl(blob, cfg):
        return 6, "mumbai_indians"
    if is_ipl(blob, cfg):
        return 7, "ipl"

    return 999, "excluded"


def has_innings_score(match: dict) -> bool:
    """True if provider already posted innings runs (even when matchStarted lags)."""
    scores = match.get("score") or []
    if not isinstance(scores, list):
        return False
    for s in scores:
        if not isinstance(s, dict):
            continue
        if s.get("r") is not None or s.get("w") is not None:
            return True
    return False


def match_phase(match: dict) -> str:
    started = bool(match.get("matchStarted"))
    ended = bool(match.get("matchEnded"))
    # CricketData sometimes posts scores while matchStarted is still false.
    if not ended and (started or has_innings_score(match)):
        return "LIVE"
    if not started and not ended:
        return "UPCOMING"
    if ended:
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


def display_team_name(name: str) -> str:
    """Shorten 'Women' / 'Women's' to 'W' for tile space (API names stay full)."""
    s = (name or "").strip()
    if not s:
        return s
    s = re.sub(r"\bWomen'?s?\b", "W", s, flags=re.I)
    return re.sub(r"\s+", " ", s).strip()


def shorten_women_in_text(text: str) -> str:
    """Same Women→W shortening for status / summary lines on the tile."""
    return display_team_name(text) if text else text


STATUS_SHORT_MAX = 30
FLIP_LIVE_PREFIX = "(•)"


def format_innings(score_obj: dict | None) -> tuple[str, str]:
    """Legacy single-innings formatter (kept for debug fields)."""
    if not score_obj:
        return "", ""
    r = score_obj.get("r")
    w = score_obj.get("w")
    o = score_obj.get("o")
    if r is None:
        return "", ""
    if w is not None:
        score = f"{r}/{w}"
    else:
        score = str(r)
    overs = str(o) if o is not None else ""
    return score, overs


def inning_match_quality(team_name: str, inning: str) -> int:
    """How well an inning label belongs to team_name (higher = better).

    CricketData sometimes labels the batting side as 'South Africa,England Inning 1'
    which substring-matches both teams. Prefer a solo '{team} Inning' row; for
    comma lists, assign to the last team before 'Inning'.
    """
    t = norm(team_name)
    inn = norm(inning or "")
    if not t or t not in inn:
        return 0
    # Text before the word "inning" (team list / name).
    before = re.split(r"\binning\b", inn, maxsplit=1)[0].strip(" ,-")
    if not before:
        return 1
    if "," in before:
        parts = [p.strip() for p in before.split(",") if p.strip()]
        if not parts:
            return 1
        if parts[-1] == t:
            return 3  # batting side in 'A,B Inning' quirk
        if t in parts:
            return 1  # mentioned but not batting side
        return 1
    if before == t or before.startswith(t + " "):
        return 4  # clear single-team innings
    return 2  # substring fallback


def latest_score_for_team(match: dict, team_name: str) -> dict | None:
    scores = match.get("score") or []
    if not scores:
        return None
    best: dict | None = None
    best_q = 0
    for s in scores:
        if not isinstance(s, dict):
            continue
        q = inning_match_quality(team_name, str(s.get("inning") or ""))
        # Prefer higher quality; among equals, later innings win.
        if q > best_q or (q == best_q and q > 0):
            best_q = q
            best = s
    return best if best_q > 0 else None


def team_for_inning(match: dict, score_obj: dict, teams: list[str]) -> str | None:
    """Best-matching team for a score row among known sides."""
    inn = str(score_obj.get("inning") or "")
    best_t: str | None = None
    best_q = 0
    for t in teams:
        q = inning_match_quality(t, inn)
        if q > best_q:
            best_q = q
            best_t = t
    return best_t if best_q > 0 else None


def teams_in_batting_order(match: dict) -> tuple[str, str]:
    """Fixture teams reordered by first appearance in the score/innings list."""
    t0 = full_name(match, 0)
    t1 = full_name(match, 1)
    teams = [t0, t1]
    ordered: list[str] = []
    seen: set[str] = set()
    for s in match.get("score") or []:
        if not isinstance(s, dict):
            continue
        owner = team_for_inning(match, s, teams)
        if owner and owner not in seen:
            ordered.append(owner)
            seen.add(owner)
    for t in teams:
        if t not in seen:
            ordered.append(t)
    if len(ordered) >= 2:
        return ordered[0], ordered[1]
    if len(ordered) == 1:
        other = t1 if ordered[0] == t0 else t0
        return ordered[0], other
    return t0, t1


def innings_for_team(match: dict, team_name: str) -> list[dict]:
    """Score rows for team_name in batting order (API score list order)."""
    t0 = full_name(match, 0)
    t1 = full_name(match, 1)
    teams = [t0, t1]
    rows: list[dict] = []
    for s in match.get("score") or []:
        if not isinstance(s, dict):
            continue
        if team_for_inning(match, s, teams) == team_name:
            rows.append(s)
    return rows


def is_declared_innings(score_obj: dict, match: dict | None = None) -> bool:
    del match  # reserved; declare is detected on the score row itself
    inn = norm(str(score_obj.get("inning") or ""))
    if re.search(r"\bdecl(?:ared)?\b", inn):
        return True
    for key in ("declared", "isDeclared", "decl"):
        if score_obj.get(key) in (True, "true", "yes", 1, "1"):
            return True
    return False


def _innings_index(match: dict, score_obj: dict) -> int:
    scores = match.get("score") or []
    for i, s in enumerate(scores):
        if s is score_obj:
            return i
        if isinstance(s, dict) and isinstance(score_obj, dict):
            if (
                s.get("inning") == score_obj.get("inning")
                and s.get("r") == score_obj.get("r")
                and s.get("w") == score_obj.get("w")
                and s.get("o") == score_obj.get("o")
            ):
                return i
    return -1


def is_closed_innings(
    match: dict, team_name: str, score_obj: dict, team_rows: list[dict]
) -> bool:
    """True when this innings is finished (all out, declared, or superseded)."""
    if is_declared_innings(score_obj, match):
        return True
    try:
        if score_obj.get("w") is not None and int(score_obj.get("w")) >= 10:
            return True
    except (TypeError, ValueError):
        pass
    # A later score row exists (any team) → this innings is done.
    idx = _innings_index(match, score_obj)
    scores = match.get("score") or []
    if idx >= 0 and idx < len(scores) - 1:
        return True
    # Later innings for the same team.
    if score_obj in team_rows:
        pos = team_rows.index(score_obj)
        if pos < len(team_rows) - 1:
            return True
    if bool(match.get("matchEnded")) and team_rows and team_rows[-1] is score_obj:
        # Final innings of a completed match is closed.
        return True
    return False


def is_limited_overs(match: dict) -> bool:
    """True for ODI / T20 / T20I (and similar), where completed innings keep overs."""
    fmt = infer_match_format(match).upper().replace(" ", "")
    if fmt in {"ODI", "T20", "T20I", "IT20", "LISTA"}:
        return True
    mt = str(match.get("matchType") or "").strip().lower().replace(" ", "")
    return mt in {"odi", "t20", "t20i", "it20", "lista"}


def format_one_innings(
    match: dict,
    team_name: str,
    score_obj: dict,
    team_rows: list[dict],
    *,
    flip: bool,
) -> str:
    """Format a single innings: '247', '247/8 dec', '80/2 (22)', flip dec→D."""
    r = score_obj.get("r")
    if r is None:
        return ""
    w = score_obj.get("w")
    o = score_obj.get("o")
    declared = is_declared_innings(score_obj, match)
    closed = is_closed_innings(match, team_name, score_obj, team_rows)

    if declared:
        ww = w if w is not None else "?"
        return f"{r}/{ww} D" if flip else f"{r}/{ww} dec"
    if closed:
        try:
            all_out = w is not None and int(w) >= 10
        except (TypeError, ValueError):
            all_out = False
        if all_out:
            base = str(r)
        elif w is not None:
            base = f"{r}/{w}"
        else:
            base = str(r)
        # Front: overs for all-out always; for limited overs, both completed innings.
        if (
            not flip
            and o is not None
            and o != ""
            and (all_out or is_limited_overs(match))
        ):
            return f"{base} ({o})"
        return base
    # Open innings (currently batting).
    if w is not None:
        base = f"{r}/{w}"
    else:
        base = str(r)
    if not flip and o is not None and o != "":
        return f"{base} ({o})"
    return base


def format_team_score_stack(
    match: dict, team_name: str, *, flip: bool = False, latest_only: bool = False
) -> str:
    """Multi-innings stack e.g. '247 & 80/2 (22)' or '' if yet to bat."""
    all_rows = innings_for_team(match, team_name)
    if not all_rows:
        return ""
    use_rows = all_rows[-1:] if latest_only else all_rows
    parts = [
        format_one_innings(match, team_name, s, all_rows, flip=flip) for s in use_rows
    ]
    parts = [p for p in parts if p]
    return " & ".join(parts)


def front_team_score_line(
    match: dict, team_name: str, name_width: int | None = None
) -> str:
    """Pad short name to name_width, then one space, then score (or blank if yet to bat)."""
    short = short_name_for(match, team_name)
    width = name_width if name_width is not None else len(short)
    label = short.ljust(width)
    stack = format_team_score_stack(match, team_name, flip=False)
    if stack:
        return f"{label} {stack}"
    return f"{label} "


def front_score_lines(match: dict, t1: str, t2: str) -> tuple[str, str]:
    """Both front score lines with short names padded so scores line up."""
    w = max(len(short_name_for(match, t1)), len(short_name_for(match, t2)))
    return (
        front_team_score_line(match, t1, name_width=w),
        front_team_score_line(match, t2, name_width=w),
    )


def match_title(match: dict, t1: str, t2: str, cfg: dict) -> str:
    """IPL/WPL titles use short names; others use display names (Women→W)."""
    blob = team_blob(match) + " " + series_blob(match)
    if is_ipl(blob, cfg) or is_wpl(blob, cfg):
        return f"{short_name_for(match, t1)} vs {short_name_for(match, t2)}"
    return f"{display_team_name(t1)} vs {display_team_name(t2)}"


def shorten_status_line(status: str, match: dict, t1: str, t2: str) -> str:
    """If status > 30 chars, replace full team names with shortnames."""
    s = shorten_women_in_text(status or "")
    if len(s) <= STATUS_SHORT_MAX:
        return s
    replacements: list[tuple[str, str]] = []
    for full in (t1, t2):
        if not full:
            continue
        short = short_name_for(match, full)
        replacements.append((full, short))
        disp = display_team_name(full)
        if disp != full:
            replacements.append((disp, short))
    replacements.sort(key=lambda x: len(x[0]), reverse=True)
    out = s
    for full, short in replacements:
        out = re.sub(re.escape(full), short, out, flags=re.I)
    return out


def infer_match_format(match: dict) -> str:
    """Prefer API matchType; infer TEST from title when provider leaves it null."""
    mt = str(match.get("matchType") or "").strip()
    if mt:
        return mt.upper()
    blob = norm(f"{match.get('name') or ''} {match.get('status') or ''}")
    if re.search(r"\b\d+(st|nd|rd|th)\s+test\b", blob) or re.search(r"\btest\b", blob):
        return "TEST"
    return "-"


_TEST_BREAK_RE = (
    r"Stumps?|Lunch|Tea|Dinner|Drinks|Bad\s*lights?|Rain|Break"
)


def is_live_break_status(status: str) -> bool:
    """True when status text indicates play is paused (stumps/lunch/tea/rain/…)."""
    return bool(re.search(rf"\b(?:{_TEST_BREAK_RE})\b", status or "", flags=re.I))


def live_pause_rank(match: dict) -> int:
    """Lower = better for front within the same preference tier.

    0 = ball in play
    1 = session pause (lunch / tea / drinks / rain / innings break / …)
    2 = stumps (end of day) — worst LIVE pause so peer in-play or lunch wins
    """
    status = str(match.get("status") or "")
    if is_stumps_status(status):
        return 2
    if is_live_break_status(status):
        return 1
    return 0


def parse_test_session_number(status: str) -> str | None:
    """Return 'Session N' from 'Session 3' or '3rd Session' style status text."""
    s = status or ""
    m = re.search(r"\bSession\s*(\d+)\b", s, re.I)
    if m:
        return f"Session {m.group(1)}"
    m = re.search(r"\b(\d+)(?:st|nd|rd|th)\s+Session\b", s, re.I)
    if m:
        return f"Session {m.group(1)}"
    return None


def test_header_bracket(status: str) -> str:
    """Build '(Day 2 - Session 3)' / '(Day 1 - Stumps)' from API status text."""
    s = status or ""
    day_m = re.search(r"\bDay\s*(\d+)\b", s, re.I)
    day = f"Day {day_m.group(1)}" if day_m else None
    session = parse_test_session_number(s)

    break_label = None
    for pat, label in (
        (r"\bstumps?\b", "Stumps"),
        (r"\blunch\b", "Lunch"),
        (r"\btea\b", "Tea"),
        (r"\bdinner\b", "Dinner"),
        (r"\bdrinks\b", "Drinks"),
        (r"\bbad\s*lights?\b", "Bad light"),
        (r"\brain\b", "Rain"),
    ):
        if re.search(pat, s, re.I):
            break_label = label
            break

    if day and session and break_label:
        return f"({day} - {session} - {break_label})"
    if day and break_label:
        return f"({day} - {break_label})"
    if day and session:
        return f"({day} - {session})"
    if day:
        return f"({day})"
    if session and break_label:
        return f"({session} - {break_label})"
    if session:
        return f"({session})"
    if break_label:
        return f"({break_label})"
    return ""


def strip_test_phase_prefix(status: str) -> str:
    """Drop Day/Session/break already shown in the TEST header from the last line."""
    original = (status or "").strip()
    s = original
    if not s:
        return s
    token = re.compile(
        rf"^(?:Day\s*\d+|"
        rf"Session\s*\d+|"
        rf"\d+(?:st|nd|rd|th)\s+Session|"
        rf"{_TEST_BREAK_RE})\b\s*[-–—:,]?\s*",
        re.I,
    )
    stripped_any = False
    while True:
        m = token.match(s)
        if not m:
            break
        s = s[m.end() :].lstrip()
        stripped_any = True
    s = re.sub(r"^[-–—:,]\s*", "", s).strip()
    if stripped_any and s:
        return s
    return original


def flatten(
    match: dict,
    preference_id: str,
    api_info: dict,
    others: list[str] | None = None,
    cfg: dict | None = None,
) -> dict:
    cfg = cfg or {}
    phase = match_phase(match)
    t1, t2 = teams_in_batting_order(match)
    s1_obj = latest_score_for_team(match, t1)
    s2_obj = latest_score_for_team(match, t2)
    score1, overs1 = format_innings(s1_obj)
    score2, overs2 = format_innings(s2_obj)
    others = list(others or [])
    while len(others) < 2:
        others.append("-")
    others = others[:2]

    title = match_title(match, t1, t2, cfg)
    name = str(match.get("name") or title)
    team1 = short_name_for(match, t1)
    team2 = short_name_for(match, t2)
    line1, line2 = front_score_lines(match, t1, t2)
    fmt = infer_match_format(match)
    summary = str(match.get("status") or "")
    front_summary = summary

    # Avoid Metrov-reserved names as data ids (e.g. flip conflicts with tile flip=).
    cstatus = f"{phase} {fmt}"
    if fmt == "TEST":
        bracket = test_header_bracket(summary)
        if bracket:
            cstatus = f"{cstatus} {bracket}"
            # Header already has Day/Session/Stumps — last line is lead/trail only.
            front_summary = strip_test_phase_prefix(summary)
    front_summary = shorten_status_line(front_summary, match, t1, t2)
    # Bold block on front: match + both score lines + result (≤3 data sources).
    cscores = "\n".join(
        [
            title,
            line1,
            line2,
            front_summary,
        ]
    )
    # One string so both other-match lines share one marquee (stays aligned).
    cothers = "\n".join([others[0] or "-", others[1] or "-"])
    front = "\n".join([cstatus, cscores])
    back = cothers

    return {
        "cstatus": cstatus,
        "cscores": cscores,
        "cothers": cothers,
        # Aliases kept for debugging / old tiles
        "head": cstatus,
        "scores": cscores,
        "flip": cothers,
        "front": front,
        "back": back,
        "status": phase,
        "match": title,
        "detail": name,
        "format": fmt,
        "team1": team1,
        "team1_name": display_team_name(t1),
        "score1": score1,
        "overs1": overs1,
        "team2": team2,
        "team2_name": display_team_name(t2),
        "score2": score2,
        "overs2": overs2,
        "summary": summary,
        "other1": others[0] or "-",
        "other2": others[1] or "-",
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
    cstatus = "NONE"
    cscores = "\n".join(["No match", "-/-", "-/-", reason])
    cothers = "\n".join(["-", "-"])
    front = "\n".join([cstatus, cscores])
    return {
        "cstatus": cstatus,
        "cscores": cscores,
        "cothers": cothers,
        "head": cstatus,
        "scores": cscores,
        "flip": cothers,
        "front": front,
        "back": cothers,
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
    """LIVE: preference first; within a tier, in-play → session break → stumps; then start.

    If no LIVE, COMPLETED front = intl → IPL (no domestic). Upcoming/excluded skipped.
    """
    live: list[tuple[int, int, str, dict, str]] = []
    completed: list[tuple[int, str, dict, str]] = []
    for match in matches:
        phase = match_phase(match)
        dt = str(match.get("dateTimeGMT") or match.get("date") or "")
        if phase == "LIVE":
            pref_rank, pref_id = classify_rank(match, cfg)
            if pref_rank >= 999:
                continue
            live.append((pref_rank, live_pause_rank(match), dt, match, pref_id))
        elif phase == "COMPLETED":
            pref_rank, pref_id = classify_rank_completed_front(match, cfg)
            if pref_rank >= 999:
                continue
            completed.append((pref_rank, dt, match, pref_id))

    if live:
        # preference, then pause 0→1→2 (in play → session break → stumps), then earlier start.
        live.sort(key=lambda x: (x[0], x[1], x[2]))
        return [(m, pid) for _, _, _, m, pid in live]

    # Preference ascending; within the same tier, newest completed first.
    completed.sort(key=lambda x: x[1], reverse=True)
    completed.sort(key=lambda x: x[0])
    return [(m, pid) for _, _, m, pid in completed]


def pick_match(matches: list[dict], cfg: dict) -> tuple[dict | None, str]:
    ranked = rank_displayable(matches, cfg)
    if not ranked:
        return None, "none"
    return ranked[0]


# Flip short-line budget (fits wide tile without scroll). Sample:
# "IND VS SL . India won by 300 runs" → 33 chars.
FLIP_SHORT_MAX = 33
# If the full flip line is longer than this, force full team names → shortnames.
FLIP_LINE_TEAM_SHORTEN_OVER = 31


def _flip_team_piece(match: dict, team_name: str, *, latest_only: bool) -> str:
    short = short_name_for(match, team_name)
    stack = format_team_score_stack(
        match, team_name, flip=True, latest_only=latest_only
    )
    if stack:
        return f"{short} {stack}"
    return short


def shorten_flip_line_teams(line: str, match: dict, t1: str, t2: str) -> str:
    """If full flip line > 31 chars, replace full team names with shortnames."""
    s = line or ""
    if len(s) <= FLIP_LINE_TEAM_SHORTEN_OVER:
        return s
    replacements: list[tuple[str, str]] = []
    for full in (t1, t2):
        if not full:
            continue
        short = short_name_for(match, full)
        if not short or norm(short) == norm(full):
            continue
        replacements.append((full, short))
        disp = display_team_name(full)
        if disp != full and norm(disp) != norm(short):
            replacements.append((disp, short))
    replacements.sort(key=lambda x: len(x[0]), reverse=True)
    out = s
    for full, short in replacements:
        out = re.sub(re.escape(full), short, out, flags=re.I)
    return out


def compact_score_line(match: dict, cfg: dict | None = None) -> str:
    """One-line score for secondary matches on the flip face."""
    del cfg  # title short-names are already used via short_name_for
    phase = match_phase(match)
    t1, t2 = teams_in_batting_order(match)
    if phase == "LIVE":
        # Dot only while ball-in-play; lunch/tea/stumps keep score style without (•).
        on_pause = live_pause_rank(match) > 0
        prefix = "" if on_pause else f"{FLIP_LIVE_PREFIX} "
        full = (
            f"{prefix}{_flip_team_piece(match, t1, latest_only=False)}"
            f" · {_flip_team_piece(match, t2, latest_only=False)}"
        )
        if len(full) > FLIP_SHORT_MAX:
            full = (
                f"{prefix}{_flip_team_piece(match, t1, latest_only=True)}"
                f" · {_flip_team_piece(match, t2, latest_only=True)}"
            )
        return shorten_flip_line_teams(full, match, t1, t2)
    s1 = short_name_for(match, t1)
    s2 = short_name_for(match, t2)
    status = str(match.get("status") or "Done")
    status = shorten_status_line(status, match, t1, t2)
    line = f"{s1} vs {s2} · {status}"
    return shorten_flip_line_teams(line, match, t1, t2)


def _fit_other1_single(line: str) -> str:
    """other1 has lines=3 scroll=false — a lone long line must be clipped."""
    if "\n" in line or len(line) <= FLIP_SHORT_MAX:
        return line
    if FLIP_SHORT_MAX <= 1:
        return line[:FLIP_SHORT_MAX]
    return line[: FLIP_SHORT_MAX - 1] + "…"


def pack_flip_others(entries: list[tuple[str, str]]) -> tuple[str, str]:
    """Pack up to 4 flip lines into other1/other2 (still 2 MetroV fetches).

    entries: (line, dateTimeGMT) in LIVE-preference then COMPLETED-recency order.
    Window = top 4.

    - If ≤1 short in the window: fallback — only 2 total, one per fetch.
    - Else: other1 = up to 3 shorts (newline); other2 = most recent long in
      the window, else the 4th short, else "-".
    """
    entries = [(ln, dt) for ln, dt in entries if ln and ln != "-"]
    if not entries:
        return "-", "-"

    window = entries[:4]
    shorts = [(ln, dt) for ln, dt in window if len(ln) <= FLIP_SHORT_MAX]
    longs = [(ln, dt) for ln, dt in window if len(ln) > FLIP_SHORT_MAX]

    if len(shorts) <= 1:
        a = window[0][0]
        b = window[1][0] if len(window) > 1 else "-"
        return _fit_other1_single(a), b

    other1 = "\n".join(ln for ln, _ in shorts[:3])
    if longs:
        # Prefer scrolling a long line; if several, keep the most recent.
        other2 = max(longs, key=lambda x: x[1] or "")[0]
    elif len(shorts) > 3:
        other2 = shorts[3][0]
    else:
        other2 = "-"
    return other1, other2


def is_international_test(match: dict, cfg: dict) -> bool:
    """True for international Tests only (excludes Ranji / domestic / franchise)."""
    if infer_match_format(match) != "TEST":
        return False
    blob = team_blob(match) + " " + series_blob(match)
    if is_ipl(blob, cfg) or is_wpl(blob, cfg) or is_indian_domestic(blob, cfg):
        return False
    if not looks_international(blob, match):
        return False
    return has_any_nation(blob, allowed_nations(cfg))


def flip_completed_recency_key(match: dict, cfg: dict) -> str:
    """Completed-flip sort key: intl Tests use start+3d; others use raw start time."""
    raw = str(match.get("dateTimeGMT") or match.get("date") or "")
    if not is_international_test(match, cfg):
        return raw
    start = match_start_dt(match)
    if start is None:
        return raw
    adjusted = _as_utc(start) + timedelta(days=INTL_TEST_FLIP_RECENCY_DAYS)
    # Same shape as API dateTimeGMT so string sort stays comparable.
    return adjusted.strftime("%Y-%m-%dT%H:%M:%S")


def pick_other_matches(matches: list[dict], primary_id: str, cfg: dict) -> list[str]:
    """Other LIVE by preference; other COMPLETED by recency first, then preference.

    International Tests use start+3d as completed recency so multi-day finishes
    are not buried under same-day limited-overs results.

    Returns [other1, other2] for the two flip <data> fetches. other1 may hold
    up to three short lines joined by newline; other2 is a single line.
    """
    live: list[tuple[int, int, str, dict]] = []
    completed: list[tuple[int, str, dict]] = []
    for match in matches:
        mid = str(match.get("id") or "")
        if mid and mid == primary_id:
            continue
        phase = match_phase(match)
        pref_rank, _ = classify_rank(match, cfg)
        if pref_rank >= 999:
            continue
        dt = str(match.get("dateTimeGMT") or match.get("date") or "")
        if phase == "LIVE":
            live.append((pref_rank, live_pause_rank(match), dt, match))
        elif phase == "COMPLETED":
            completed.append((pref_rank, flip_completed_recency_key(match, cfg), match))

    # LIVE others: preference, then in-play before break, then earlier start.
    live.sort(key=lambda x: (x[0], x[1], x[2]))
    # COMPLETED others: newest first (intl Test key = start+3d), then preference.
    completed.sort(key=lambda x: (x[1], -x[0]), reverse=True)

    candidates: list[tuple[str, str]] = []
    for row in live + completed:
        match = row[-1]
        dt = row[-2]
        candidates.append((compact_score_line(match, cfg), dt))
        if len(candidates) >= 4:
            break

    other1, other2 = pack_flip_others(candidates)
    return [other1, other2]


def write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def main() -> int:
    load_dotenv()
    api_key = os.environ.get("CRICAPI_KEY", "").strip()
    if not api_key:
        print("CRICAPI_KEY env var is required (or set it in .env)", file=sys.stderr)
        return 2

    force = os.environ.get("FORCE_CRICKET_REFRESH", "").strip().lower() in {
        "1",
        "true",
        "yes",
    }
    if not force and not in_active_ist_window():
        local = datetime.now(timezone.utc).astimezone(IST)
        print(
            f"Quiet window IST (after 00:30 until 07:30); skipping API calls "
            f"(now {local.strftime('%Y-%m-%d %H:%M %Z')}). "
            f"Set FORCE_CRICKET_REFRESH=1 to override.",
            file=sys.stderr,
        )
        return 0

    cfg = load_config()
    previous = load_previous_live()
    state = load_state()
    # Don't carry yesterday's hitsToday into a new UTC day — that falsely blocks discovery.
    prev_hits = previous.get("hitsToday")
    prev_updated = parse_iso(str(previous.get("updated") or ""))
    today_utc = datetime.now(timezone.utc).date()
    if prev_updated is not None and prev_updated.date() < today_utc:
        prev_hits = 0
    info: dict = {
        "hitsToday": prev_hits,
        "hitsLimit": previous.get("hitsLimit") or 100,
    }

    skip, interval, interval_reason = should_skip_api_tick(
        state, previous, info, force=force
    )
    if skip:
        print(
            f"Skip API tick: refresh every {interval}s ({interval_reason}); "
            f"keeping previous live.json (hitsToday={info.get('hitsToday')})",
            file=sys.stderr,
        )
        # Do not write state/live.json — avoids empty Actions commits every 5m.
        return 0

    chosen: dict | None = None
    matches: list[dict] = []
    pref_id = str(previous.get("preference") or "other")
    mode = "refresh"
    others = [
        str(previous.get("other1") or "-"),
        str(previous.get("other2") or "-"),
    ]

    # If we're stuck on a completed domestic/WPL front, spend remaining hits to repick.
    bad_completed_front = str(previous.get("preference") or "") in set(
        cfg.get("completed_front_exclude")
        or ["mumbai_domestic", "maharashtra_domestic", "indian_domestic", "mi_wpl", "wpl"]
    ) and str(previous.get("status") or "") == "COMPLETED"
    discover_reserve = 0 if bad_completed_front else HIT_RESERVE

    try:
        did_discovery = False
        morning_discovery = needs_ist_morning_discovery(state)
        if needs_discovery(state, previous) and can_afford(
            info, LIST_PAGE_HIT_COST, reserve=discover_reserve
        ):
            mode = "discovery"
            if morning_discovery:
                print("Mandatory IST morning discovery (first scan today after 07:30 IST)")
            matches, info = fetch_all_matches(api_key, reserve=discover_reserve)
            chosen, pref_id = pick_match(matches, cfg)
            state["last_discovery"] = utc_now()
            if chosen:
                state["pinned_match_id"] = str(chosen.get("id") or "")
            did_discovery = True
            update_slate_schedule_state(state, matches, cfg)
            print(
                f"Discovery scanned {len(matches)} matches "
                f"(allowlisted LIVE={state['allowlisted_live_count']}, "
                f"flip_has_live={state.get('flip_has_live')}, "
                f"window={match_window_mode(state, previous)})"
            )
        else:
            pinned = str(state.get("pinned_match_id") or previous.get("match_id") or "")
            if not pinned:
                mode = "discovery"
                matches, info = fetch_all_matches(api_key, reserve=discover_reserve)
                chosen, pref_id = pick_match(matches, cfg)
                state["last_discovery"] = utc_now()
                if chosen:
                    state["pinned_match_id"] = str(chosen.get("id") or "")
                did_discovery = True
                update_slate_schedule_state(state, matches, cfg)
            elif not can_afford(info, INFO_HIT_COST, reserve=discover_reserve):
                # Never keep serving an excluded completed-front match.
                if bad_completed_front:
                    print(
                        "Hit budget low; clearing excluded completed front from live.json",
                        file=sys.stderr,
                    )
                    write_json(
                        OUT_PATH,
                        empty_payload(
                            "Waiting for intl/IPL (hit budget)",
                            {**info, "_mode": "budget-clear"},
                        ),
                    )
                    state["pinned_match_id"] = ""
                    save_state(state)
                    return 0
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
                    did_discovery = True
                    update_slate_schedule_state(state, matches, cfg)
                else:
                    chosen = data
                    phase = match_phase(chosen)
                    if phase == "COMPLETED":
                        # Completed front rules: intl → IPL; drop domestic/WPL pins now.
                        cr, cid = classify_rank_completed_front(chosen, cfg)
                        if cr >= 999:
                            state["pinned_match_id"] = ""
                            matches, info = fetch_all_matches(api_key)
                            mode = "discovery-completed-repick"
                            chosen, pref_id = pick_match(matches, cfg)
                            state["last_discovery"] = utc_now()
                            if chosen:
                                state["pinned_match_id"] = str(chosen.get("id") or "")
                            did_discovery = True
                            update_slate_schedule_state(state, matches, cfg)
                        else:
                            # Keep pin; next tick rediscovers once (needs_discovery), then idle.
                            pref_id = cid
                            state["pinned_match_id"] = pinned
                            nudge_live_minutes_for_pin(state, chosen, cfg)
                    else:
                        # Keep preference label from prior discovery when refreshing LIVE.
                        if previous.get("match_id") == pinned and previous.get("preference"):
                            pref_id = str(previous.get("preference"))
                        else:
                            _, pref_id = classify_rank(chosen, cfg)
                        nudge_live_minutes_for_pin(state, chosen, cfg)
                        maybe_advance_break_probe(state, chosen)

        # Any successful API path counts toward adaptive cadence.
        state["last_api_hit_at"] = utc_now()

        if did_discovery and matches:
            schedule_next_discovery(state, matches, cfg)
            print(
                f"Next discovery at {state.get('next_discovery_at')} "
                f"({state.get('next_discovery_reason')}); "
                f"live_min={state.get('live_minutes_remaining')} "
                f"mode={state.get('match_window_mode')} "
                f"refresh every {interval}s ({interval_reason})"
            )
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
        others = pick_other_matches(matches, match_id, cfg)

    info = {**info, "_mode": mode}
    payload = flatten(chosen, pref_id, info, others=others, cfg=cfg)
    write_json(OUT_PATH, payload)
    save_state(state)
    print(
        f"Wrote {OUT_PATH} | mode={mode} | status={payload.get('status')} | "
        f"match={payload.get('match')} | preference={payload.get('preference')} | "
        f"hitsToday={info.get('hitsToday')} | refresh={interval}s/{interval_reason} | "
        f"other1={payload.get('other1')}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

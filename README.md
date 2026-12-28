# metrov-cricket-tile

Lifetime-free cricket score feed for **MetroV** custom tiles.

```text
CricketData (Lifetime Free, 100 hits/day)
    → GitHub Actions every 5 minutes (IST 07:30 → 00:30 only; most ticks skip API)
    → docs/live.json on GitHub Pages (flat JSON, no API key)
    → MetroV <data> + flip faces (MetroV poll still 15m)
```

**API quiet window:** no CricketData calls from **after 00:30 until 07:30 IST**. Manual **Actions → Run workflow** with **force** refreshes anyway.

**Hit budget (typical):**
- **Actions** wake ~every **5m**; the script **skips** most wakes (0 hits) until a wake or refresh is due.
- **Idle** when nothing allowlisted is LIVE: no `match_info`; discovery only on warm-up (**T−10m**), upcoming **start+2m**, Test session resumes, or a **6h** safety probe.
- **LIVE** pin refresh (`match_info`, 1 hit): priority limited-overs go **as fast as remaining budget allows** (floor **~5m**); others **~15m**; Tests in-session **~15–20m**. **Lunch / tea / stumps**: no `match_info` until the next scheduled session wake (stumps = end-of-day until next day’s session).
- Cadence **slows automatically** if remaining hits can’t cover the rest of the active window (hard reserve 5 → never exceed 100).
- **Discovery** (list pages): warm-up / start+2m / Test sessions; **45m** shared scan only while **flip still has LIVE**; **3h** only if flip has LIVE with a single front; otherwise idle **6h** probe. Flip all-completed → no multi-LIVE / 3h churn.
- Flip “others” update on discovery (and that multi-LIVE shared scan); plain `match_info` refreshes **front only**.
- Flip **`(•)`** only while the match is in play; **stumps** keeps the score line but drops the dot (and does not count as flip-LIVE for 45m/3h discovery). Front still shows `LIVE TEST (Day N - Stumps)`.

## Preference order

### LIVE (front)

1. India men international  
2. Mumbai Indians (IPL)  
3. India international others (U19 / A / Women / Rising)  
4. Other IPL teams  
5. Mumbai Indians (WPL)  
6. International: AUS, ENG, SA, NZ, WI, SL, AFG  
7. Other WPL teams  
8. International: BAN, ZIM, IRE, CAN, NAM, NEP, NED, SCO, UAE, USA  
9. Mumbai (Indian domestic)  
10. Maharashtra (Indian domestic)  
11. Other Indian domestic (Ranji / Duleep / Irani / Vijay Hazare / SMA)  
12. International women's  

### COMPLETED front (when nothing is LIVE)

International (men + women) first, then IPL. **Domestic and WPL are not shown** on the front tile.

1. India men international  
2. India U19 / A / Women / Rising  
3. Major intl men (AUS, ENG, SA, NZ, WI, SL, AFG)  
4. Other intl men  
5. Other international women's  
6. Mumbai Indians (IPL)  
7. Other IPL  

Local / club / soft leagues are **excluded**. **LIVE** always beats **COMPLETED** (upcoming is not shown).

Flip “other matches”: remaining **LIVE** by preference first; remaining **COMPLETED** by **recency first**, then preference. Edit `config/preferences.json` to tune markers.

## One-time setup

### 1. Rotate your API key (recommended)

Your previous key appeared in a PDF filename and chat. Create a new key in the [CricketData](https://cricketdata.org/) dashboard and invalidate the old one if possible.

### 2. Push this repo to GitHub

```bash
cd ~/Projects/metrov-cricket-tile
gh repo create metrov-cricket-tile --private --source=. --remote=origin --push
```

Use a **private** repo if you prefer; Pages still works for public `live.json` when Pages is enabled. A public repo is fine as long as the key lives only in Actions secrets.

### 3. Add the secret

GitHub → **Settings → Secrets and variables → Actions → New repository secret**

- Name: `CRICAPI_KEY`  
- Value: your CricketData API key  

### 4. Enable GitHub Pages

**Settings → Pages**

- Source: **Deploy from a branch**  
- Branch: `main` / folder: `/docs`  

After the first successful workflow run, your JSON URL will be:

```text
https://<your-github-username>.github.io/metrov-cricket-tile/live.json
```

### 5. Run the workflow once

**Actions → Update live.json → Run workflow**

Confirm `docs/live.json` updates and the Pages URL returns JSON.

### 6. MetroV tile

1. Open MetroV Tile Builder → new tile → advanced / write code.  
2. Paste `metrov/cricket-tile.xml`.  
3. Replace every `YOUR_USER` with your GitHub username.  
4. Pin a **wide (4×2)** tile on Start.  
5. Keep `<data … every="15m"/>` (MetroV’s minimum web refresh).

## Local test

```bash
export CRICAPI_KEY='your-key'
python3 scripts/build_live_json.py
cat docs/live.json
```

## Flip tile layout (2 faces)

MetroV allows **at most 3 `<data>` fetches** per tile, so the feed exposes two ready-made strings:

| Face | JSON field | Content |
|------|------------|---------|
| 1 — Primary | `front` | status, match, both scores, summary |
| 2 — Other matches | `back` | up to 3 other match lines |

Tap opens [Cricbuzz](https://www.cricbuzz.com/).

### Match selection

1. **Any LIVE matches?** → pick by your preference order (India → MI → …).  
2. **No LIVE?** → show **COMPLETED** only, again by preference (newest within a tier).  
3. **Upcoming** fixtures are not shown on the tile.

`other1..3` use the same rules (next matches after the primary). They are filled during **discovery** (shared with multi-LIVE scans); plain `match_info` updates the front pin only.

## How we stay ≤100 hits/day

MetroV’s 15‑minute refresh hits **GitHub Pages only** (0 CricketData hits). Actions may wake every **5m**; most wakes **skip** the API.

| Mode | When | Endpoint | Cost |
|------|------|----------|------|
| **Skip** | Adaptive interval not elapsed | — | **0** |
| **Refresh** | Interval elapsed (≈10–20m by match/budget) | `match_info?id=…` | **~1 hit** |
| **Discovery** | Schedule wakes, or ≥2 LIVE every ~45m | `currentMatches` pages | ~1 hit/page |

Budget math reserves hits for remaining discoveries and **never** spends the last 5.

## Limits (honest)

- MetroV web data refresh cannot go below **15 minutes**, so tile lag can still approach ~30m when Actions and MetroV are out of phase; denser Actions + fresher Pages reduces how often that happens.  
- Preference matching is name/series heuristics — tweak `config/preferences.json` if a series is miscategorised.  
- GitHub scheduled Actions can drift a few minutes; that is normal on the free tier.

## Files

| Path | Role |
|------|------|
| `scripts/build_live_json.py` | Fetch, prefer, flatten |
| `config/preferences.json` | Ranking rules |
| `docs/live.json` | Public flat feed |
| `metrov/cricket-tile.xml` | MetroV markup |
| `.github/workflows/update-live.yml` | Schedule + commit |

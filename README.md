# metrov-cricket-tile

Lifetime-free cricket score feed for **MetroV** custom tiles.

```text
CricketData (Lifetime Free, 100 hits/day)
    → GitHub Actions every 15 minutes (IST 07:30 → 00:30 only)
    → docs/live.json on GitHub Pages (flat JSON, no API key)
    → MetroV <data> + flip faces
```

**API quiet window:** no CricketData calls from **after 00:30 until 07:30 IST** (~28 scheduled runs skipped / day). Manual **Actions → Run workflow** with **force** refreshes anyway.

**Hit budget (typical):**
- **LIVE** pin refresh: **~1 hit / 15 min** (~4/hour). ~16 hits by mid‑morning is normal for a live match.
- **Discovery** (list pages): at least every **~3 hours**; **2 minutes after** a preferred **upcoming** start; and for preferred **Tests**, around **session 2 / session 3 resume** (after lunch/tea: start+2h40m+2m and start+5h+2m, reusing Day-1 clock on later days).
- Flip “others” are refreshed on discovery; between discoveries they stay as last scanned.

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

`other1..3` use the same rules (next matches after the primary). They are filled during **discovery** (no extra hits) and cached until the next discovery; the primary score still refreshes every 15 minutes via `match_info`.

## How we stay ≤100 hits/day with 15‑minute scores

MetroV’s 15‑minute refresh hits **GitHub Pages only** (0 CricketData hits).

| Mode | When | Endpoint | Cost |
|------|------|----------|------|
| **Refresh** (usual) | Every 15 min while a match is pinned | `match_info?id=…` | **~1 hit** |
| **Discovery** | No pin, match ended, or every ~3 hours | `currentMatches` pages | ~1 hit/page |

Example: ~90 refreshes + a few discoveries ≈ **under 100 hits/day**.

## Limits (honest)

- MetroV web data refresh cannot go below **15 minutes** (no native 30s). Flip animation can be faster; JSON cannot.  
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

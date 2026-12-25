# metrov-cricket-tile

Lifetime-free cricket score feed for **MetroV** custom tiles.

```text
CricketData (Lifetime Free, 100 hits/day)
    → GitHub Actions every 15 minutes
    → docs/live.json on GitHub Pages (flat JSON, no API key)
    → MetroV <data> + flip faces
```

## Preference order

1. India (men senior)  
2. Mumbai Indians  
3. India Others (A / Women / U19)  
4. Other IPL teams  
5. Australia  
6. England  
7. South Africa  
8. WPL  
9. Indian domestic  
10. Associate international teams  
11. Women’s international  

Within that, **LIVE** beats **UPCOMING** beats **COMPLETED**. Edit `config/preferences.json` to tune markers.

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

| Face | Fields |
|------|--------|
| 1 — Primary | `status`, `match`, scores, `summary` |
| 2 — Other matches | `other1`, `other2`, `other3` |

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

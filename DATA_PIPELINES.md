# Data pipelines — one repo per model

Every model's preprocess pipeline runs and stores its data (`.mbin` fields plus
small derived JSON products) in its own public data repository. The site
repository (`subhrajitjubu.github.io`) holds the site, viewer and documentation
plus **archived, disabled copies** of the download scripts and Actions
workflows — no model data. The workflows there are disabled in Actions so they
never run or push data into this repo; the canonical, active copies live in the
per-model repos below.

## Data repositories

| Model | Repository | Workflow(s) | Data folder | Raw base URL |
|-------|------------|-------------|-------------|--------------|
| ECMWF IFS (0.1°) | `weather-data-ifs` | `ifs.yml` (4 crons; notebook `src/singlelevel.ipynb`) | `IFS/` | `https://raw.githubusercontent.com/subhrajitjubu/weather-data-ifs/main/IFS/` |
| ECMWF IFS (0.25°) | `weather-data-ifs-0p25` | `ifs0p25.yml` (4 crons; notebook `src/singlelevel.ipynb`) | `IFS0P25/` | `https://raw.githubusercontent.com/subhrajitjubu/weather-data-ifs-0p25/main/IFS0P25/` |
| ECMWF AIFS | `weather-data-aifs` | `aifs_single.yml` | `AIFS/` | `https://raw.githubusercontent.com/subhrajitjubu/weather-data-aifs/main/AIFS/` |
| ECMWF ADS/CAMS | `weather-data-ads` | `ads.yml` (2 crons; notebook `srcc/plott.ipynb`) | `srcc/` | `https://raw.githubusercontent.com/subhrajitjubu/weather-data-ads/main/srcc/` |
| NOAA GFS | `weather-data-gfs` | `gfs.yml` | `GFS/` | `https://raw.githubusercontent.com/subhrajitjubu/weather-data-gfs/main/GFS/` |
| Met Office UKMO | `weather-data-ukmo` | `UKMO_run.yml` | `UKMO/` | `https://raw.githubusercontent.com/subhrajitjubu/weather-data-ukmo/main/UKMO/` |
| DWD ICON | `weather-data-dwd` | `dwd_icon.yml` | `DWD/` | `https://raw.githubusercontent.com/subhrajitjubu/weather-data-dwd/main/DWD/` |
| Canada GEM | `weather-data-gem` | `canada_gem.yml` | `GEM/` | `https://raw.githubusercontent.com/subhrajitjubu/weather-data-gem/main/GEM/` |
| Météo-France ARPEGE | `weather-data-arpege` | `arpege.yml` | `ARPEGE/` | `https://raw.githubusercontent.com/subhrajitjubu/weather-data-arpege/main/ARPEGE/` |

All data repositories are **public**: `raw.githubusercontent.com` serves them
with `Access-Control-Allow-Origin: *`, so the browser fetches them directly
without a token. Each repo has its own Actions workflow and pushes with its own
`GITHUB_TOKEN`; Actions minutes are free for public repos. `weather-data-ads`
needs the `CDSAPI_KEY` secret set in that repository's settings.

`weather-data-ifs`, `weather-data-ifs-0p25` and `weather-data-ads` each run **one workflow + one notebook**:
the workflow maps its cron entries (or a manual `cycle` input) to
`IFS_CYCLE=00/06/12/18` or `ADS_CYCLE=00/12`, and the consolidated notebook
(`src/singlelevel.ipynb`, `srcc/plott.ipynb`) applies that cycle's time,
forecast horizon and box; IFS uses the newest published run for that cycle time
and ADS applies a date offset. The original `singlelevel_*.ipynb` and
`plott_*.ipynb` notebooks stay in those repos unchanged as references; no
workflow runs them.

## Forecast horizon

Every model is capped at **72 forecast hours**: IFS `CYCLE_CFG` keeps `pl_end=73`
and `sfc_end=73` for all four cycles (3-hourly steps 3–72 h), AIFS is 6-hourly
0–72 h, ADS is hourly 0–72 h, GFS is hourly 0–72 h, and DWD/GEM/ARPEGE are
6-hourly 0–72 h. UKMO runs to 60 h (`--max-lead 60`, within the 72 h cap).

## Viewer paths

`srcc/geoheatmap.html` and `srcc/geomap_multiple.html` keep short selector
values (`../IFS/p850/t850`, bare `PM25` for ADS/CAMS). `srcc/heatmap.js`
resolves them in `resolveDataUrl()` to the per-model raw URL above. The map
boundary `srcc/IND.json` stays in the site repository and is fetched locally.
Bump `?v=` on the `heatmap.js` script tag when changing the resolver.

## Archived copies in the site repo

The original download scripts (`gfs_download.py`, `mo_*.py`, `save_json.py`,
the `src/*.ipynb` and `srcc/plott_*.ipynb` notebooks, `requirements.txt`) and
the original workflow files under `.github/workflows/` remain in
`subhrajitjubu.github.io` as reference copies. Every model workflow there is
**disabled** in GitHub Actions (`disabled_manually`): it will not run on a
schedule, dispatch or push, and it has no cross-workflow wait gate. Edit and
run the copies in the per-model data repos, not these.

## The rules (inside each data repo)

1. **Generated data only.** Each data folder holds generated `.mbin` fields,
   the derived products under `MODEL/derived/`, and `.gitkeep`. No hand-edited
   files in data paths. Legacy split JSON (`*_partNNofNN.json`,
   `*_manifest.json`, single `<field>.json`) is **never committed**; workflows
   may generate it transiently for the notebook, then delete it before commit
   (keeping `MODEL/derived/*.json` and ADS's `srcc/IND.json`).
2. **`.mbin` field layout.** Every field is one `.mbin` file in the model
   folder: surface fields at the top level (`AIFS/rf.mbin`), pressure-level
   fields under `p<level>/` (`IFS/p850/t850.mbin`, `GFS/p850/…`,
   `UKMO/p850/…`). The `.mbin` format is defined below. ADS stores its 15
   surface `.mbin` files in `srcc/`.
3. **Common levels and box.** GFS/UKMO/ECMWF (IFS, AIFS, ADS) use the 11
   pressure levels `1000 925 850 700 600 500 400 300 250 200 100` hPa over
   lon 40–120 °E, lat 0–40 °N. DWD ICON is 0.1°, GEM native 0.15°, ARPEGE
   native 0.25°.
4. **Wipe before write.** Each run deletes the previous `.mbin` (and stale
   JSON) in its data folder first, so old fields and files can't linger.
5. **Single-commit orphan push with retry.** Each run builds its new tree and
   pushes a fresh root commit (no parent) to `main` with
   `--force-with-lease=main:<base>`; `main` always has exactly one commit, so
   `.git` history does not grow. If the push is rejected by a concurrent
   non-data commit, the step fetches `origin main`, resets its tree to
   `FETCH_HEAD` (`git read-tree "$BASE"`), re-adds only the data folder, and
   retries against the new base — preserving concurrent workflow/README changes.
   All checkout/pull steps use `git fetch origin main` + `git reset --hard
   FETCH_HEAD` (never `git pull`), which tolerates unrelated history.
6. **One run at a time per model.** Each model repo uses a native Actions
   `concurrency` group (`ifs-run`, `ifs0p25-run`, `gfs-run`, `ukmo-run`, …,
   `cancel-in-progress: false`). No cross-repo wait gate is needed because no
   two models share a branch anymore.

## Units

Rainfall/precipitation fields are written in `mm` (amounts) and `mm h-1`
(rates); every JSON carries the matching `units` attribute. Source units
differ per model: Met Office LWE is metres (`m`, `m s-1`), ECMWF IFS `tp` is
metres, while GFS, DWD ICON, GEM, ARPEGE and ECMWF AIFS accumulate in
`kg m-2` (numerically mm). Apply the factor for the GRIB's own unit - never a
fixed x1000 - and keep the attribute in sync with the scaled values.

## Chunked binary (.mbin)

`.mbin` is the published field format for every model
(`MODEL/p<level>/<stem>.mbin`, e.g. `AIFS/rf.mbin`, `UKMO/p850/t850.mbin`).
Layout: 4096-byte JSON header, zlib JSON metadata (time, lat, lon, attrs),
uint32 offset table, then zlib-compressed `uint16` chunks of shape
`(timeChunk, tileY, tileX)` (tile 64x64, one time step per chunk by default).
Values are linearly quantised (`scale`/`offset`, 65535 = NaN fill).

Writer: `mbin.py` in each data repo (`write_mbin(da, path)` or
`python mbin.py convert MODEL/file.mbin MODEL/file`). The notebooks'
`dict_l`, UKMO `save_json.py` and GFS `gfs_download.py` write `.mbin`
alongside transient JSON; the workflow removes that JSON before committing, so
only `.mbin` (plus `derived/` JSON) reaches GitHub.

Reader: `srcc/mbin.js` (`MBin.fetch(rawPath)`) fetches header + index with
Range requests and decodes chunks in the browser; `heatmap.js` and
`weatherchart.html` load `.mbin` first. The code still contains a legacy
manifest/JSON fallback for old checkouts, but the data repos no longer publish
those files. Range proxy: `api/range.js` (Vercel Edge,
`?p=repo/main/path&a=start&b=end`) forwards `Range` to
raw.githubusercontent.com and caches slices on the CDN; `node server.js` runs
the same route locally. On static GitHub Pages the reader falls back to direct
Range requests against raw.githubusercontent.com.

## Derived synoptic products

Each of the eight forecast data repos (IFS 0p1, IFS 0p25, AIFS, GFS, UKMO, DWD,
GEM, ARPEGE) also carries `compute_derived.py` at its root. It runs as the last
data step of that repo's workflow, after the model `.mbin` files are written
into `<DATA_DIR>/` and before the commit, and writes seven compact products to
`<DATA_DIR>/derived/`:

- `ivt.mbin` — 1000–300 hPa vertically integrated vapour transport (kg m-1 s-1)
- `iwv.mbin` — 1000–300 hPa integrated water vapour / PWAT (mm)
- `theta_e_850.mbin` — 850 hPa Bolton (1980) equivalent potential temperature (K)
- `ivt_ar.json` — atmospheric-river plumes, spines, vectors and uint8 grids
- `fronts_850.json` — 850 hPa theta-e fronts and gradient grids
- `cyclone_tracks.json` — tracked deepest MSLP low, intensity and radial profile
- `llj_850.json` — 850 hPa low-level jet cores, spines, shear and grids

The derived `.mbin` files use the same 4096-byte MBIN1 format and repo-local
`mbin.py` as the model fields, with `time` ISO timestamps and lat north→south.
JSON products use epoch-millisecond `times` / `validTimeMs`. The workflow's
wipe step deletes the old `derived/` files, and `git add -A <DATA_DIR>/` stages
the new ones. ADS has no pressure-level synoptic inputs and is not part of this
step. Archived copy: `srcc/compute_derived.py`.

## History and size

Every data workflow pushes a fresh single-commit orphan to `main` on each run
(see Rule 5), so `.git` history stays at one commit and never accumulates
generations of data blobs. The model's concurrency group serializes runs, and
`--force-with-lease` against the fetched base makes overwriting a concurrent
push explicit and retry-safe. The obsolete `reset-history.yml` workflows were
removed from all data repos. The site repo's `reset-history.yaml` remains
manual/disabled and is separate from model data.

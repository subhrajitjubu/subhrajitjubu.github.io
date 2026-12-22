#!/usr/bin/env python3
"""MeghSetu Derived Synoptic Fields Pre-Computation Script (Drop-in for weather-data-* repos).

Computes and writes 7 compact derived products into `<DATA_DIR>/derived/`:
  1. `derived/ivt.mbin`           - 1000-300 hPa Vertically Integrated Vapor Transport (kg m^-1 s^-1)
  2. `derived/iwv.mbin`           - 1000-300 hPa Integrated Water Vapor / PWAT (mm)
  3. `derived/theta_e_850.mbin`   - 850 hPa Bolton (1980) Equivalent Potential Temperature (K)
  4. `derived/ivt_ar.json`        - All timesteps AR plumes, spines, vectors & uint8 IVT/IWV grids
  5. `derived/fronts_850.json`    - All timesteps 850 hPa theta_e Cold/Warm/Stationary fronts & gradGrid
  6. `derived/cyclone_tracks.json`- Pre-tracked deepest MSLP low center, intensity & 0-500 km radial profile
  7. `derived/llj_850.json`       - All timesteps 850 hPa Low-Level Jet cores, spines, shear & lljGrid

Dependencies: Python 3.9+, numpy, standard library, and the repo-local `mbin.py`
(kept next to this script; reads/writes the 4096-byte MBIN1 format used by the site).

Usage:
    python compute_derived.py <DATA_DIR>   # IFS / IFS0P25 / AIFS / DWD / GEM / ARPEGE / GFS / UKMO

Run after the model data `.mbin` files are in `<DATA_DIR>` and before committing/pushing.
"""

from __future__ import annotations

import base64
import json
import math
import os
import re
import struct
import sys
import time
import zlib
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np

# Repo-local mbin.py reader/writer (required; kept next to this script)
try:
    import mbin as _repo_mbin  # type: ignore
except Exception:
    _repo_mbin = None

EARTH_RADIUS_M = 6_371_000.0
EARTH_RADIUS_KM = 6_371.0
G = 9.80665
INV_G = 1.0 / G
D2R = math.pi / 180.0
MS_TO_KT = 1.9438444924406
MBIN_MAGIC = b"MBIN1\x00"


# ── MBIN1 Reader & Writer ────────────────────────────────────────────────────

def _parse_mbin_time(v: Any) -> int:
    """Convert an mbin time value (ISO string or number) to epoch milliseconds (UTC)."""
    if isinstance(v, (int, float, np.integer, np.floating)):
        x = float(v)
        if not math.isfinite(x):
            return 0
        if abs(x) > 1e14:      # nanoseconds
            x /= 1e6
        elif abs(x) <= 1e11:   # seconds
            x *= 1000.0
        return int(round(x))
    s = str(v).strip()
    if not s:
        return 0
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2}):(\d{2})(?:\.(\d+))?", s)
    if m:
        frac = (m.group(7) or "")[:6].ljust(6, "0")
        dt = datetime.strptime(
            f"{m.group(1)}-{m.group(2)}-{m.group(3)}T{m.group(4)}:{m.group(5)}:{m.group(6)}.{frac}",
            "%Y-%m-%dT%H:%M:%S.%f",
        ).replace(tzinfo=timezone.utc)
        return int(round(dt.timestamp() * 1000.0))
    return 0


def _ms_to_iso(ms: int) -> str:
    """Convert epoch milliseconds to the ISO timestamp written into .mbin metadata."""
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def read_mbin(path: Path) -> Dict[str, Any]:
    """Decode a repo .mbin file (MBIN1 4096-byte header) into a float32 cube (nT, nLat, nLon), North->South."""
    if _repo_mbin is None or not hasattr(_repo_mbin, "read_mbin"):
        raise RuntimeError("mbin.py not found; keep mbin.py next to compute_derived.py")
    values, meta = _repo_mbin.read_mbin(str(path))
    arr = np.asarray(values, dtype=np.float32)
    if arr.ndim == 2:
        arr = arr[np.newaxis, ...]
    if arr.ndim != 3:
        raise ValueError(f"{path}: expected (T, H, W) array, got {arr.shape}")
    lats = np.asarray(meta.get("lat", []), dtype=np.float64)
    lons = np.asarray(meta.get("lon", []), dtype=np.float64)
    times = [_parse_mbin_time(t) for t in (meta.get("time") or [])]

    # Normalize North-to-South latitude order (lats[0] > lats[-1])
    if lats.size > 1 and lats[0] < lats[-1]:
        lats = lats[::-1].copy()
        arr = arr[:, ::-1, :].copy()

    return {
        "nT": int(arr.shape[0]),
        "nLat": int(arr.shape[1]),
        "nLon": int(arr.shape[2]),
        "lats": lats,
        "lons": lons,
        "times": times,
        "values": arr,
    }


def write_mbin_file(
    out_path: Path,
    values: np.ndarray,
    lats: np.ndarray,
    lons: np.ndarray,
    times: List[int],
    unit: str = "",
) -> None:
    """Write a float32 (nT, nLat, nLon) cube as a repo-compatible MBIN1 file via mbin.py."""
    if _repo_mbin is None or not hasattr(_repo_mbin, "write_mbin_arrays"):
        raise RuntimeError("mbin.py not found; keep mbin.py next to compute_derived.py")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    arr = np.asarray(values, dtype=np.float32)
    if arr.ndim == 2:
        arr = arr[np.newaxis, ...]
    iso_times = [_ms_to_iso(int(t)) for t in times]
    lat_list = [float(x) for x in lats]
    lon_list = [float(x) for x in lons]
    if len(lat_list) > 1 and lat_list[0] < lat_list[-1]:
        lat_list = lat_list[::-1]
        arr = arr[:, ::-1, :]
        iso_times = iso_times
    attrs = {"units": unit} if unit else {}
    _repo_mbin.write_mbin_arrays(
        arr,
        str(out_path),
        time=iso_times,
        lat=lat_list,
        lon=lon_list,
        attrs=attrs,
        dims=["time", "latitude", "longitude"],
        name=out_path.stem,
    )


# ── Auto-Discovery of Model .mbin Naming Conventions ─────────────────────────

def _find_first_mbin(base_dir: Path, candidates: List[str]) -> Optional[Path]:
    for rel in candidates:
        p = base_dir / rel
        if p.is_file():
            return p
    return None


def discover_level_files(data_dir: Path, level: int) -> Dict[str, Optional[Path]]:
    """Locate t, rh, q, u, v, ws, wd .mbin files for a pressure level across all 7 model conventions."""
    pdir = f"p{level}"
    return {
        "t": _find_first_mbin(data_dir, [
            f"{pdir}/t{level}.mbin",
            f"{pdir}/t_p{level}.mbin",
            f"{pdir}/temperature_at_{level}hPa.mbin",
            f"{pdir}/temperature_{level}.mbin",
            f"{pdir}/t.mbin",
            f"{pdir}/temperature_on_pressure_levels_p{level}hPa.mbin",
        ]),
        "rh": _find_first_mbin(data_dir, [
            f"{pdir}/rh{level}.mbin",
            f"{pdir}/rh_p{level}.mbin",
            f"{pdir}/relative_humidity_at_{level}hPa.mbin",
            f"{pdir}/relative_humidity_{level}.mbin",
            f"{pdir}/r{level}.mbin",
            f"{pdir}/relative_humidity_on_pressure_levels_p{level}hPa.mbin",
        ]),
        "q": _find_first_mbin(data_dir, [
            f"{pdir}/q{level}.mbin",
            f"{pdir}/q_p{level}.mbin",
            f"{pdir}/specific_humidity_at_{level}hPa.mbin",
        ]),
        "u": _find_first_mbin(data_dir, [
            f"{pdir}/u{level}.mbin",
            f"{pdir}/u_p{level}.mbin",
            f"{pdir}/u_component_of_wind_at_{level}hPa.mbin",
        ]),
        "v": _find_first_mbin(data_dir, [
            f"{pdir}/v{level}.mbin",
            f"{pdir}/v_p{level}.mbin",
            f"{pdir}/v_component_of_wind_at_{level}hPa.mbin",
        ]),
        "ws": _find_first_mbin(data_dir, [
            f"{pdir}/ws{level}.mbin",
            f"{pdir}/wind_speed_at_{level}hPa.mbin",
            f"{pdir}/wspd{level}.mbin",
            f"{pdir}/wind_speed_on_pressure_levels_p{level}hPa.mbin",
        ]),
        "wd": _find_first_mbin(data_dir, [
            f"{pdir}/wd{level}.mbin",
            f"{pdir}/wind_direction_at_{level}hPa.mbin",
            f"{pdir}/wdir{level}.mbin",
            f"{pdir}/wind_direction_on_pressure_levels_p{level}hPa.mbin",
        ]),
    }


def discover_surface_files(data_dir: Path) -> Dict[str, Optional[Path]]:
    return {
        "msl": _find_first_mbin(data_dir, [
            "msl.mbin",
            "prmsl.mbin",
            "mean_sea_level_pressure.mbin",
            "mslp.mbin",
            "pressure_at_mean_sea_level.mbin",
        ]),
        "u10": _find_first_mbin(data_dir, ["u10.mbin", "u10m.mbin", "10m_u_component_of_wind.mbin", "p1000/u1000.mbin"]),
        "v10": _find_first_mbin(data_dir, ["v10.mbin", "v10m.mbin", "10m_v_component_of_wind.mbin", "p1000/v1000.mbin"]),
        "ws10": _find_first_mbin(data_dir, ["wspd10.mbin", "wind_speed_10m.mbin", "wind_speed_at_10m.mbin", "ws10.mbin"]),
    }


def _normalize_temp_c(arr: np.ndarray) -> np.ndarray:
    finite = arr[np.isfinite(arr)]
    if finite.size and float(np.median(finite)) > 150.0:
        return (arr - 273.15).astype(np.float32)
    return arr.astype(np.float32)


def _normalize_msl_hpa(arr: np.ndarray) -> np.ndarray:
    finite = arr[np.isfinite(arr)]
    if finite.size and float(np.median(finite)) > 2000.0:
        return (arr * 0.01).astype(np.float32)
    return arr.astype(np.float32)


def _load_uv_cube(lv_files: Dict[str, Optional[Path]]) -> Optional[Tuple[np.ndarray, np.ndarray, Dict[str, Any]]]:
    if lv_files["u"] and lv_files["v"]:
        u_rec = read_mbin(lv_files["u"])
        v_rec = read_mbin(lv_files["v"])
        return u_rec["values"], v_rec["values"], u_rec
    if lv_files["ws"] and lv_files["wd"]:
        ws_rec = read_mbin(lv_files["ws"])
        wd_rec = read_mbin(lv_files["wd"])
        rad = wd_rec["values"] * D2R
        u = (-ws_rec["values"] * np.sin(rad)).astype(np.float32)
        v = (-ws_rec["values"] * np.cos(rad)).astype(np.float32)
        return u, v, ws_rec
    return None


# ── Thermodynamics & Grid Utilities ──────────────────────────────────────────

def compute_specific_humidity(temp_c: np.ndarray, rh_pct: np.ndarray, p_hpa: float) -> np.ndarray:
    rh = np.clip(rh_pct, 0.0, 100.0) * 0.01
    es = 6.112 * np.exp((17.67 * temp_c) / (temp_c + 243.5))
    e = np.minimum(p_hpa * 0.98, rh * es)
    denom = np.maximum(1e-6, p_hpa - 0.378 * e)
    return np.maximum(0.0, (0.622 * e) / denom).astype(np.float32)


def compute_theta_e(temp_c: np.ndarray, q_kg_kg: np.ndarray, p_hpa: float) -> np.ndarray:
    tk = temp_c + 273.15
    q = np.where(q_kg_kg > 0.1, q_kg_kg * 0.001, q_kg_kg)
    q = np.maximum(0.0, q)
    r = q / np.maximum(1e-6, 1.0 - q)
    e = (r * p_hpa) / (0.622 + r)
    with np.errstate(divide="ignore", invalid="ignore"):
        denom = 3.5 * np.log(np.maximum(tk, 1.0)) - np.log(np.maximum(e, 1e-9)) - 4.805
        t_l = np.where((e > 1e-6) & (denom > 1.0), np.clip(2840.0 / denom + 55.0, 150.0, tk), tk)
    exp_pow = 0.2854 * (1.0 - 0.28 * r)
    theta_dl = tk * np.power(1000.0 / p_hpa, exp_pow)
    theta_e = theta_dl * np.exp((3.376 / t_l - 0.00254) * (1000.0 * r) * (1.0 + 0.81 * r))
    return np.where(np.isfinite(temp_c) & np.isfinite(q_kg_kg), theta_e, np.nan).astype(np.float32)


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    d_lat = (lat2 - lat1) * D2R
    d_lon = (lon2 - lon1) * D2R
    a = math.sin(d_lat * 0.5) ** 2 + math.cos(lat1 * D2R) * math.cos(lat2 * D2R) * math.sin(d_lon * 0.5) ** 2
    return 2.0 * EARTH_RADIUS_KM * math.asin(min(1.0, math.sqrt(max(0.0, a))))


def downsample_2d(
    src: np.ndarray, lats: np.ndarray, lons: np.ndarray, max_h: int, max_w: int
) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    src_h, src_w = src.shape
    if src_h <= max_h and src_w <= max_w:
        return src.astype(np.float32, copy=True), lats.copy(), lons.copy()
    scale = min(max_h / src_h, max_w / src_w)
    dst_h = max(8, int(round(src_h * scale)))
    dst_w = max(8, int(round(src_w * scale)))
    dst_lats = np.linspace(lats[0], lats[-1], dst_h)
    dst_lons = np.linspace(lons[0], lons[-1], dst_w)
    rf = np.linspace(0, src_h - 1, dst_h)
    cf = np.linspace(0, src_w - 1, dst_w)
    r0 = np.floor(rf).astype(np.int32)
    r1 = np.minimum(src_h - 1, r0 + 1)
    fr = (rf - r0)[:, None]
    c0 = np.floor(cf).astype(np.int32)
    c1 = np.minimum(src_w - 1, c0 + 1)
    fc = (cf - c0)[None, :]
    a = src[np.ix_(r0, c0)]
    b = src[np.ix_(r0, c1)]
    d = src[np.ix_(r1, c0)]
    e = src[np.ix_(r1, c1)]
    out = (a + (b - a) * fc) * (1.0 - fr) + (d + (e - d) * fc) * fr
    return out.astype(np.float32), dst_lats, dst_lons


def smooth_9pt(src: np.ndarray, passes: int = 3) -> np.ndarray:
    cur = np.asarray(src, dtype=np.float32).copy()
    for _ in range(passes):
        p = np.pad(cur, 1, mode="edge")
        valid = np.isfinite(p).astype(np.float32)
        z = np.where(np.isfinite(p), p, 0.0)
        num = (
            4.0 * z[1:-1, 1:-1]
            + 2.0 * (z[:-2, 1:-1] + z[2:, 1:-1] + z[1:-1, :-2] + z[1:-1, 2:])
            + (z[:-2, :-2] + z[:-2, 2:] + z[2:, :-2] + z[2:, 2:])
        )
        den = (
            4.0 * valid[1:-1, 1:-1]
            + 2.0 * (valid[:-2, 1:-1] + valid[2:, 1:-1] + valid[1:-1, :-2] + valid[1:-1, 2:])
            + (valid[:-2, :-2] + valid[:-2, 2:] + valid[2:, :-2] + valid[2:, 2:])
        )
        nxt = np.where(np.isfinite(cur) & (den > 0), num / np.maximum(den, 1e-6), np.nan)
        cur = nxt.astype(np.float32)
    return cur


def encode_raster_grid(
    src: np.ndarray,
    lats: np.ndarray,
    lons: np.ndarray,
    max_h: int = 120,
    max_w: int = 180,
    vmin: float = 0.0,
    vmax: float = 100.0,
    unit: str = "",
) -> Dict[str, Any]:
    ds, d_lats, d_lons = downsample_2d(src, lats, lons, max_h, max_w)
    span = vmax - vmin if vmax > vmin else 1.0
    q = np.clip(np.rint((ds - vmin) * (254.0 / span)), 0, 254)
    u8 = np.where(np.isfinite(ds), q, 255).astype(np.uint8)
    return {
        "width": int(ds.shape[1]),
        "height": int(ds.shape[0]),
        "bounds": [
            round(float(d_lons[0]), 4),
            round(float(d_lats[-1]), 4),
            round(float(d_lons[-1]), 4),
            round(float(d_lats[0]), 4),
        ],
        "min": vmin,
        "max": vmax,
        "unit": unit,
        "nodata": 255,
        "dataB64": base64.b64encode(u8.tobytes()).decode("ascii"),
    }


def _sample_bilinear(grid: np.ndarray, lats: np.ndarray, lons: np.ndarray, lat: float, lon: float) -> float:
    n_lat, n_lon = grid.shape
    north, south = float(lats[0]), float(lats[-1])
    west, east = float(lons[0]), float(lons[-1])
    if lat < south or lat > north or lon < west or lon > east:
        return math.nan
    rf = ((north - lat) / (north - south)) * (n_lat - 1)
    cf = ((lon - west) / (east - west)) * (n_lon - 1)
    r0 = max(0, min(n_lat - 1, int(math.floor(rf))))
    r1 = min(n_lat - 1, r0 + 1)
    c0 = max(0, min(n_lon - 1, int(math.floor(cf))))
    c1 = min(n_lon - 1, c0 + 1)
    fr, fc = rf - r0, cf - c0
    a, b, d, e = float(grid[r0, c0]), float(grid[r0, c1]), float(grid[r1, c0]), float(grid[r1, c1])
    if not (math.isfinite(a) and math.isfinite(b) and math.isfinite(d) and math.isfinite(e)):
        return float(grid[max(0, min(n_lat - 1, round(rf))), max(0, min(n_lon - 1, round(cf)))])
    return (a + (b - a) * fc) * (1.0 - fr) + (d + (e - d) * fc) * fr


# ── Marching Squares, Chaining, Chaikin & Douglas-Peucker ────────────────────

MS_TABLE = [
    [],
    [(3, 2)],
    [(2, 1)],
    [(3, 1)],
    [(0, 1)],
    [(3, 0), (2, 1)],
    [(0, 2)],
    [(3, 0)],
    [(0, 3)],
    [(0, 2)],
    [(0, 1), (3, 2)],
    [(0, 1)],
    [(1, 3)],
    [(1, 2)],
    [(2, 3)],
    [],
]


def extract_ms_segments(
    field: np.ndarray,
    lats: np.ndarray,
    lons: np.ndarray,
    iso: float,
    cell_filter: Optional[Callable[[int, int], bool]] = None,
) -> List[Tuple[Tuple[float, float], Tuple[float, float]]]:
    n_lat, n_lon = field.shape
    segs: List[Tuple[Tuple[float, float], Tuple[float, float]]] = []
    for r in range(n_lat - 1):
        lat_top, lat_bot = float(lats[r]), float(lats[r + 1])
        for c in range(n_lon - 1):
            tl = float(field[r, c])
            tr = float(field[r, c + 1])
            bl = float(field[r + 1, c])
            br = float(field[r + 1, c + 1])
            if not (math.isfinite(tl) and math.isfinite(tr) and math.isfinite(bl) and math.isfinite(br)):
                continue
            mask = (8 if tl >= iso else 0) | (4 if tr >= iso else 0) | (2 if br >= iso else 0) | (1 if bl >= iso else 0)
            if mask == 0 or mask == 15:
                continue
            if cell_filter is not None and not cell_filter(r, c):
                continue
            lon_l, lon_r = float(lons[c]), float(lons[c + 1])

            def interp(edge: int) -> Tuple[float, float]:
                if edge == 0:
                    t = max(0.0, min(1.0, (iso - tl) / ((tr - tl) or 1e-12)))
                    return (lon_l + t * (lon_r - lon_l), lat_top)
                if edge == 1:
                    t = max(0.0, min(1.0, (iso - tr) / ((br - tr) or 1e-12)))
                    return (lon_r, lat_top + t * (lat_bot - lat_top))
                if edge == 2:
                    t = max(0.0, min(1.0, (iso - bl) / ((br - bl) or 1e-12)))
                    return (lon_l + t * (lon_r - lon_l), lat_bot)
                t = max(0.0, min(1.0, (iso - tl) / ((bl - tl) or 1e-12)))
                return (lon_l, lat_top + t * (lat_bot - lat_top))

            pairs = MS_TABLE[mask]
            if mask == 5 or mask == 10:
                avg = 0.25 * (tl + tr + bl + br)
                if mask == 5:
                    pairs = [(3, 0), (2, 1)] if avg >= iso else [(3, 2), (0, 1)]
                else:
                    pairs = [(0, 1), (3, 2)] if avg >= iso else [(0, 3), (1, 2)]
            for e0, e1 in pairs:
                p0, p1 = interp(e0), interp(e1)
                if abs(p0[0] - p1[0]) > 1e-7 or abs(p0[1] - p1[1]) > 1e-7:
                    segs.append((p0, p1))
    return segs


def chain_segments(
    segments: List[Tuple[Tuple[float, float], Tuple[float, float]]], closed_only: bool = False
) -> List[List[Tuple[float, float]]]:
    if not segments:
        return []
    key_of = lambda pt: (round(pt[0] * 10000), round(pt[1] * 10000))
    adj: Dict[Tuple[int, int], List[int]] = {}
    for i, (p0, p1) in enumerate(segments):
        adj.setdefault(key_of(p0), []).append(i)
        adj.setdefault(key_of(p1), []).append(i)

    used = [False] * len(segments)
    polylines: List[List[Tuple[float, float]]] = []

    def extend(chain: List[Tuple[float, float]], at_end: bool) -> None:
        while True:
            tip = chain[-1] if at_end else chain[0]
            prev = chain[-2] if at_end else chain[1]
            k = key_of(tip)
            cands = adj.get(k)
            if not cands:
                break
            dx0, dy0 = tip[0] - prev[0], tip[1] - prev[1]
            norm0 = math.hypot(dx0, dy0) or 1.0
            best_idx = -1
            best_other = None
            best_dot = -2.0
            for si in cands:
                if used[si]:
                    continue
                s0, s1 = segments[si]
                other = s1 if key_of(s0) == k else s0
                dx1, dy1 = other[0] - tip[0], other[1] - tip[1]
                norm1 = math.hypot(dx1, dy1) or 1.0
                dot = (dx0 * dx1 + dy0 * dy1) / (norm0 * norm1)
                if dot > best_dot:
                    best_dot = dot
                    best_idx = si
                    best_other = other
            if best_idx == -1 or (not closed_only and best_dot < -0.5) or best_other is None:
                break
            used[best_idx] = True
            if at_end:
                chain.append(best_other)
            else:
                chain.insert(0, best_other)
            if len(chain) > 3 and key_of(chain[0]) == key_of(chain[-1]):
                break

    for i, (p0, p1) in enumerate(segments):
        if used[i]:
            continue
        used[i] = True
        chain = [p0, p1]
        extend(chain, True)
        if key_of(chain[0]) != key_of(chain[-1]):
            extend(chain, False)
        is_closed = len(chain) >= 4 and key_of(chain[0]) == key_of(chain[-1])
        if closed_only and not is_closed:
            continue
        polylines.append(chain)
    return polylines


def chaikin_smooth(coords: List[Tuple[float, float]], iterations: int = 2, closed: bool = False) -> List[Tuple[float, float]]:
    pts = coords
    for _ in range(iterations):
        if len(pts) < 3:
            break
        out: List[Tuple[float, float]] = []
        if closed:
            n = len(pts) - 1
            for i in range(n):
                a, b = pts[i], pts[(i + 1) % n]
                out.append((0.75 * a[0] + 0.25 * b[0], 0.75 * a[1] + 0.25 * b[1]))
                out.append((0.25 * a[0] + 0.75 * b[0], 0.25 * a[1] + 0.75 * b[1]))
            if out:
                out.append(out[0])
        else:
            out.append(pts[0])
            for i in range(len(pts) - 1):
                a, b = pts[i], pts[i + 1]
                out.append((0.75 * a[0] + 0.25 * b[0], 0.75 * a[1] + 0.25 * b[1]))
                out.append((0.25 * a[0] + 0.75 * b[0], 0.25 * a[1] + 0.75 * b[1]))
            out.append(pts[-1])
        pts = out
    return pts


def simplify_line(pts: List[Tuple[float, float]], tol_deg: float = 0.05) -> List[List[float]]:
    if len(pts) <= 2:
        return [[round(p[0], 3), round(p[1], 3)] for p in pts]
    tol_sq = tol_deg * tol_deg
    keep = [False] * len(pts)
    keep[0] = True
    keep[-1] = True
    stack = [(0, len(pts) - 1)]
    while stack:
        s, e = stack.pop()
        if e - s <= 1:
            continue
        ax, ay = pts[s]
        bx, by = pts[e]
        dx, dy = bx - ax, by - ay
        len_sq = dx * dx + dy * dy
        max_d = 0.0
        idx = -1
        for i in range(s + 1, e):
            t = max(0.0, min(1.0, ((pts[i][0] - ax) * dx + (pts[i][1] - ay) * dy) / len_sq)) if len_sq > 0 else 0.0
            px, py = ax + t * dx, ay + t * dy
            d_sq = (pts[i][0] - px) ** 2 + (pts[i][1] - py) ** 2
            if d_sq > max_d:
                max_d = d_sq
                idx = i
        if max_d > tol_sq and idx != -1:
            keep[idx] = True
            stack.append((s, idx))
            stack.append((idx, e))
    return [[round(pts[i][0], 3), round(pts[i][1], 3)] for i in range(len(pts)) if keep[i]]


def polyline_length_km(coords: List[Any]) -> float:
    return sum(haversine_km(coords[i - 1][1], coords[i - 1][0], coords[i][1], coords[i][0]) for i in range(1, len(coords)))


def polygon_area_approx(ring: List[Tuple[float, float]]) -> float:
    area = 0.0
    for i in range(len(ring) - 1):
        area += ring[i][0] * ring[i + 1][1] - ring[i + 1][0] * ring[i][1]
    return abs(area) * 0.5


# ── 1. Synoptic Fronts (850 hPa theta_e) ─────────────────────────────────────

def compute_fronts_frame(
    scalar: np.ndarray,
    u: np.ndarray,
    v: np.ndarray,
    lats: np.ndarray,
    lons: np.ndarray,
    threshold: float = 3.5,
    v_thresh: float = 1.5,
    min_length_km: float = 250.0,
) -> Dict[str, Any]:
    s_ds, g_lats, g_lons = downsample_2d(scalar, lats, lons, 110, 180)
    u_ds, _, _ = downsample_2d(u, lats, lons, 110, 180)
    v_ds, _, _ = downsample_2d(v, lats, lons, 110, 180)
    H, W = s_ds.shape
    d_lat_deg = abs(float(g_lats[0] - g_lats[-1])) / max(1, H - 1)
    s_passes = max(3, min(10, int(round(2.0 * (0.8 / max(0.2, d_lat_deg)) ** 2))))
    w_passes = max(2, min(6, int(round(s_passes * 0.5))))

    s_sm = smooth_9pt(s_ds, s_passes)
    u_sm = smooth_9pt(u_ds, w_passes)
    v_sm = smooth_9pt(v_ds, w_passes)

    cos_lat = np.maximum(0.15, np.cos(g_lats * D2R))[:, None]
    dx = EARTH_RADIUS_M * cos_lat * np.abs(g_lons[2:] - g_lons[:-2])[None, :] * D2R
    dy = EARTH_RADIUS_M * np.abs(g_lats[:-2] - g_lats[2:])[:, None] * D2R

    dSdx = np.full((H, W), np.nan, dtype=np.float32)
    dSdy = np.full((H, W), np.nan, dtype=np.float32)
    dSdx[1:-1, 1:-1] = (s_sm[1:-1, 2:] - s_sm[1:-1, :-2]) / dx[1:-1, :]
    dSdy[1:-1, 1:-1] = (s_sm[:-2, 1:-1] - s_sm[2:, 1:-1]) / dy[:, :]

    grad_mag = np.hypot(dSdx, dSdy)
    grad100 = grad_mag * 1e5
    nx = np.where(grad_mag > 1e-12, dSdx / np.maximum(grad_mag, 1e-12), np.nan)
    ny = np.where(grad_mag > 1e-12, dSdy / np.maximum(grad_mag, 1e-12), np.nan)

    dudx = (u_sm[1:-1, 2:] - u_sm[1:-1, :-2]) / dx[1:-1, :]
    dudy = (u_sm[:-2, 1:-1] - u_sm[2:, 1:-1]) / dy[:, :]
    dvdx = (v_sm[1:-1, 2:] - v_sm[1:-1, :-2]) / dx[1:-1, :]
    dvdy = (v_sm[:-2, 1:-1] - v_sm[2:, 1:-1]) / dy[:, :]
    fronto3h = np.full((H, W), np.nan, dtype=np.float32)
    gx_i, gy_i, gm_i = dSdx[1:-1, 1:-1], dSdy[1:-1, 1:-1], grad_mag[1:-1, 1:-1]
    fronto3h[1:-1, 1:-1] = np.where(
        gm_i > 1e-12,
        -(gx_i * gx_i * dudx + gx_i * gy_i * (dvdx + dudy) + gy_i * gy_i * dvdy) / np.maximum(gm_i, 1e-12) * 1e5 * 10800.0,
        np.nan,
    )

    dir_deriv = np.full((H, W), np.nan, dtype=np.float32)
    dGdx = (grad100[2:-2, 3:-1] - grad100[2:-2, 1:-3]) / dx[2:-2, 1:-1]
    dGdy = (grad100[1:-3, 2:-2] - grad100[3:-1, 2:-2]) / dy[1:-1, :]
    dir_deriv[2:-2, 2:-2] = (dGdx * nx[2:-2, 2:-2] + dGdy * ny[2:-2, 2:-2]) * 1e5

    ridge_curv = np.full((H, W), np.nan, dtype=np.float32)
    dDdx = (dir_deriv[3:-3, 4:-2] - dir_deriv[3:-3, 2:-4]) / dx[3:-3, 2:-2]
    dDdy = (dir_deriv[2:-4, 3:-3] - dir_deriv[4:-2, 3:-3]) / dy[2:-2, :]
    ridge_curv[3:-3, 3:-3] = dDdx * nx[3:-3, 3:-3] + dDdy * ny[3:-3, 3:-3]

    def cell_ok(r: int, c: int) -> bool:
        if r < 3 or r >= H - 4 or c < 3 or c >= W - 4:
            return False
        g_blk = grad100[r : r + 2, c : c + 2]
        if not np.all(np.isfinite(g_blk)):
            return False
        if float(np.max(g_blk)) < threshold or float(np.mean(g_blk)) < threshold * 0.85:
            return False
        c_blk = ridge_curv[r : r + 2, c : c + 2]
        fin = c_blk[np.isfinite(c_blk)]
        return fin.size > 0 and float(np.sum(fin)) < 0.0

    segs = extract_ms_segments(dir_deriv, g_lats, g_lons, 0.0, cell_ok)
    chains = chain_segments(segs, closed_only=False)

    features: List[Dict[str, Any]] = []
    cold_cnt = warm_cnt = stat_cnt = 0
    peak_grad = 0.0
    peak_fronto = 0.0
    total_len = 0

    for raw_coords in chains:
        if polyline_length_km(raw_coords) < min_length_km:
            continue
        max_g = sum_g = sum_vn = align_score = 0.0
        cnt_g = cnt_vn = 0
        max_f = -1e9
        for i, (lon, lat) in enumerate(raw_coords):
            gv = _sample_bilinear(grad100, g_lats, g_lons, lat, lon)
            gx = _sample_bilinear(dSdx, g_lats, g_lons, lat, lon)
            gy = _sample_bilinear(dSdy, g_lats, g_lons, lat, lon)
            uv = _sample_bilinear(u_sm, g_lats, g_lons, lat, lon)
            vv = _sample_bilinear(v_sm, g_lats, g_lons, lat, lon)
            fv = _sample_bilinear(fronto3h, g_lats, g_lons, lat, lon)
            if math.isfinite(gv):
                max_g = max(max_g, gv)
                sum_g += gv
                cnt_g += 1
            if math.isfinite(fv):
                max_f = max(max_f, fv)
            gn = math.hypot(gx, gy) if (math.isfinite(gx) and math.isfinite(gy)) else 0.0
            if gn > 1e-12:
                nx_v, ny_v = gx / gn, gy / gn
                if math.isfinite(uv) and math.isfinite(vv):
                    sum_vn += uv * nx_v + vv * ny_v
                    cnt_vn += 1
                if i + 1 < len(raw_coords):
                    d_e = (raw_coords[i + 1][0] - lon) * max(0.15, math.cos(lat * D2R))
                    d_n = raw_coords[i + 1][1] - lat
                    align_score += d_n * nx_v + (-d_e) * ny_v

        mean_g = sum_g / cnt_g if cnt_g else 0.0
        if cnt_g == 0 or max_g < threshold or mean_g < threshold * 0.85:
            continue
        smooth_coords = simplify_line(chaikin_smooth(raw_coords, 2, False), 0.05)
        if len(smooth_coords) < 2:
            continue

        mean_vn = sum_vn / cnt_vn if cnt_vn else 0.0
        ftype = "cold" if mean_vn > v_thresh else ("warm" if mean_vn < -v_thresh else "stationary")
        if (ftype == "warm" and align_score > 0) or (ftype != "warm" and align_score < 0):
            smooth_coords = list(reversed(smooth_coords))
        final_len = int(round(polyline_length_km(smooth_coords)))
        if final_len < min_length_km:
            continue

        if ftype == "cold":
            cold_cnt += 1
        elif ftype == "warm":
            warm_cnt += 1
        else:
            stat_cnt += 1
        peak_grad = max(peak_grad, max_g)
        if max_f > -1e8:
            peak_fronto = max(peak_fronto, max_f)
        total_len += final_len

        features.append({
            "type": "Feature",
            "geometry": {"type": "LineString", "coordinates": smooth_coords},
            "properties": {
                "id": f"front-{len(features) + 1}",
                "type": ftype,
                "maxGradK100km": round(max_g, 2),
                "meanGradK100km": round(mean_g, 2),
                "meanVnMs": round(mean_vn, 2),
                "maxFrontogenesis": round(max_f, 2) if max_f > -1e8 else 0.0,
                "lengthKm": final_len,
            },
        })

    fin_g = grad100[np.isfinite(grad100)]
    dom_peak = max(peak_grad, float(np.max(fin_g)) if fin_g.size else 0.0)
    return {
        "summary": {
            "totalFronts": len(features),
            "coldCount": cold_cnt,
            "warmCount": warm_cnt,
            "stationaryCount": stat_cnt,
            "peakGradK100km": round(dom_peak, 2),
            "peakFrontogenesis": round(peak_fronto, 2),
            "totalLengthKm": total_len,
        },
        "geojson": {"type": "FeatureCollection", "features": features},
        "gradGrid": encode_raster_grid(grad100, g_lats, g_lons, 110, 180, 0.0, 16.0, "K/100km"),
    }


# ── 2. Atmospheric River / IVT & 3. Low-Level Jet (shared component helper) ──

def _extract_polygon_and_spine(
    field_sm: np.ndarray,
    labels: np.ndarray,
    lbl: int,
    cells: List[Tuple[int, int]],
    r_min: int,
    r_max: int,
    c_min: int,
    c_max: int,
    lats: np.ndarray,
    lons: np.ndarray,
    threshold: float,
    cen_lat: float,
    cen_lon: float,
    ex: float,
    ey: float,
    s_min: float,
    s_max: float,
    length_km: float,
) -> Optional[Tuple[List[List[float]], List[List[float]]]]:
    n_lat, n_lon = field_sm.shape
    d_lat = abs(float(lats[0] - lats[-1])) / max(1, n_lat - 1)
    d_lon = abs(float(lons[-1] - lons[0])) / max(1, n_lon - 1)
    r0, r1 = max(0, r_min - 1), min(n_lat - 1, r_max + 1)
    c0, c1 = max(0, c_min - 1), min(n_lon - 1, c_max + 1)
    sub_h, sub_w = r1 - r0 + 3, c1 - c0 + 3
    sub_f = np.full((sub_h, sub_w), -50.0, dtype=np.float32)
    sub_lats = np.concatenate(([lats[r0] + d_lat], lats[r0 : r1 + 1], [lats[r1] - d_lat]))
    sub_lons = np.concatenate(([lons[c0] - d_lon], lons[c0 : c1 + 1], [lons[c1] + d_lon]))

    sub_lbl = labels[r0 : r1 + 1, c0 : c1 + 1]
    sub_val = field_sm[r0 : r1 + 1, c0 : c1 + 1]
    sub_f[1:-1, 1:-1] = np.where(
        sub_lbl == lbl,
        np.where(np.isfinite(sub_val), np.maximum(0.05, sub_val - threshold), 0.05),
        np.where(np.isfinite(sub_val), np.minimum(-0.1, sub_val - threshold), -50.0),
    )

    rings = chain_segments(extract_ms_segments(sub_f, sub_lats, sub_lons, 0.0), closed_only=True)
    if not rings:
        return None
    best_ring = max(rings, key=polygon_area_approx)
    sm_ring = chaikin_smooth(best_ring, 1, closed=True)
    simp_ring = simplify_line(sm_ring, 0.05)
    ring_pts = simp_ring if len(simp_ring) >= 4 else [[round(p[0], 3), round(p[1], 3)] for p in sm_ring]
    north_b, south_b = float(lats[0]), float(lats[-1])
    west_b, east_b = float(lons[0]), float(lons[-1])
    clamped = [[round(max(west_b, min(east_b, lo)), 3), round(max(south_b, min(north_b, la)), 3)] for lo, la in ring_pts]
    if len(clamped) < 4:
        return None
    clamped[-1] = clamped[0]

    n_bins = max(5, min(26, int(round(length_km / 120.0))))
    s_span = max(1.0, s_max - s_min)
    cos0 = max(0.15, math.cos(cen_lat * D2R))
    b_lat = np.zeros(n_bins, dtype=np.float64)
    b_lon = np.zeros(n_bins, dtype=np.float64)
    b_w = np.zeros(n_bins, dtype=np.float64)
    for r, c in cells:
        x = (float(lons[c]) - cen_lon) * 111.32 * cos0
        y = (float(lats[r]) - cen_lat) * 111.32
        s = x * ex + y * ey
        b = max(0, min(n_bins - 1, int(math.floor(((s - s_min) / s_span) * n_bins))))
        wt = max(1.0, float(field_sm[r, c])) ** 2
        b_lat[b] += float(lats[r]) * wt
        b_lon[b] += float(lons[c]) * wt
        b_w[b] += wt
    raw_spine = [(float(b_lon[b] / b_w[b]), float(b_lat[b] / b_w[b])) for b in range(n_bins) if b_w[b] > 0]
    if len(raw_spine) >= 3:
        spine_pts = [[round(lo, 3), round(la, 3)] for lo, la in chaikin_smooth(raw_spine, 1, False)]
    else:
        spine_pts = [[round(lo, 3), round(la, 3)] for lo, la in raw_spine]
    return clamped, spine_pts


def analyze_ivt_frame(
    ivt_u: np.ndarray,
    ivt_v: np.ndarray,
    ivt: np.ndarray,
    iwv: np.ndarray,
    lats: np.ndarray,
    lons: np.ndarray,
    threshold: float = 250.0,
    min_length_km: float = 1200.0,
    min_aspect: float = 1.5,
) -> Dict[str, Any]:
    n_lat, n_lon = ivt.shape
    ivt_sm = smooth_9pt(ivt, 1)
    max_ivt = float(np.nanmax(ivt)) if np.any(np.isfinite(ivt)) else 0.0
    max_iwv = float(np.nanmax(iwv)) if np.any(np.isfinite(iwv)) else 0.0

    d_lat = abs(float(lats[0] - lats[-1])) / max(1, n_lat - 1)
    d_lon = abs(float(lons[-1] - lons[0])) / max(1, n_lon - 1)
    row_area = d_lat * 111.32 * (d_lon * 111.32 * np.maximum(0.1, np.cos(lats * D2R)))

    labels = np.zeros((n_lat, n_lon), dtype=np.int32)
    next_lbl = 0
    comps = []
    for r in range(n_lat):
        for c in range(n_lon):
            if labels[r, c] != 0 or not (math.isfinite(float(ivt_sm[r, c])) and ivt_sm[r, c] >= threshold):
                continue
            next_lbl += 1
            q = deque([(r, c)])
            labels[r, c] = next_lbl
            cells: List[Tuple[int, int]] = []
            r_min = r_max = r
            c_min = c_max = c
            c_max_ivt = c_sum_ivt = c_max_iwv = area_km2 = w_lat = w_lon = w_sum = 0.0
            p_lat, p_lon = float(lats[r]), float(lons[c])
            while q:
                cr, cc = q.popleft()
                cells.append((cr, cc))
                r_min, r_max = min(r_min, cr), max(r_max, cr)
                c_min, c_max = min(c_min, cc), max(c_max, cc)
                rv = float(ivt[cr, cc]) if math.isfinite(float(ivt[cr, cc])) else float(ivt_sm[cr, cc])
                rw = float(iwv[cr, cc]) if math.isfinite(float(iwv[cr, cc])) else 0.0
                if rv > c_max_ivt:
                    c_max_ivt, p_lat, p_lon = rv, float(lats[cr]), float(lons[cc])
                if rw > c_max_iwv:
                    c_max_iwv = rw
                c_sum_ivt += rv
                area_km2 += float(row_area[cr])
                w_lat += float(lats[cr]) * rv
                w_lon += float(lons[cc]) * rv
                w_sum += rv
                for dr in (-1, 0, 1):
                    nr = cr + dr
                    if nr < 0 or nr >= n_lat:
                        continue
                    for dc in (-1, 0, 1):
                        if dr == 0 and dc == 0:
                            continue
                        nc = cc + dc
                        if 0 <= nc < n_lon and labels[nr, nc] == 0 and math.isfinite(float(ivt_sm[nr, nc])) and ivt_sm[nr, nc] >= threshold:
                            labels[nr, nc] = next_lbl
                            q.append((nr, nc))
            if len(cells) >= 8:
                comps.append((next_lbl, cells, r_min, r_max, c_min, c_max, c_max_ivt, c_sum_ivt / len(cells), c_max_iwv, p_lat, p_lon, area_km2, w_lat / (w_sum or 1.0), w_lon / (w_sum or 1.0)))

    comps.sort(key=lambda x: x[6], reverse=True)
    ar_rank = {"AR1": 1, "AR2": 2, "AR3": 3, "AR4": 4, "AR5": 5}
    plumes, spines = [], []
    peak_cat = None
    longest_km = 0

    for lbl, cells, r_min, r_max, c_min, c_max, c_max_ivt, c_mean_ivt, c_max_iwv, p_lat, p_lon, area_km2, cen_lat, cen_lon in comps:
        cos0 = max(0.15, math.cos(cen_lat * D2R))
        cxx = cxy = cyy = w_tot = 0.0
        for r, c in cells:
            x = (float(lons[c]) - cen_lon) * 111.32 * cos0
            y = (float(lats[r]) - cen_lat) * 111.32
            wt = max(1.0, float(ivt_sm[r, c]))
            cxx += wt * x * x
            cxy += wt * x * y
            cyy += wt * y * y
            w_tot += wt
        theta = 0.5 * math.atan2(2.0 * cxy / w_tot, (cxx - cyy) / w_tot)
        ex, ey = math.cos(theta), math.sin(theta)
        s_min, s_max = 1e18, -1e18
        p_a = p_b = cells[0]
        for r, c in cells:
            s = (float(lons[c]) - cen_lon) * 111.32 * cos0 * ex + (float(lats[r]) - cen_lat) * 111.32 * ey
            if s < s_min:
                s_min, p_a = s, (r, c)
            if s > s_max:
                s_max, p_b = s, (r, c)
        length_km = max(s_max - s_min, haversine_km(float(lats[p_a[0]]), float(lons[p_a[1]]), float(lats[p_b[0]]), float(lons[p_b[1]])))
        mean_w_km = area_km2 / max(1.0, length_km)
        aspect = length_km / max(1.0, mean_w_km)
        if length_km < min_length_km or aspect < min_aspect:
            continue
        geom = _extract_polygon_and_spine(ivt_sm, labels, lbl, cells, r_min, r_max, c_min, c_max, lats, lons, threshold, cen_lat, cen_lon, ex, ey, s_min, s_max, length_km)
        if not geom:
            continue
        ring, spine = geom
        cat = "AR5" if c_max_ivt >= 1250 else ("AR4" if c_max_ivt >= 1000 else ("AR3" if c_max_ivt >= 750 else ("AR2" if c_max_ivt >= 500 else "AR1")))
        pid = f"ar-{len(plumes) + 1}"
        r_len = int(round(length_km))
        if peak_cat is None or ar_rank[cat] > ar_rank[peak_cat]:
            peak_cat = cat
        longest_km = max(longest_km, r_len)
        plumes.append({
            "type": "Feature",
            "geometry": {"type": "Polygon", "coordinates": [ring]},
            "properties": {
                "id": pid,
                "maxIvt": round(c_max_ivt, 1),
                "meanIvt": round(c_mean_ivt, 1),
                "maxIwv": round(c_max_iwv, 1),
                "lengthKm": r_len,
                "meanWidthKm": int(round(mean_w_km)),
                "aspectRatio": round(aspect, 2),
                "category": cat,
                "peakLat": round(p_lat, 2),
                "peakLon": round(p_lon, 2),
            },
        })
        if len(spine) >= 2:
            spines.append({
                "type": "Feature",
                "geometry": {"type": "LineString", "coordinates": spine},
                "properties": {
                    "id": pid,
                    "category": cat,
                    "maxIvt": round(c_max_ivt, 1),
                    "lengthKm": r_len,
                    "peakLat": round(p_lat, 2),
                    "peakLon": round(p_lon, 2),
                },
            })

    step_r = max(1, int(round(2.5 / d_lat)))
    step_c = max(1, int(round(2.5 / d_lon)))
    vectors = []
    for r in range(step_r // 2, n_lat, step_r):
        for c in range(step_c // 2, n_lon, step_c):
            mag = float(ivt[r, c])
            if not math.isfinite(mag) or mag < 150.0:
                continue
            uv, vv = float(ivt_u[r, c]), float(ivt_v[r, c])
            if math.isfinite(uv) and math.isfinite(vv):
                vectors.append({"lat": round(float(lats[r]), 2), "lon": round(float(lons[c]), 2), "u": round(uv, 1), "v": round(vv, 1), "mag": round(mag, 1)})

    return {
        "summary": {"maxIvt": round(max_ivt, 1), "maxIwv": round(max_iwv, 1), "plumeCount": len(plumes), "peakCategory": peak_cat, "longestArKm": longest_km},
        "plumes": {"type": "FeatureCollection", "features": plumes},
        "spines": {"type": "FeatureCollection", "features": spines},
        "vectors": vectors,
        "ivtGrid": encode_raster_grid(ivt, lats, lons, 120, 180, 0.0, 1200.0, "kg m⁻¹ s⁻¹"),
        "iwvGrid": encode_raster_grid(iwv, lats, lons, 120, 180, 0.0, 80.0, "mm"),
    }


def analyze_llj_frame(
    u: np.ndarray,
    v: np.ndarray,
    u500: Optional[np.ndarray],
    v500: Optional[np.ndarray],
    lats: np.ndarray,
    lons: np.ndarray,
    threshold: float = 12.0,
    min_length_km: float = 600.0,
) -> Dict[str, Any]:
    n_lat, n_lon = u.shape
    spd = np.hypot(u, v).astype(np.float32)
    shear = (spd - np.hypot(u500, v500)).astype(np.float32) if (u500 is not None and v500 is not None) else np.full_like(spd, np.nan)
    spd_sm = smooth_9pt(spd, 1)
    max_w = float(np.nanmax(spd)) if np.any(np.isfinite(spd)) else 0.0
    sh_mask = np.isfinite(shear) & (spd >= threshold)
    peak_sh = float(np.max(shear[sh_mask])) if np.any(sh_mask) else None

    d_lat = abs(float(lats[0] - lats[-1])) / max(1, n_lat - 1)
    d_lon = abs(float(lons[-1] - lons[0])) / max(1, n_lon - 1)

    labels = np.zeros((n_lat, n_lon), dtype=np.int32)
    next_lbl = 0
    comps = []
    for r in range(n_lat):
        for c in range(n_lon):
            if labels[r, c] != 0 or not (math.isfinite(float(spd_sm[r, c])) and spd_sm[r, c] >= threshold):
                continue
            next_lbl += 1
            q = deque([(r, c)])
            labels[r, c] = next_lbl
            cells: List[Tuple[int, int]] = []
            r_min = r_max = r
            c_min = c_max = c
            c_max_w = c_sum_w = w_lat = w_lon = w_sum = 0.0
            c_max_sh = -1e9
            p_lat, p_lon = float(lats[r]), float(lons[c])
            while q:
                cr, cc = q.popleft()
                cells.append((cr, cc))
                r_min, r_max = min(r_min, cr), max(r_max, cr)
                c_min, c_max = min(c_min, cc), max(c_max, cc)
                rw = float(spd[cr, cc]) if math.isfinite(float(spd[cr, cc])) else float(spd_sm[cr, cc])
                rsh = float(shear[cr, cc])
                if rw > c_max_w:
                    c_max_w, p_lat, p_lon = rw, float(lats[cr]), float(lons[cc])
                if math.isfinite(rsh) and rsh > c_max_sh:
                    c_max_sh = rsh
                c_sum_w += rw
                w_lat += float(lats[cr]) * rw
                w_lon += float(lons[cc]) * rw
                w_sum += rw
                for dr in (-1, 0, 1):
                    nr = cr + dr
                    if nr < 0 or nr >= n_lat:
                        continue
                    for dc in (-1, 0, 1):
                        if dr == 0 and dc == 0:
                            continue
                        nc = cc + dc
                        if 0 <= nc < n_lon and labels[nr, nc] == 0 and math.isfinite(float(spd_sm[nr, nc])) and spd_sm[nr, nc] >= threshold:
                            labels[nr, nc] = next_lbl
                            q.append((nr, nc))
            if len(cells) >= 6:
                comps.append((next_lbl, cells, r_min, r_max, c_min, c_max, c_max_w, c_sum_w / len(cells), c_max_sh if c_max_sh > -1e8 else None, p_lat, p_lon, w_lat / (w_sum or 1.0), w_lon / (w_sum or 1.0)))

    comps.sort(key=lambda x: x[6], reverse=True)
    tier_rank = {"Moderate": 1, "Strong": 2, "Severe": 3}
    cores, spines = [], []
    peak_tier = None
    longest_km = 0

    for lbl, cells, r_min, r_max, c_min, c_max, c_max_w, c_mean_w, c_max_sh, p_lat, p_lon, cen_lat, cen_lon in comps:
        cos0 = max(0.15, math.cos(cen_lat * D2R))
        cxx = cxy = cyy = w_tot = 0.0
        for r, c in cells:
            x = (float(lons[c]) - cen_lon) * 111.32 * cos0
            y = (float(lats[r]) - cen_lat) * 111.32
            wt = max(1.0, float(spd_sm[r, c]))
            cxx += wt * x * x
            cxy += wt * x * y
            cyy += wt * y * y
            w_tot += wt
        theta = 0.5 * math.atan2(2.0 * cxy / w_tot, (cxx - cyy) / w_tot)
        ex, ey = math.cos(theta), math.sin(theta)
        s_min, s_max = 1e18, -1e18
        p_a = p_b = cells[0]
        for r, c in cells:
            s = (float(lons[c]) - cen_lon) * 111.32 * cos0 * ex + (float(lats[r]) - cen_lat) * 111.32 * ey
            if s < s_min:
                s_min, p_a = s, (r, c)
            if s > s_max:
                s_max, p_b = s, (r, c)
        length_km = max(s_max - s_min, haversine_km(float(lats[p_a[0]]), float(lons[p_a[1]]), float(lats[p_b[0]]), float(lons[p_b[1]])))
        if length_km < min_length_km:
            continue
        geom = _extract_polygon_and_spine(spd_sm, labels, lbl, cells, r_min, r_max, c_min, c_max, lats, lons, threshold, cen_lat, cen_lon, ex, ey, s_min, s_max, length_km)
        if not geom:
            continue
        ring, spine = geom
        tier = "Severe" if c_max_w >= 20.0 else ("Strong" if c_max_w >= 15.0 else "Moderate")
        cid = f"llj-{len(cores) + 1}"
        r_len = int(round(length_km))
        if peak_tier is None or tier_rank[tier] > tier_rank[peak_tier]:
            peak_tier = tier
        longest_km = max(longest_km, r_len)
        cores.append({
            "type": "Feature",
            "geometry": {"type": "Polygon", "coordinates": [ring]},
            "properties": {
                "id": cid,
                "maxWindMs": round(c_max_w, 1),
                "maxWindKt": round(c_max_w * MS_TO_KT, 1),
                "meanWindMs": round(c_mean_w, 1),
                "maxShearMs": round(c_max_sh, 1) if c_max_sh is not None else None,
                "lengthKm": r_len,
                "tier": tier,
                "peakLat": round(p_lat, 2),
                "peakLon": round(p_lon, 2),
            },
        })
        if len(spine) >= 2:
            spines.append({
                "type": "Feature",
                "geometry": {"type": "LineString", "coordinates": spine},
                "properties": {
                    "id": cid,
                    "tier": tier,
                    "maxWindMs": round(c_max_w, 1),
                    "maxWindKt": round(c_max_w * MS_TO_KT, 1),
                    "lengthKm": r_len,
                },
            })

    step_r = max(1, int(round(2.5 / d_lat)))
    step_c = max(1, int(round(2.5 / d_lon)))
    vectors = []
    for r in range(step_r // 2, n_lat, step_r):
        for c in range(step_c // 2, n_lon, step_c):
            mag = float(spd[r, c])
            if not math.isfinite(mag) or mag < 10.0:
                continue
            uv, vv, shv = float(u[r, c]), float(v[r, c]), float(shear[r, c])
            if math.isfinite(uv) and math.isfinite(vv):
                vectors.append({
                    "lat": round(float(lats[r]), 2),
                    "lon": round(float(lons[c]), 2),
                    "u": round(uv, 1),
                    "v": round(vv, 1),
                    "mag": round(mag, 1),
                    "shear": round(shv, 1) if math.isfinite(shv) else None,
                })

    return {
        "summary": {
            "maxWindMs": round(max_w, 1),
            "maxWindKt": round(max_w * MS_TO_KT, 1),
            "coreCount": len(cores),
            "peakTier": peak_tier,
            "longestLljKm": longest_km,
            "peakShearMs": round(peak_sh, 1) if peak_sh is not None else None,
        },
        "cores": {"type": "FeatureCollection", "features": cores},
        "spines": {"type": "FeatureCollection", "features": spines},
        "vectors": vectors,
        "lljGrid": encode_raster_grid(spd, lats, lons, 120, 180, 0.0, 35.0, "m/s"),
    }


# ── 4. Cyclone Auto-Track (MSLP + 10m Wind) ──────────────────────────────────

def _imd_category(max_wind_ms: Optional[float]) -> str:
    if max_wind_ms is None or not math.isfinite(max_wind_ms):
        return "Low Pressure Area"
    kt = max_wind_ms * MS_TO_KT
    if kt >= 120:
        return "Super Cyclonic Storm"
    if kt >= 90:
        return "Extremely Severe CS"
    if kt >= 64:
        return "Very Severe CS"
    if kt >= 48:
        return "Severe Cyclonic Storm"
    if kt >= 34:
        return "Cyclonic Storm"
    if kt >= 28:
        return "Deep Depression"
    if kt >= 17:
        return "Depression"
    return "Low Pressure Area"


def compute_cyclone_tracks(data_dir: Path) -> Optional[Dict[str, Any]]:
    sfc = discover_surface_files(data_dir)
    if not sfc["msl"]:
        return None
    msl_rec = read_mbin(sfc["msl"])
    msl = _normalize_msl_hpa(msl_rec["values"])
    lats, lons, times = msl_rec["lats"], msl_rec["lons"], msl_rec["times"]
    n_t, n_lat, n_lon = msl.shape

    ws10 = None
    if sfc["ws10"]:
        ws10 = read_mbin(sfc["ws10"])["values"]
    elif sfc["u10"] and sfc["v10"]:
        u10 = read_mbin(sfc["u10"])["values"]
        v10 = read_mbin(sfc["v10"])["values"]
        ws10 = np.hypot(u10, v10).astype(np.float32)

    # Find deepest MSLP center at frame 0 (excluding outer 2-cell border)
    f0 = msl[0, 2:-2, 2:-2]
    if not np.any(np.isfinite(f0)):
        return None
    idx0 = int(np.nanargmin(f0))
    cur_r, cur_c = (idx0 // f0.shape[1]) + 2, (idx0 % f0.shape[1]) + 2
    d_lat = abs(float(lats[0] - lats[-1])) / max(1, n_lat - 1)
    d_lon = abs(float(lons[-1] - lons[0])) / max(1, n_lon - 1)
    rad_r = max(3, int(round(4.5 / d_lat)))
    rad_c = max(3, int(round(4.5 / d_lon)))

    track = []
    min_p_global = 1e9
    max_w_global = 0.0
    for t in range(n_t):
        r0, r1 = max(1, cur_r - rad_r), min(n_lat - 1, cur_r + rad_r + 1)
        c0, c1 = max(1, cur_c - rad_c), min(n_lon - 1, cur_c + rad_c + 1)
        win = msl[t, r0:r1, c0:c1]
        if not np.any(np.isfinite(win)):
            continue
        loc = int(np.nanargmin(win))
        cur_r, cur_c = r0 + (loc // win.shape[1]), c0 + (loc % win.shape[1])
        c_lat, c_lon = float(lats[cur_r]), float(lons[cur_c])
        min_p = float(msl[t, cur_r, cur_c])
        min_p_global = min(min_p_global, min_p)

        # 0-500 km radial bins (25 km width -> 20 bins)
        max_w = None
        rmw_km = None
        if ws10 is not None and ws10.shape[1:] == (n_lat, n_lon):
            wr0, wr1 = max(0, cur_r - int(round(4.5 / d_lat))), min(n_lat, cur_r + int(round(4.5 / d_lat)) + 1)
            wc0, wc1 = max(0, cur_c - int(round(4.5 / d_lon))), min(n_lon, cur_c + int(round(4.5 / d_lon)) + 1)
            sub_w = ws10[min(t, ws10.shape[0] - 1), wr0:wr1, wc0:wc1]
            if np.any(np.isfinite(sub_w)):
                wloc = int(np.nanargmax(sub_w))
                wr_m, wc_m = wr0 + (wloc // sub_w.shape[1]), wc0 + (wloc % sub_w.shape[1])
                max_w = float(sub_w.flat[wloc])
                rmw_km = round(haversine_km(c_lat, c_lon, float(lats[wr_m]), float(lons[wc_m])), 1)
                max_w_global = max(max_w_global, max_w)

        track.append({
            "t": times[t],
            "lat": round(c_lat, 3),
            "lon": round(c_lon, 3),
            "minPressureHpa": round(min_p, 2),
            "maxWindMs": round(max_w, 2) if max_w is not None else None,
            "maxWindKt": round(max_w * MS_TO_KT, 1) if max_w is not None else None,
            "rmwKm": rmw_km,
            "category": _imd_category(max_w),
        })

    return {
        "supported": True,
        "autoFound": True,
        "times": times,
        "track": track,
        "summary": {
            "minPressureHpa": round(min_p_global, 2) if min_p_global < 1e8 else None,
            "maxWindMs": round(max_w_global, 2) if max_w_global > 0 else None,
            "maxWindKt": round(max_w_global * MS_TO_KT, 1) if max_w_global > 0 else None,
            "peakCategory": _imd_category(max_w_global if max_w_global > 0 else None),
        },
    }


# ── Main Orchestrator ────────────────────────────────────────────────────────

def run_pipeline(data_dir: Path) -> None:
    t0 = time.time()
    out_dir = data_dir / "derived"
    out_dir.mkdir(parents=True, exist_ok=True)
    # clear previous derived outputs so stale products never survive a partial run
    for stale in (
        "ivt.mbin", "iwv.mbin", "theta_e_850.mbin",
        "ivt_ar.json", "fronts_850.json", "cyclone_tracks.json", "llj_850.json",
    ):
        try:
            (out_dir / stale).unlink()
        except FileNotFoundError:
            pass
    print(f"[compute_derived] scanning {data_dir} -> {out_dir}")

    # 1. 850 hPa theta_e (.mbin) + Fronts (fronts_850.json) + LLJ (llj_850.json)
    lv850 = discover_level_files(data_dir, 850)
    lv500 = discover_level_files(data_dir, 500)
    uv850 = _load_uv_cube(lv850)
    uv500 = _load_uv_cube(lv500)

    if lv850["t"] and (lv850["q"] or lv850["rh"]):
        t_rec = read_mbin(lv850["t"])
        t850 = _normalize_temp_c(t_rec["values"])
        if lv850["q"]:
            q850 = read_mbin(lv850["q"])["values"]
        else:
            rh850 = read_mbin(lv850["rh"])["values"]
            q850 = compute_specific_humidity(t850, rh850, 850.0)
        te850 = compute_theta_e(t850, q850, 850.0)
        write_mbin_file(out_dir / "theta_e_850.mbin", te850, t_rec["lats"], t_rec["lons"], t_rec["times"], "K")
        print(f"  wrote derived/theta_e_850.mbin ({te850.shape})")

        if uv850 is not None:
            u850, v850, _ = uv850
            frames = []
            for ti in range(t_rec["nT"]):
                fr = compute_fronts_frame(te850[ti], u850[min(ti, u850.shape[0] - 1)], v850[min(ti, v850.shape[0] - 1)], t_rec["lats"], t_rec["lons"])
                frames.append({"timeIndex": ti, "validTimeMs": t_rec["times"][ti], **fr})
            (out_dir / "fronts_850.json").write_text(json.dumps({
                "version": 1,
                "level": 850,
                "basis": "theta_e",
                "threshold": 3.5,
                "vThresh": 1.5,
                "minLengthKm": 250,
                "orientationConvention": "right-hand-propagation",
                "times": t_rec["times"],
                "frames": frames,
            }, separators=(",", ":")), encoding="utf-8")
            print(f"  wrote derived/fronts_850.json ({len(frames)} frames)")

    if uv850 is not None:
        u850, v850, rec850 = uv850
        u500 = uv500[0] if uv500 is not None else None
        v500 = uv500[1] if uv500 is not None else None
        llj_frames = []
        for ti in range(rec850["nT"]):
            u_ds, d_lats, d_lons = downsample_2d(u850[ti], rec850["lats"], rec850["lons"], 120, 180)
            v_ds, _, _ = downsample_2d(v850[ti], rec850["lats"], rec850["lons"], 120, 180)
            u5_ds = downsample_2d(u500[min(ti, u500.shape[0] - 1)], rec850["lats"], rec850["lons"], 120, 180)[0] if u500 is not None else None
            v5_ds = downsample_2d(v500[min(ti, v500.shape[0] - 1)], rec850["lats"], rec850["lons"], 120, 180)[0] if v500 is not None else None
            fr = analyze_llj_frame(u_ds, v_ds, u5_ds, v5_ds, d_lats, d_lons)
            llj_frames.append({"timeIndex": ti, "validTimeMs": rec850["times"][ti], **fr})
        (out_dir / "llj_850.json").write_text(json.dumps({
            "version": 1,
            "level": 850,
            "threshold": 12,
            "requireShear": False,
            "minLengthKm": 600,
            "times": rec850["times"],
            "frames": llj_frames,
        }, separators=(",", ":")), encoding="utf-8")
        print(f"  wrote derived/llj_850.json ({len(llj_frames)} frames)")

    # 2. IVT & IWV (.mbin) + AR Plumes (ivt_ar.json)
    ivt_levels = [1000, 925, 850, 700, 600, 500, 400, 300]
    loaded_ivt = []
    all_q = True
    for p in ivt_levels:
        lf = discover_level_files(data_dir, p)
        uv = _load_uv_cube(lf)
        if uv is None:
            continue
        if lf["q"]:
            q_arr = read_mbin(lf["q"])["values"]
        elif lf["t"] and lf["rh"]:
            all_q = False
            q_arr = compute_specific_humidity(_normalize_temp_c(read_mbin(lf["t"])["values"]), read_mbin(lf["rh"])["values"], float(p))
        else:
            continue
        loaded_ivt.append((p, q_arr, uv[0], uv[1], uv[2]))

    if len(loaded_ivt) >= 2:
        ref = loaded_ivt[0][4]
        n_t, n_lat, n_lon = ref["nT"], ref["nLat"], ref["nLon"]
        ivt_u = np.zeros((n_t, n_lat, n_lon), dtype=np.float32)
        ivt_v = np.zeros((n_t, n_lat, n_lon), dtype=np.float32)
        iwv = np.zeros((n_t, n_lat, n_lon), dtype=np.float32)
        loaded_ivt.sort(key=lambda x: x[0], reverse=True)
        for k in range(len(loaded_ivt) - 1):
            p0, q0, u0, v0, _ = loaded_ivt[k]
            p1, q1, u1, v1, _ = loaded_ivt[k + 1]
            half_dp_g = 0.5 * (p0 - p1) * 100.0 * INV_G
            ivt_u += (q0 * u0 + q1 * u1) * half_dp_g
            ivt_v += (q0 * v0 + q1 * v1) * half_dp_g
            iwv += (q0 + q1) * half_dp_g
        ivt_mag = np.hypot(ivt_u, ivt_v).astype(np.float32)
        write_mbin_file(out_dir / "ivt.mbin", ivt_mag, ref["lats"], ref["lons"], ref["times"], "kg m^-1 s^-1")
        write_mbin_file(out_dir / "iwv.mbin", iwv, ref["lats"], ref["lons"], ref["times"], "mm")
        print(f"  wrote derived/ivt.mbin & derived/iwv.mbin ({ivt_mag.shape}, {len(loaded_ivt)} levels)")

        ivt_frames = []
        for ti in range(n_t):
            iu_ds, d_lats, d_lons = downsample_2d(ivt_u[ti], ref["lats"], ref["lons"], 120, 180)
            iv_ds, _, _ = downsample_2d(ivt_v[ti], ref["lats"], ref["lons"], 120, 180)
            im_ds, _, _ = downsample_2d(ivt_mag[ti], ref["lats"], ref["lons"], 120, 180)
            iw_ds, _, _ = downsample_2d(iwv[ti], ref["lats"], ref["lons"], 120, 180)
            fr = analyze_ivt_frame(iu_ds, iv_ds, im_ds, iw_ds, d_lats, d_lons)
            ivt_frames.append({"timeIndex": ti, "validTimeMs": ref["times"][ti], **fr})
        (out_dir / "ivt_ar.json").write_text(json.dumps({
            "version": 1,
            "levelsUsed": [x[0] for x in loaded_ivt],
            "humiditySource": "q" if all_q else "rh",
            "threshold": 250,
            "minLengthKm": 1200,
            "minAspectRatio": 1.5,
            "times": ref["times"],
            "frames": ivt_frames,
        }, separators=(",", ":")), encoding="utf-8")
        print(f"  wrote derived/ivt_ar.json ({len(ivt_frames)} frames)")

    # 3. Cyclone auto-track (cyclone_tracks.json)
    cy = compute_cyclone_tracks(data_dir)
    if cy is not None:
        (out_dir / "cyclone_tracks.json").write_text(json.dumps(cy, separators=(",", ":")), encoding="utf-8")
        print(f"  wrote derived/cyclone_tracks.json ({len(cy['track'])} timesteps)")

    print(f"[compute_derived] finished in {time.time() - t0:.1f}s")


def main() -> None:
    if len(sys.argv) < 2:
        print("Usage: python compute_derived.py <DATA_DIR>  (e.g. python compute_derived.py UKMO)")
        sys.exit(1)
    data_dir = Path(sys.argv[1]).resolve()
    if not data_dir.is_dir():
        print(f"Error: data directory not found: {data_dir}")
        sys.exit(1)
    run_pipeline(data_dir)


if __name__ == "__main__":
    main()

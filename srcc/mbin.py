"""mbin.py - single-file chunked binary format for gridded weather fields.

One field (e.g. AIFS/rf.mbin, UKMO/p850/t850.mbin) is a single file:

    [ 4096-byte JSON header (space padded) ]
    [ zlib(JSON meta: name, dims, shape, time, lat, lon, attrs) ]
    [ uint32 LE offset table: nChunks x (offset, length) ]
    [ zlib uint16 chunks, shape (timeChunk, tileY, tileX) ]

Chunk order is (time block, tile row, tile col). Values are linearly
quantised per field with `scale`/`offset`; 65535 is the NaN fill sentinel.

Writer API:
    write_mbin(da, path, tile=64, time_chunk=1)     # xarray.DataArray
    write_mbin_arrays(values, path, ...)            # (T,H,W) numpy array
    convert_json_base(base, out_path=None)          # published JSON -> .mbin

CLI:
    python mbin.py convert MODEL/file.mbin MODEL/file
    (base is the path without .json/.mbin; manifest parts are merged)
"""
import json
import os
import struct
import sys
import zlib

import numpy as np

MAGIC = "MBIN1"
VERSION = 1
HEADER_BYTES = 4096
DEFAULT_TILE = 64
DEFAULT_TIME_CHUNK = 1
FILL = 65535
LEVELS = 65534


def _jsonable(obj):
    if isinstance(obj, dict):
        return {str(k): _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_jsonable(v) for v in obj]
    if isinstance(obj, np.ndarray):
        return [_jsonable(v) for v in obj.tolist()]
    if isinstance(obj, (np.floating, float)):
        v = float(obj)
        return v if np.isfinite(v) else None
    if isinstance(obj, (np.integer, int)) and not isinstance(obj, bool):
        return int(obj)
    if isinstance(obj, (np.bool_, bool)):
        return bool(obj)
    if isinstance(obj, (np.datetime64,)):
        return str(obj)
    if hasattr(obj, "isoformat"):
        try:
            return obj.isoformat()
        except Exception:
            pass
    return obj if isinstance(obj, (str, type(None))) else str(obj)


def _iso(v):
    """Normalise coordinate values (datetimes, numbers or strings) to strings."""
    if isinstance(v, np.ndarray):
        vals = v.ravel()
    elif isinstance(v, (list, tuple)):
        vals = v
    else:
        vals = [v]
    out = []
    for x in vals:
        if isinstance(x, np.datetime64):
            out.append(np.datetime_as_string(x, unit="s"))
        elif hasattr(x, "strftime"):
            out.append(x.strftime("%Y-%m-%dT%H:%M:%S"))
        else:
            s = str(x)
            # numpy datetime64 turned into an int ns value by .tolist()
            if isinstance(x, (int, np.integer)) and abs(int(x)) > 10**14:
                try:
                    out.append(str(np.datetime64(int(x), "ns").astype("datetime64[s]")))
                    continue
                except Exception:
                    pass
            out.append(s)
    return out


def _find_dim(dims, names):
    for i, d in enumerate(dims):
        if str(d).lower() in names:
            return i
    return None


def _coords_values(da, name, default=None):
    coords = getattr(da, "coords", {})
    if name in coords:
        try:
            return coords[name].values
        except Exception:
            return np.asarray(coords[name])
    return default


def _time_values(da, time_dim, T):
    """Pick the time coordinate values for a field.

    cfgrib datasets carry both a `valid_time` (real forecast timestamps, the
    UTC ISO axis the viewer plots) and a `step` timedelta; prefer valid_time
    or a datetime `time`, and convert timedelta steps using the reference time.
    Numeric/string `time` coords (e.g. GFS forecast hours) pass through.
    """
    coords = da.coords
    for cand in ("valid_time", "time"):
        if cand not in coords:
            continue
        v = np.asarray(coords[cand].values)
        if v.size == T and v.dtype.kind in ("M", "U", "S", "O"):
            return v
    v = None
    if time_dim in coords:
        v = np.asarray(coords[time_dim].values)
        if v.size != T:
            v = None
    if v is not None and v.dtype.kind == "m":
        ref = None
        for rc in ("time", "forecast_reference_time"):
            if rc in coords:
                rv = np.asarray(coords[rc].values)
                if rv.size == 1:
                    ref = rv.ravel()[0]
                    break
        if ref is not None:
            try:
                r64 = np.datetime64(ref, "ns")
                return np.array([r64 + np.timedelta64(x, "ns") for x in v.ravel()],
                                dtype="datetime64[ns]")
            except Exception:
                pass
        return np.array([str(float(x) / 1e9) for x in v.ravel()], dtype="U")
    return v


def write_mbin(da, path, tile=DEFAULT_TILE, time_chunk=DEFAULT_TIME_CHUNK):
    """Write an xarray.DataArray to a single .mbin file."""
    dims = [str(d) for d in da.dims]
    lat_i = _find_dim(dims, {"latitude", "lat"})
    lon_i = _find_dim(dims, {"longitude", "lon"})
    if lat_i is None or lon_i is None:
        raise ValueError(f"{path}: no latitude/longitude dim in {dims}")
    latname, lonname = dims[lat_i], dims[lon_i]
    extra = [d for d in dims if d not in (latname, lonname)]

    # remember a scalar time coordinate (single-step files e.g. ARPEGE rf)
    scalar_time = None
    for c in ("valid_time", "time", "step"):
        if c in da.coords and np.asarray(da[c].values).size == 1:
            scalar_time = _iso(da[c].values)[0]
            break

    time_dim = next((d for d in ("valid_time", "time", "step") if d in extra), None)
    if time_dim is None:
        time_dim = next((d for d in extra if da.sizes[d] > 1), None)
    if time_dim is None and extra:
        time_dim = extra[0]

    # collapse any non-time extra dimensions (e.g. a single pressure level)
    sel = {d: 0 for d in extra if d != time_dim and da.sizes[d] > 1}
    if sel:
        da = da.isel(sel)
    if time_dim is None:
        da = da.expand_dims(time=1)
        time_dim = "time"
        if scalar_time is not None:
            da = da.assign_coords(time=[scalar_time])
    # squeeze leftover length-1 non-spatial dims
    for d in [d for d in da.dims
              if str(d) not in (time_dim, latname, lonname) and da.sizes[d] == 1]:
        da = da.isel({d: 0})
    da = da.transpose(time_dim, latname, lonname)
    vals = np.asarray(da.values, dtype=np.float64)
    T, H, W = vals.shape

    lat = np.asarray(da[latname].values).tolist()
    lon = np.asarray(da[lonname].values).tolist()
    tvals = _time_values(da, time_dim, T)
    if tvals is None:
        tvals = list(range(T))
    time_list = _iso(tvals)

    attrs = _jsonable(dict(getattr(da, "attrs", {}) or {}))
    name = str(getattr(da, "name", "data") or "data")
    return write_mbin_arrays(
        vals, path, time=time_list, lat=_jsonable(lat), lon=_jsonable(lon),
        attrs=attrs, dims=["time", "latitude", "longitude"], name=name,
        tile=tile, time_chunk=time_chunk,
    )


def write_mbin_arrays(values, path, time=None, lat=None, lon=None, attrs=None,
                      dims=None, name="data", tile=DEFAULT_TILE,
                      time_chunk=DEFAULT_TIME_CHUNK):
    """Low-level writer: values must be a (T, H, W) array-like."""
    arr = np.asarray(values, dtype=np.float64)
    if arr.ndim == 2:
        arr = arr[np.newaxis, ...]
    if arr.ndim != 3:
        raise ValueError(f"expected (T,H,W) array, got shape {arr.shape}")
    T, H, W = arr.shape
    if time is None:
        time = list(range(T))
    if lat is None:
        lat = list(range(H))
    if lon is None:
        lon = list(range(W))
    if len(time) != T:
        time = _iso(time)
        if len(time) != T:
            time = time[:T] + list(range(len(time), T))
    time = [str(t) for t in time]

    finite = np.isfinite(arr)
    if finite.any():
        vmin = float(arr[finite].min())
        vmax = float(arr[finite].max())
    else:
        vmin, vmax = 0.0, 1.0
    if vmax <= vmin:
        vmax = vmin + 1e-9
    scale = (vmax - vmin) / LEVELS
    q = np.full(arr.shape, FILL, dtype=np.uint16)
    if finite.any():
        qf = np.rint((arr[finite] - vmin) / scale)
        np.clip(qf, 0, LEVELS, out=qf)
        q[finite] = qf.astype(np.uint16)

    ty = tx = int(tile)
    nty = (H + ty - 1) // ty
    ntx = (W + tx - 1) // tx
    ntch = (T + time_chunk - 1) // time_chunk
    nchunks = ntch * nty * ntx

    meta = {
        "name": name,
        "dims": dims or ["time", "latitude", "longitude"],
        "shape": [T, H, W],
        "time": time,
        "lat": lat,
        "lon": lon,
        "attrs": attrs or {},
    }
    meta_bytes = zlib.compress(
        json.dumps(meta, separators=(",", ":"), ensure_ascii=False).encode("utf-8"), 6
    )

    index = bytearray()
    payload = bytearray()
    # header size is fixed, so compute the start of data up front
    meta_offset = HEADER_BYTES
    meta_len = len(meta_bytes)
    index_offset = meta_offset + meta_len
    index_len = nchunks * 8
    pos = index_offset + index_len
    for tc in range(ntch):
        t0 = tc * time_chunk
        t1 = min(T, t0 + time_chunk)
        for iy in range(nty):
            y0 = iy * ty
            y1 = min(H, y0 + ty)
            for ix in range(ntx):
                x0 = ix * tx
                x1 = min(W, x0 + tx)
                sub = np.ascontiguousarray(q[t0:t1, y0:y1, x0:x1])
                c = zlib.compress(sub.tobytes(), 6)
                index += struct.pack("<II", pos, len(c))
                payload += c
                pos += len(c)

    header = {
        "magic": MAGIC,
        "version": VERSION,
        "name": name,
        "dims": dims or ["time", "latitude", "longitude"],
        "shape": [T, H, W],
        "dtype": "uint16",
        "scale": scale,
        "offset": vmin,
        "fill": FILL,
        "tile": [ty, tx],
        "timeChunk": time_chunk,
        "grid": [ntch, nty, ntx],
        "numChunks": nchunks,
        "metaOffset": meta_offset,
        "metaLen": meta_len,
        "indexOffset": index_offset,
        "indexLen": index_len,
        "dataOffset": pos - len(payload),
        "totalBytes": pos,
    }
    hb = json.dumps(header, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if len(hb) > HEADER_BYTES:
        raise ValueError(f"header too large: {len(hb)} > {HEADER_BYTES}")
    hb = hb + b" " * (HEADER_BYTES - len(hb))

    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(hb)
        fh.write(meta_bytes)
        fh.write(index)
        fh.write(payload)
    return path


def read_mbin(path):
    """Read a full .mbin back into (values ndarray, meta dict)."""
    with open(path, "rb") as fh:
        hb = fh.read(HEADER_BYTES)
        header = json.loads(hb.decode("utf-8").strip())
        if header.get("magic") != MAGIC:
            raise ValueError(f"{path}: not an MBIN file")
        fh.seek(header["metaOffset"])
        meta = json.loads(zlib.decompress(fh.read(header["metaLen"])).decode("utf-8"))
        fh.seek(header["indexOffset"])
        idx = fh.read(header["indexLen"])
    T, H, W = header["shape"]
    ntch, nty, ntx = header["grid"]
    ty, tx = header["tile"]
    tcsz = header["timeChunk"]
    out = np.full((T, H, W), np.nan, dtype=np.float64)
    k = 0
    with open(path, "rb") as fh:
        for tc in range(ntch):
            t0 = tc * tcsz
            t1 = min(T, t0 + tcsz)
            for iy in range(nty):
                y0 = iy * ty
                y1 = min(H, y0 + ty)
                for ix in range(ntx):
                    x0 = ix * tx
                    x1 = min(W, x0 + tx)
                    off, ln = struct.unpack_from("<II", idx, k * 8)
                    k += 1
                    fh.seek(off)
                    raw = zlib.decompress(fh.read(ln))
                    sub = np.frombuffer(raw, dtype="<u2").reshape(t1 - t0, y1 - y0, x1 - x0)
                    vals = header["offset"] + sub.astype(np.float64) * header["scale"]
                    vals = np.where(sub == header["fill"], np.nan, vals)
                    out[t0:t1, y0:y1, x0:x1] = vals
    return out, {**meta, "header": header}


def convert_json_base(base, out_path=None):
    """Convert published JSON layout (<base>.json or <base>_manifest.json parts)
    into a single .mbin. `base` is the path without extension."""
    base = str(base)
    if base.endswith(".json"):
        base = base[:-5]
    manifest = base + "_manifest.json"
    parts = []
    if os.path.exists(manifest):
        with open(manifest, "r", encoding="utf-8") as fh:
            names = json.load(fh).get("parts") or []
        root = os.path.dirname(base)
        for n in names:
            with open(os.path.join(root, n), "r", encoding="utf-8") as fh:
                parts.append(json.load(fh))
    else:
        with open(base + ".json", "r", encoding="utf-8") as fh:
            parts.append(json.load(fh))
    if not parts:
        raise ValueError(f"{base}: no parts")
    frames = []
    frame_counts = []
    for p in parts:
        d = p.get("data")
        if isinstance(d, list) and d and isinstance(d[0], list):
            frames.extend(d)
            frame_counts.append(len(d))
        else:
            frames.append(d)
            frame_counts.append(1)
    first = parts[0]
    arr = np.asarray(frames, dtype=np.float64)
    if arr.ndim == 4:            # (T, P, H, W) with P=1
        arr = arr[:, 0, :, :]
    if arr.ndim != 3:
        raise ValueError(f"{base}: unsupported data shape {arr.shape}")

    def _coord_list(c):
        if isinstance(c, list):
            return c
        if isinstance(c, dict) and isinstance(c.get("data"), list):
            return c["data"]
        return None

    # merge coords across parts: a coord whose per-part length equals that
    # part's frame count is concatenated along time (same rule as the viewer).
    coords = {}
    for k in (first.get("coords") or {}):
        lists = []
        ok = True
        for p, nf in zip(parts, frame_counts):
            c = _coord_list((p.get("coords") or {}).get(k))
            if c is None or len(c) != nf:
                ok = False
                break
            lists.append(c)
        coords[k] = [v for lst in lists for v in lst] if ok else first["coords"][k]

    def carr(key, fallback):
        c = coords.get(key)
        if c is None:
            return fallback
        if isinstance(c, list):
            return c
        if isinstance(c, dict) and isinstance(c.get("data"), list):
            return c["data"]
        return [c]

    T, H, W = arr.shape
    lat = carr("latitude", list(range(H)))
    lon = carr("longitude", list(range(W)))
    tvals = None
    for k in ("valid_time", "time", "step"):
        if coords.get(k) is None:
            continue
        arrc = carr(k, [])
        if len(arrc) == T:
            tvals = arrc
            break
    if tvals is None:
        tvals = list(range(T))
    if out_path is None:
        out_path = base + ".mbin"
    return write_mbin_arrays(arr, out_path, time=_iso(tvals), lat=lat, lon=lon,
                             attrs=first.get("attrs") or {},
                             dims=["time", "latitude", "longitude"],
                             name=first.get("name", os.path.basename(base)))


if __name__ == "__main__":
    if len(sys.argv) >= 4 and sys.argv[1] == "convert":
        out = sys.argv[3] if sys.argv[3].endswith(".mbin") else sys.argv[3] + ".mbin"
        p = convert_json_base(sys.argv[2], out)
        print(f"wrote {p} ({os.path.getsize(p) / 1e6:.2f} MB)")
    else:
        print(__doc__)

/* mbin.js - browser reader for the single-file .mbin chunked binary format.
 *
 * Layout written by mbin.py:
 *   [4096-byte JSON header]
 *   [zlib(JSON meta: time, lat, lon, attrs, dims, name)]
 *   [uint32 LE index: nChunks x (offset, length)]
 *   [zlib uint16 chunks in (timeChunk, tileY, tileX) order]
 *
 * Reads go through /api/range (Vercel Edge or local server.js), falling back
 * to raw.githubusercontent.com with a Range request if the proxy is absent.
 */
(function (global) {
  const HEADER_BYTES = 4096;
  const CACHE_BUCKET_MS = 10 * 60 * 1000;

  function bucket() {
    return Math.floor(Date.now() / CACHE_BUCKET_MS);
  }

  async function inflate(bytes) {
    if (typeof DecompressionStream === 'undefined') {
      throw new Error('DecompressionStream unavailable');
    }
    const stream = new Blob([bytes]).stream().pipeThrough(new DecompressionStream('deflate'));
    return new Uint8Array(await new Response(stream).arrayBuffer());
  }

  async function proxyRange(rawPath, start, end) {
    const url = `/api/range?p=${encodeURIComponent(rawPath)}&a=${start}&b=${end}&v=${bucket()}`;
    const res = await fetch(url);
    if (!res.ok) {
      const err = new Error(`proxy HTTP ${res.status}`);
      err.status = res.status;
      throw err;
    }
    const buf = new Uint8Array(await res.arrayBuffer());
    // some servers ignore Range and return the whole file with 200
    if (res.status === 200 && buf.length > end - start + 1) {
      return buf.slice(start, end + 1);
    }
    return buf;
  }

  async function directRange(rawPath, start, end) {
    const url = `https://raw.githubusercontent.com/subhrajitjubu/${rawPath}`;
    const res = await fetch(url, { headers: { Range: `bytes=${start}-${end}` } });
    if (!res.ok && res.status !== 206) {
      const err = new Error(`raw HTTP ${res.status}`);
      err.status = res.status;
      throw err;
    }
    const buf = new Uint8Array(await res.arrayBuffer());
    if (res.status === 200 && buf.length > end - start + 1) {
      return buf.slice(start, end + 1);
    }
    return buf;
  }

  async function rangeGet(rawPath, start, end) {
    try {
      return await proxyRange(rawPath, start, end);
    } catch (err) {
      // proxy route absent (static GitHub Pages) or upstream error: try raw
      if (err && err.status === 404) {
        // could be a missing .mbin or a missing proxy; one direct attempt
      }
      return await directRange(rawPath, start, end);
    }
  }

  async function fetchMbin(rawPath, onProgress) {
    const hbuf = await rangeGet(rawPath, 0, HEADER_BYTES - 1);
    if (hbuf.length < 16) throw new Error('mbin: empty header');
    let header;
    try {
      header = JSON.parse(new TextDecoder().decode(hbuf).trim());
    } catch (e) {
      throw new Error('mbin: not an MBIN file');
    }
    if (!header || header.magic !== 'MBIN1') throw new Error('mbin: bad magic');

    const metaStart = header.metaOffset;
    const tailEnd = header.indexOffset + header.indexLen - 1;
    const tail = await rangeGet(rawPath, metaStart, tailEnd);
    const metaBytes = tail.subarray(0, header.metaLen);
    const indexBytes = tail.subarray(header.metaLen, header.metaLen + header.indexLen);
    const meta = JSON.parse(new TextDecoder().decode(await inflate(metaBytes)));

    const T = header.shape[0], H = header.shape[1], W = header.shape[2];
    const [ntch, nty, ntx] = header.grid;
    const [ty, tx] = header.tile;
    const tcsz = header.timeChunk;
    const fill = header.fill;
    const scale = header.scale;
    const base = header.offset;
    const dv = new DataView(indexBytes.buffer, indexBytes.byteOffset, indexBytes.byteLength);
    const index = new Array(header.numChunks);
    for (let i = 0; i < index.length; i++) {
      index[i] = { off: dv.getUint32(i * 8, true), len: dv.getUint32(i * 8 + 4, true) };
    }

    const frames = new Array(T);
    for (let t = 0; t < T; t++) {
      const rows = new Array(H);
      for (let y = 0; y < H; y++) rows[y] = new Array(W).fill(null);
      frames[t] = rows;
    }

    function decodeChunk(tc, iy, ix, bytes) {
      return inflate(bytes).then((raw) => {
        const vals = new Uint16Array(raw.buffer, raw.byteOffset, raw.byteLength >> 1);
        const t0 = tc * tcsz, t1 = Math.min(T, t0 + tcsz);
        const y0 = iy * ty, y1 = Math.min(H, y0 + ty);
        const x0 = ix * tx, x1 = Math.min(W, x0 + tx);
        let p = 0;
        for (let t = t0; t < t1; t++) {
          const rows = frames[t];
          for (let y = y0; y < y1; y++) {
            const row = rows[y];
            for (let x = x0; x < x1; x++) {
              const q = vals[p++];
              row[x] = q === fill ? null : base + q * scale;
            }
          }
        }
      });
    }

    async function loadTimeBlocks(tcFrom, tcTo) {
      if (tcFrom >= tcTo) return;
      const firstIdx = tcFrom * nty * ntx;
      const lastIdx = tcTo * nty * ntx - 1;
      const start = index[firstIdx].off;
      const end = index[lastIdx].off + index[lastIdx].len - 1;
      const payload = await rangeGet(rawPath, start, end);
      const jobs = [];
      let k = firstIdx;
      for (let tc = tcFrom; tc < tcTo; tc++) {
        for (let iy = 0; iy < nty; iy++) {
          for (let ix = 0; ix < ntx; ix++, k++) {
            const entry = index[k];
            const rel = entry.off - start;
            const slice = payload.subarray(rel, rel + entry.len);
            jobs.push(decodeChunk(tc, iy, ix, slice));
          }
        }
      }
      await Promise.all(jobs);
    }

    // Fast first frame(s): fetch time block 0 first, then the rest.
    await loadTimeBlocks(0, Math.min(1, ntch));
    if (onProgress) onProgress(1, ntch);
    if (ntch > 1) {
      await loadTimeBlocks(1, ntch);
      if (onProgress) onProgress(ntch, ntch);
    }

    const tkey = 'time';
    return {
      dims: ['time', 'latitude', 'longitude'],
      attrs: meta.attrs || {},
      coords: {
        latitude: { dims: ['latitude'], attrs: {}, data: meta.lat },
        longitude: { dims: ['longitude'], attrs: {}, data: meta.lon },
        [tkey]: { dims: ['time'], attrs: {}, data: meta.time },
      },
      data: frames,
    };
  }

  global.MBin = { fetch: fetchMbin, rangeGet, HEADER_BYTES };
})(typeof window !== 'undefined' ? window : globalThis);

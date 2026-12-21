#!/usr/bin/env node
/* Local static server + /api/range proxy for the weather viewer.
 *
 *   node server.js            # http://localhost:3000
 *   PORT=8080 node server.js
 *
 * /api/range forwards Range requests directly to raw.githubusercontent.com
 * (same contract as api/range.js on Vercel Edge).
 */
const http = require('http');
const fs = require('fs');
const path = require('path');

const ROOT = __dirname;
const PORT = Number(process.env.PORT || 3000);
const ALLOWED = /^weather-data-[a-z0-9-]+\/main\/[A-Za-z0-9._\-/]+\.mbin$/;
const MAX_SLICE = 32 * 1024 * 1024;

const MIME = {
  '.html': 'text/html; charset=utf-8',
  '.js': 'text/javascript; charset=utf-8',
  '.css': 'text/css; charset=utf-8',
  '.json': 'application/json; charset=utf-8',
  '.mbin': 'application/octet-stream',
  '.png': 'image/png',
  '.jpg': 'image/jpeg',
  '.jpeg': 'image/jpeg',
  '.svg': 'image/svg+xml',
  '.ico': 'image/x-icon',
  '.pdf': 'application/pdf',
};

async function handleRange(req, res, url) {
  const p = url.searchParams.get('p') || '';
  const a = parseInt(url.searchParams.get('a'), 10);
  const b = parseInt(url.searchParams.get('b'), 10);
  if (!ALLOWED.test(p) || p.includes('..')) {
    res.writeHead(400); res.end('bad path'); return;
  }
  if (!Number.isFinite(a) || !Number.isFinite(b) || a < 0 || b < a || b - a > MAX_SLICE) {
    res.writeHead(400); res.end('bad range'); return;
  }
  try {
    const upstream = await fetch(`https://raw.githubusercontent.com/subhrajitjubu/${p}`, {
      headers: { Range: `bytes=${a}-${b}`, 'User-Agent': 'wx-mbin-proxy-local' },
    });
    if (upstream.status !== 206 && upstream.status !== 200) {
      res.writeHead(upstream.status === 404 ? 404 : 502);
      res.end('upstream ' + upstream.status);
      return;
    }
    let buf = Buffer.from(await upstream.arrayBuffer());
    if (upstream.status === 200 && buf.length > b - a + 1) {
      buf = buf.subarray(a, b + 1);
    }
    const total = (upstream.headers.get('content-range') || '').split('/')[1] || '*';
    res.writeHead(206, {
      'Content-Type': 'application/octet-stream',
      'Content-Length': buf.length,
      'Content-Range': `bytes ${a}-${b}/${total}`,
      'Accept-Ranges': 'bytes',
      'Cache-Control': 'public, max-age=600',
      'Access-Control-Allow-Origin': '*',
      'Access-Control-Expose-Headers': 'Content-Range, Content-Length, Accept-Ranges',
    });
    res.end(req.method === 'HEAD' ? undefined : buf);
  } catch (err) {
    res.writeHead(502); res.end('upstream fetch failed');
  }
}

const server = http.createServer((req, res) => {
  const url = new URL(req.url, `http://${req.headers.host || 'localhost'}`);
  if (url.pathname === '/api/range') {
    handleRange(req, res, url);
    return;
  }
  let rel = decodeURIComponent(url.pathname);
  if (rel === '/') rel = '/index.html';
  const file = path.normalize(path.join(ROOT, rel));
  if (!file.startsWith(ROOT) || !fs.existsSync(file) || fs.statSync(file).isDirectory()) {
    res.writeHead(404, { 'Content-Type': 'text/plain' });
    res.end('404');
    return;
  }
  res.writeHead(200, { 'Content-Type': MIME[path.extname(file).toLowerCase()] || 'application/octet-stream' });
  if (req.method === 'HEAD') { res.end(); return; }
  fs.createReadStream(file).pipe(res);
});

server.listen(PORT, () => console.log(`weather viewer: http://localhost:${PORT}`));

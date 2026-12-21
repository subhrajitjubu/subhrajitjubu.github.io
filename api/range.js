// Vercel Edge proxy for .mbin Range requests.
// Usage: /api/range?p=weather-data-ukmo/main/UKMO/p850/t850.mbin&a=0&b=4095
// Forwards a Range request to raw.githubusercontent.com and lets Vercel's CDN
// cache each byte slice (the `v` query is a 10-minute cache bucket).
export const config = { runtime: 'edge' };

const ALLOWED = /^weather-data-[a-z0-9-]+\/main\/[A-Za-z0-9._\-/]+\.mbin$/;
const MAX_SLICE = 32 * 1024 * 1024;

export default async function handler(req) {
  if (req.method !== 'GET' && req.method !== 'HEAD') {
    return new Response('method not allowed', { status: 405 });
  }
  const u = new URL(req.url);
  const p = u.searchParams.get('p') || '';
  const a = parseInt(u.searchParams.get('a'), 10);
  const b = parseInt(u.searchParams.get('b'), 10);
  if (!ALLOWED.test(p) || p.includes('..')) {
    return new Response('bad path', { status: 400 });
  }
  if (!Number.isFinite(a) || !Number.isFinite(b) || a < 0 || b < a || b - a > MAX_SLICE) {
    return new Response('bad range', { status: 400 });
  }
  const upstream = `https://raw.githubusercontent.com/subhrajitjubu/${p}`;
  let r;
  try {
    r = await fetch(upstream, {
      headers: { Range: `bytes=${a}-${b}`, 'User-Agent': 'wx-mbin-proxy' },
    });
  } catch (err) {
    return new Response('upstream fetch failed', { status: 502 });
  }
  if (r.status !== 206 && r.status !== 200) {
    return new Response(`upstream ${r.status}`, { status: r.status === 404 ? 404 : 502 });
  }
  let body = await r.arrayBuffer();
  if (r.status === 200 && body.byteLength > b - a + 1) {
    body = body.slice(a, b + 1);
  }
  const total = (r.headers.get('content-range') || '').split('/')[1] || '*';
  const headers = {
    'Content-Type': 'application/octet-stream',
    'Content-Length': String(body.byteLength),
    'Content-Range': `bytes ${a}-${b}/${total}`,
    'Accept-Ranges': 'bytes',
    'Cache-Control': 'public, max-age=600, s-maxage=600, stale-while-revalidate=60',
    'Access-Control-Allow-Origin': '*',
    'Access-Control-Expose-Headers': 'Content-Range, Content-Length, Accept-Ranges',
  };
  if (req.method === 'HEAD') {
    return new Response(null, { status: 206, headers });
  }
  return new Response(body, { status: 206, headers });
}

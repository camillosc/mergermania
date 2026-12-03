// mergeranalyst-quote v2: CORS quote proxy with a multi-source fallback chain and caching.
// Endpoint: /quote?symbols=SPCX,SATS,GBPCAD=X   (max 12 symbols; Yahoo-style symbols incl. exchange suffixes, ^indices, =X FX pairs)
//
// Source chain per symbol (first good price wins):
//   1. Yahoo chart API, query1 host            (global equities, FX, indices; no key)
//   2. Yahoo chart API, query2 host            (same data, separate host/rate bucket)
//   3. Nasdaq quote API                        (US listings only; no key)
//   4. Twelve Data   (only if secret TWELVEDATA_KEY is set)   free tier 800 req/day, 8/min
//   5. Finnhub       (only if secret FINNHUB_KEY is set)      free tier 60 req/min, US listings
// Caching (Cloudflare Cache API, per colo):
//   - fresh cache 60 s per symbol (intraday)
//   - last-good cache 7 days per symbol: served with "stale": true when every source fails,
//     so the site never blanks because one provider is down or rate-limiting.
// Response shape (backward compatible): {quotes: {SYM: {price, prev, ts, currency, source, stale?}}, errors: [...], fetchedAt, fetchedAtIso}

const UA = 'Mozilla/5.0 (compatible; mergeranalyst-quote/2.0)';
const FRESH_TTL = 60;              // seconds
const LASTGOOD_TTL = 7 * 86400;    // seconds

function corsHeaders() {
  return {
    'Access-Control-Allow-Origin': '*',
    'Access-Control-Allow-Methods': 'GET, OPTIONS',
    'Access-Control-Allow-Headers': 'Content-Type',
    'Access-Control-Max-Age': '86400'
  };
}
const num = v => (typeof v === 'number' && isFinite(v) && v > 0) ? v : null;

async function getJSON(url, headers = {}) {
  const r = await fetch(url, { headers: { 'User-Agent': UA, 'Accept': 'application/json', ...headers } });
  if (!r.ok) throw new Error('HTTP ' + r.status);
  return r.json();
}

async function yahoo(sym, host) {
  const j = await getJSON(`https://${host}.finance.yahoo.com/v8/finance/chart/${encodeURIComponent(sym)}?interval=1d&range=1d`);
  const m = j && j.chart && j.chart.result && j.chart.result[0] && j.chart.result[0].meta;
  if (!m || !num(m.regularMarketPrice)) return null;
  return { price: m.regularMarketPrice, prev: num(m.previousClose) || num(m.chartPreviousClose), ts: m.regularMarketTime || null,
           currency: m.currency || null, state: m.marketState || null, source: 'yahoo-' + host };
}

async function nasdaq(sym) {
  if (/[.^=]/.test(sym)) return null;                       // US listings only
  for (const ac of ['stocks', 'etf']) {
    try {
      const j = await getJSON(`https://api.nasdaq.com/api/quote/${encodeURIComponent(sym)}/info?assetclass=${ac}`);
      const p = j && j.data && j.data.primaryData;
      const price = p && parseFloat(String(p.lastSalePrice || '').replace(/[^0-9.]/g, ''));
      if (num(price)) return { price, prev: null, ts: Math.floor(Date.now() / 1000), currency: 'USD', state: null, source: 'nasdaq' };
    } catch (e) { /* next asset class */ }
  }
  return null;
}

// Yahoo suffix -> Twelve Data exchange code (subset that covers the site's listings)
const TD_EX = { L: 'LSE', TO: 'TSX', V: 'TSXV', AX: 'ASX', DE: 'XETR', PA: 'Euronext', AS: 'Euronext', BR: 'Euronext', LS: 'Euronext',
                MI: 'MTA', MC: 'BME', ST: 'OMX', CO: 'OMXC', HE: 'OMXH', OL: 'OSE', SW: 'SIX', IR: 'ISE', VI: 'VSE' };
async function twelvedata(sym, key) {
  if (!key || /\^/.test(sym)) return null;
  let q;
  const fx = sym.match(/^([A-Z]{3})([A-Z]{3})=X$/);
  if (fx) q = `symbol=${fx[1]}/${fx[2]}`;
  else { const m = sym.match(/^(.+)\.([A-Z]+)$/); q = m ? (TD_EX[m[2]] ? `symbol=${encodeURIComponent(m[1])}&exchange=${TD_EX[m[2]]}` : null) : `symbol=${encodeURIComponent(sym)}`; }
  if (!q) return null;
  const j = await getJSON(`https://api.twelvedata.com/quote?${q}&apikey=${key}`);
  const price = num(parseFloat(j.close));
  if (!price) return null;
  let currency = j.currency || null;
  if (/\.L$/.test(sym) && currency === 'GBP') currency = 'GBp';  // LSE equities are quoted in pence on Yahoo; keep units consistent
  return { price, prev: num(parseFloat(j.previous_close)), ts: j.timestamp || Math.floor(Date.now() / 1000), currency, state: null, source: 'twelvedata' };
}

async function finnhub(sym, key) {
  if (!key || /[.^=]/.test(sym)) return null;
  const j = await getJSON(`https://finnhub.io/api/v1/quote?symbol=${encodeURIComponent(sym)}&token=${key}`);
  if (!num(j.c)) return null;
  return { price: j.c, prev: num(j.pc), ts: j.t || Math.floor(Date.now() / 1000), currency: 'USD', state: null, source: 'finnhub' };
}

function cacheKey(kind, sym) { return new Request(`https://quote-cache.mergeranalyst.internal/${kind}/${encodeURIComponent(sym)}`); }
async function cacheGet(kind, sym) {
  try { const r = await caches.default.match(cacheKey(kind, sym)); return r ? await r.json() : null; } catch (e) { return null; }
}
function cachePut(ctx, kind, sym, val, ttl) {
  try {
    ctx.waitUntil(caches.default.put(cacheKey(kind, sym), new Response(JSON.stringify(val), {
      headers: { 'Content-Type': 'application/json', 'Cache-Control': `public, max-age=${ttl}` } })));
  } catch (e) { /* best effort */ }
}

async function quoteOne(sym, env, ctx, skip) {
  const hit = skip ? null : await cacheGet('fresh', sym);
  if (hit) return hit;
  const chain = [
    () => yahoo(sym, 'query1'),
    () => yahoo(sym, 'query2'),
    () => nasdaq(sym),
    () => twelvedata(sym, env && env.TWELVEDATA_KEY),
    () => finnhub(sym, env && env.FINNHUB_KEY),
  ];
  for (const [i, src] of chain.entries()) {
    if (skip && i < skip) continue;                        // test hook: ?skip=2 starts at Nasdaq
    try {
      const q = await src();
      if (q && num(q.price)) {
        cachePut(ctx, 'fresh', sym, q, FRESH_TTL);
        cachePut(ctx, 'lastgood', sym, q, LASTGOOD_TTL);
        return q;
      }
    } catch (e) { /* try the next source */ }
  }
  const lg = await cacheGet('lastgood', sym);
  return lg ? { ...lg, stale: true } : null;
}

export default {
  async fetch(req, env, ctx) {
    const url = new URL(req.url);
    if (req.method === 'OPTIONS') return new Response(null, { status: 204, headers: corsHeaders() });
    if (url.pathname === '/' || url.pathname === '/health') {
      return new Response(JSON.stringify({ ok: true, service: 'mergeranalyst-quote', version: 2,
        sources: ['yahoo-query1', 'yahoo-query2', 'nasdaq'].concat(env && env.TWELVEDATA_KEY ? ['twelvedata'] : [], env && env.FINNHUB_KEY ? ['finnhub'] : []),
        usage: '/quote?symbols=SPCX,SATS,GBPCAD=X' }), { headers: { 'Content-Type': 'application/json', ...corsHeaders() } });
    }
    if (url.pathname !== '/quote') return new Response('Not found', { status: 404, headers: corsHeaders() });

    const raw = url.searchParams.get('symbols') || '';
    // Allow A-Z, digits, dots, hyphens, carets (indices) and "=" (FX pairs like GBPCAD=X); keep tight to deter abuse
    if (!/^[A-Z0-9.\-,^=]+$/i.test(raw) || raw.length > 160) {
      return new Response(JSON.stringify({ error: 'bad symbols' }), { status: 400, headers: { 'Content-Type': 'application/json', ...corsHeaders() } });
    }
    const symbols = [...new Set(raw.toUpperCase().split(',').filter(Boolean))];
    if (symbols.length > 12) {
      return new Response(JSON.stringify({ error: 'too many symbols' }), { status: 400, headers: { 'Content-Type': 'application/json', ...corsHeaders() } });
    }
    const skip = Math.min(4, Math.max(0, parseInt(url.searchParams.get('skip') || '0', 10) || 0));
    const results = await Promise.all(symbols.map(s => quoteOne(s, env, ctx, skip)));
    const quotes = {}, errors = [];
    symbols.forEach((s, i) => { if (results[i]) quotes[s] = results[i]; else errors.push(s); });
    return new Response(JSON.stringify({ quotes, errors, fetchedAt: Date.now(), fetchedAtIso: new Date().toISOString() }), {
      headers: { 'Content-Type': 'application/json', 'Cache-Control': 'public, max-age=15, s-maxage=15', ...corsHeaders() }
    });
  }
};

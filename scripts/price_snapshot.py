#!/usr/bin/env python3
"""MergerAnalyst end-of-day price snapshot for DEALS in index.html.

Writes the last price, spread and annualized return into every pending / at-risk row, so the site shows a value
even when the live quote feed is down. The page still overwrites them with live quotes on load.

It also fills in missing price metadata (prices only, never deal terms):
  * quoteSymbol   - explicit Yahoo-style symbol for rows whose ticker parses to a listing
  * priceCurrency - listing currency inferred from the symbol suffix (GBp for .L, etc.)
  * liveTerms     - {cash, ratio:0, acq:null} for plain all-cash deals that lack it; string liveTerms are reported, not guessed

Price chain: mergeranalyst-quote worker -> Yahoo chart (query1, then query2) -> Nasdaq quote API (US listings).
Rows marked "Not calculable" in spreadNote (reverse mergers, carve-outs, spin-offs, etc.) and private targets are skipped.

Usage (GITHUB_TOKEN in env):
  python3 price_snapshot.py            # snapshot + metadata fill, merge-safe push of index.html
  python3 price_snapshot.py --dry      # print the coverage report only
"""
import os, sys, json, re, time, base64, subprocess, urllib.request, urllib.error
from datetime import datetime, timezone, date

REPO = 'https://api.github.com/repos/Camillosc/mergermania'
WORKER = 'https://mergeranalyst-quote.camillosc2.workers.dev/quote?symbols='
UA = 'Mozilla/5.0 (compatible; mergeranalyst-snapshot/1.0)'
SFX_CUR = {'L': 'GBp', 'TO': 'CAD', 'V': 'CAD', 'CN': 'CAD', 'NE': 'CAD', 'AX': 'AUD', 'DE': 'EUR', 'F': 'EUR', 'PA': 'EUR', 'AS': 'EUR', 'BR': 'EUR',
           'MI': 'EUR', 'MC': 'EUR', 'LS': 'EUR', 'HE': 'EUR', 'IR': 'EUR', 'VI': 'EUR', 'ST': 'SEK', 'OL': 'NOK', 'CO': 'DKK', 'SW': 'CHF', 'T': 'JPY',
           'HK': 'HKD', 'SA': 'BRL', 'NZ': 'NZD', 'SI': 'SGD', 'TA': 'ILS', 'JO': 'ZAc', 'LM': 'PEN'}
LIVE_STATUSES = ('pending', 'at-risk')

def curl(url, timeout=25, headers=()):
    args = ['curl', '-s', '--max-time', str(timeout), '-A', UA]
    for h in headers: args += ['-H', h]
    return subprocess.run(args + [url], capture_output=True, text=True).stdout

def quote_sym(t):
    """Mirror of quoteSym() in index.html."""
    if not t: return None
    t = str(t).strip()
    if re.match(r'^(private|n/a|-|none|tbd)$', t, re.I): return None
    m = re.match(r'^([A-Z0-9.\-]+)\s*\((ASX|TSXV|TSX|LSE|AIM)\)', t, re.I)
    if m: return m.group(1).upper() + {'ASX': '.AX', 'TSXV': '.V', 'TSX': '.TO', 'LSE': '.L', 'AIM': '.L'}[m.group(2).upper()]
    if ':' in t: t = t.split(':')[-1].strip()
    t = re.split(r'[\s/,(]', t)[0].upper()
    return t if re.match(r'^[A-Z0-9][A-Z0-9.\-]{0,11}$', t) else None

def not_calc(d): return str(d.get('spreadNote') or '').startswith('Not calculable')
def sym_of(d): return d.get('quoteSymbol') or quote_sym(d.get('targetTicker'))
def price_cur(d):
    if d.get('priceCurrency'): return d['priceCurrency']
    m = re.search(r'\.([A-Z]+)$', sym_of(d) or '')
    return SFX_CUR.get(m.group(1), 'USD') if m else 'USD'

# ---------- price sources ----------
def from_worker(syms):
    out = {}
    plain = [s for s in syms if '=' not in s]
    for k in range(0, len(plain), 12):
        try: out.update(json.loads(curl(WORKER + ','.join(plain[k:k + 12]), 30) or '{}').get('quotes', {}))
        except Exception: pass
    for q in out.values(): q.setdefault('source', 'worker')
    return out

def from_yahoo(sym):
    for host in ('query1', 'query2'):
        try:
            j = json.loads(curl(f'https://{host}.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(sym)}?interval=1d&range=5d'))
            m = j['chart']['result'][0]['meta']
            if isinstance(m.get('regularMarketPrice'), (int, float)):
                return {'price': m['regularMarketPrice'], 'ts': m.get('regularMarketTime'), 'currency': m.get('currency'), 'source': f'yahoo-{host}'}
        except Exception:
            continue
    return None

def from_nasdaq(sym):
    if '.' in sym or '^' in sym or '=' in sym: return None
    for ac in ('stocks', 'etf'):
        try:
            j = json.loads(curl(f'https://api.nasdaq.com/api/quote/{sym}/info?assetclass={ac}', headers=('Accept: application/json',)))
            p = ((j.get('data') or {}).get('primaryData') or {}).get('lastSalePrice')
            if p: return {'price': float(re.sub(r'[^0-9.]', '', p)), 'ts': int(time.time()), 'currency': 'USD', 'source': 'nasdaq'}
        except Exception:
            continue
    return None

def get_quotes(syms):
    import urllib.parse  # noqa: F401  (used in from_yahoo)
    syms = sorted({s for s in syms if s})
    q = from_worker(syms)
    for s in syms:
        if s in q and isinstance(q[s].get('price'), (int, float)) and q[s]['price'] > 0: continue
        q[s] = from_yahoo(s) or from_nasdaq(s) or q.get(s)
    return {k: v for k, v in q.items() if v and isinstance(v.get('price'), (int, float)) and v['price'] > 0}

def fresh(q): return q and (not q.get('ts') or time.time() - q['ts'] < 10 * 86400)

def unit_adj(d, q):
    want, have = price_cur(d), q.get('currency')
    if want == 'GBp' and have == 'GBP': return q['price'] * 100
    if want == 'GBP' and have == 'GBp': return q['price'] / 100
    if want == 'ZAc' and have == 'ZAR': return q['price'] * 100
    return q['price']

def dtc(s):
    s = str(s or '')
    qm = {'Q1': '-03-15', 'Q2': '-06-15', 'Q3': '-09-15', 'Q4': '-12-15', 'H1': '-06-30', 'H2': '-12-15'}
    dd = None
    for k, sfx in qm.items():
        if k in s:
            y = re.search(r'\d{4}', s)
            if y: dd = date.fromisoformat(y.group(0) + sfx); break
    if dd is None:
        try: dd = date.fromisoformat(s[:10])
        except Exception: return None
    return (dd - datetime.now(timezone.utc).date()).days

# ---------- snapshot ----------
def snapshot(D):
    rows = [d for d in D if d.get('status') in LIVE_STATUSES]
    meta = {'quoteSymbol': [], 'priceCurrency': [], 'liveTermsCash': [], 'stringLiveTerms': []}
    for d in rows:
        if not_calc(d) or not quote_sym(d.get('targetTicker')): continue
        if not d.get('quoteSymbol'): d['quoteSymbol'] = quote_sym(d['targetTicker']); meta['quoteSymbol'].append(d['targetTicker'])
        if not d.get('priceCurrency'): d['priceCurrency'] = price_cur(d); meta['priceCurrency'].append(d['targetTicker'])
        lt, terms = d.get('liveTerms'), str(d.get('dealTerms') or '')
        if isinstance(lt, str): meta['stringLiveTerms'].append(d['targetTicker'])
        elif lt is None and isinstance(d.get('dealPrice'), (int, float)) and d['dealPrice'] > 0 and re.search(r'\bcash\b', terms, re.I) \
                and not re.search(r'\bstock\b|\bshares? of\b|exchange ratio|\bADS\b|\bunits? of\b|\bCVR\b|contingent value|collar|election', terms, re.I):
            d['liveTerms'] = {'cash': d['dealPrice'], 'ratio': 0, 'acq': None, 'note': 'all-cash (set by price_snapshot from dealPrice)'}
            meta['liveTermsCash'].append(d['targetTicker'])
    live = [d for d in rows if not not_calc(d) and sym_of(d)]
    syms = set()
    for d in live:
        syms.add(sym_of(d)); lt = d.get('liveTerms')
        if isinstance(lt, dict):
            if lt.get('acq'): syms.add(lt['acq'])
            if lt.get('acqFx'): syms.add(lt['acqFx'])
            for f in lt.get('fxCash') or []: syms.add(f.get('fx'))
    Q = get_quotes(syms)
    stamp = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')
    res = {'priced': [], 'noQuote': [], 'guard': [], 'noTerms': [], 'noAcq': []}
    for d in live:
        s = sym_of(d); q = Q.get(s)
        if not fresh(q): res['noQuote'].append(s); continue
        px = unit_adj(d, q)
        lt = d.get('liveTerms') if isinstance(d.get('liveTerms'), dict) else None
        value = d.get('dealPrice'); calc = ''
        if lt:
            stock = 0.0
            if lt.get('acq') and (lt.get('ratio') or lt.get('collar')):
                a = Q.get(lt['acq'])
                if not fresh(a): res['noAcq'].append(f"{s}<-{lt['acq']}"); continue
                ap = a['price']
                if lt.get('acqFx'):
                    fx = Q.get(lt['acqFx'])
                    if not fresh(fx): res['noAcq'].append(f"{s} fx {lt['acqFx']}"); continue
                    ap *= fx['price']
                c = lt.get('collar')
                stock = max(c['lo'] * ap, min(c['hi'] * ap, c['value'])) if c else lt['ratio'] * ap
                calc = f" = {lt.get('cash') or 0} + {lt.get('ratio', 'collar')} x {lt['acq']} {round(ap, 4)}"
            cash = lt.get('cash') or 0
            if not calc and lt.get('fxCash'): calc = f' = {cash}'
            for f in lt.get('fxCash') or []:
                fx = Q.get(f.get('fx'))
                if not fresh(fx): cash = None; break
                cash += f['amt'] * fx['price']; calc += f" + {f['amt']} {f.get('cur', '')} x {f['fx']} {round(fx['price'], 4)}"
            if cash is None: res['noAcq'].append(f'{s} fxCash'); continue
            value = cash + stock
            if lt.get('cap') is not None: value = min(value, lt['cap'])
            if lt.get('floor') is not None: value = max(value, lt['floor'])
            value = round(value, 4)
        if not isinstance(value, (int, float)) or value <= 0: res['noTerms'].append(s); continue
        if (d.get('currentPrice') or 0) > 0 and not (0.67 < px / d['currentPrice'] < 1.5) and not (0.6 < px / value < 1.25):
            # Big move vs the stored price AND far from the deal value: likely a unit/symbol error, unless a second source agrees
            # within 3%. Checking against the deal value lets newly signed deals (target re-rates toward the offer) through.
            alt = from_nasdaq(s) if q.get('source') != 'nasdaq' else from_yahoo(s)
            if not (alt and abs(unit_adj(d, alt) / px - 1) < 0.03):
                res['guard'].append(f"{s} {d['currentPrice']}->{px} (deal {value})"); continue
        d['currentPrice'] = round(px, 4)
        d['dealPrice'] = value
        d['spread'] = round((value - px) / px * 100, 2)
        dte = None if d.get('noAnnualize') else dtc(d.get('expectedClose'))
        d['annualizedReturn'] = round(d['spread'] * 365 / dte, 1) if dte and dte > 0 else None
        d['priceAsOf'] = stamp
        d['priceSource'] = q.get('source')
        d['spreadCalc'] = (f"Snapshot {stamp} ({q.get('source')}). Deal value {value}{calc}. Price {round(px, 4)}. Spread = (value - price)/price = {d['spread']:.2f}%"
                           + (f"; annualized = spread x 365 / {dte} days = {d['annualizedReturn']:.1f}%" if d['annualizedReturn'] is not None else '') + '.')
        res['priced'].append(s)
    return rows, meta, res

def coverage(D):
    rows = [d for d in D if d.get('status') in LIVE_STATUSES]
    sp = sum(1 for d in rows if d.get('spread') is not None)
    an = sum(1 for d in rows if d.get('annualizedReturn') is not None)
    calc = [d for d in rows if not not_calc(d) and sym_of(d)]
    return {'rows': len(rows), 'withSpread': sp, 'withAnnualized': an, 'priceable': len(calc),
            'priceableWithSpread': sum(1 for d in calc if d.get('spread') is not None),
            'priceableWithAnnualized': sum(1 for d in calc if d.get('annualizedReturn') is not None)}

# ---------- GitHub (merge-safe: re-read, re-apply, PUT with sha) ----------
def gh(url, data=None, method='GET', accept='application/vnd.github+json'):
    req = urllib.request.Request(url, data=data, method=method, headers={'Authorization': f"Bearer {os.environ['GITHUB_TOKEN']}", 'Accept': accept})
    return urllib.request.urlopen(req, timeout=90).read()

def split(html):
    i = html.index('const DEALS = [') + len('const DEALS = ')
    j = html.index('\n];', i) + 2
    return html[:i], json.loads(html[i:j]), html[j:]

def main():
    dry = '--dry' in sys.argv
    for attempt in range(1, 6):
        if dry and os.path.exists(sys.argv[-1]) and sys.argv[-1].endswith('.html'):
            html, sha = open(sys.argv[-1]).read(), None
        else:
            meta = json.loads(gh(f'{REPO}/contents/index.html?ref=main'))
            sha = meta['sha']; html = gh(f"{REPO}/git/blobs/{sha}", accept='application/vnd.github.raw').decode('utf-8')
        pre, D, post = split(html)
        before = coverage(D)
        rows, meta_fill, res = snapshot(D)
        after = coverage(D)
        print(json.dumps({'before': before, 'after': after, 'filled': {k: len(v) for k, v in meta_fill.items()}, 'result': {k: len(v) for k, v in res.items()}}))
        for k, v in res.items():
            if k != 'priced' and v: print(f'  {k}: {v}')
        if meta_fill['stringLiveTerms']: print('  string liveTerms (fix by hand):', meta_fill['stringLiveTerms'])
        if dry: return D
        body = pre + json.dumps(D, indent=2, ensure_ascii=False) + post
        if body == html: print('NOOP'); return D
        payload = json.dumps({'message': f"Price snapshot {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC: {len(res['priced'])} rows priced\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>",
                              'content': base64.b64encode(body.encode()).decode(), 'sha': sha, 'branch': 'main'}).encode()
        try:
            print(json.loads(gh(f'{REPO}/contents/index.html', payload, 'PUT'))['commit']['sha']); return D
        except urllib.error.HTTPError as e:
            sys.stderr.write(f'push retry {attempt}: HTTP {e.code}\n')
            if e.code not in (409, 422): raise
            time.sleep(4 * attempt)
    raise SystemExit('push failed')

if __name__ == '__main__':
    import urllib.parse
    main()

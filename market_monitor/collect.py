"""Read-only official API clients and timestamped observations."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from math import isfinite
import json
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from time import sleep

from .indicators import indicators, trade_profile

HL = 'https://api.hyperliquid.xyz/info'
GMO = 'https://api.coin.z.com/public/v1/ticker'
BB = 'https://public.bitbank.cc'
CG = 'https://api.coingecko.com/api/v3/simple/price'
CM = 'https://community-api.coinmetrics.io/v4/timeseries/asset-metrics'
ASSETS = {'BTC': 'bitcoin', 'ETH': 'ethereum', 'SOL': 'solana', 'HYPE': 'hyperliquid'}
SPOT_NAMES = {'BTC': 'UBTC', 'ETH': 'UETH', 'SOL': 'USOL', 'HYPE': 'HYPE'}
PERIOD_MS = {'2h': 7_200_000, '4h': 14_400_000, '1d': 86_400_000,
             '1w': 604_800_000, '1M': 2_678_400_000}
LIVE_SECONDS = 600
MAX_CANDLES = 350


def now():
    return datetime.now(timezone.utc)


def utc_ms(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc)


def parse_time(value):
    return datetime.fromisoformat(value.replace('Z', '+00:00'))


def number(value, *, positive=False, nonnegative=False):
    value = float(value)
    if not isfinite(value) or (positive and value <= 0) or (nonnegative and value < 0):
        raise ValueError('nonfinite or out-of-range number')
    return value


def http(url, payload=None, params=None, headers=None):
    if params:
        url += '?' + urlencode(params)
    request = Request(url, data=json.dumps(payload).encode() if payload is not None else None,
                      headers={'Accept': 'application/json', 'Content-Type': 'application/json',
                               **(headers or {})})
    for attempt in range(2):
        try:
            with urlopen(request, timeout=12) as response:
                return json.load(response), now()
        except HTTPError as exc:
            if exc.code not in {429, 500, 502, 503, 504} or attempt:
                raise
            delay = exc.headers.get('Retry-After', '2')
            if not delay.isdecimal() or int(delay) > 15:
                raise
            sleep(int(delay))
        except (URLError, TimeoutError):
            if attempt:
                raise
            sleep(1)


def observation(kind, asset, source, market, quote, loader):
    try:
        data, observed, retrieved, quality = loader()
        age = (retrieved - observed).total_seconds() if observed else None
        cap = {'onchain': 259200, 'candles': None}.get(kind, LIVE_SECONDS)
        status = 'ok'
        warnings = list(quality)
        if age is None:
            status = 'source_time_unknown'
        elif age < -30:
            status = 'invalid_timestamp'
        elif cap is not None and age > cap:
            status = 'stale'
        if warnings and status == 'ok':
            status = 'quality_warning'
        return dict(kind=kind, asset=asset, source=source, market=market, quote=quote,
                    observed_at=observed.isoformat() if observed else None,
                    retrieved_at=retrieved.isoformat(), status=status, warnings=warnings, data=data)
    except (OSError, ValueError, TypeError, KeyError, IndexError, OverflowError) as exc:
        reason = f'HTTP {exc.code}' if isinstance(exc, HTTPError) else f'{type(exc).__name__}: {exc}'
        return dict(kind=kind, asset=asset, source=source, market=market, quote=quote,
                    observed_at=None, retrieved_at=now().isoformat(), status='unavailable',
                    warnings=[reason[:180]], data=None)


def quote(asset):
    return 'USDC' if asset == 'HYPE' else 'USDT'


def perp_context(data, asset):
    meta, contexts = data
    universe = meta['universe']
    if len(universe) != len(contexts):
        raise ValueError('mismatched Hyperliquid universe/context lengths')
    row = next((ctx for entry, ctx in zip(universe, contexts) if entry['name'] == asset
                and not entry.get('isDelisted')), None)
    if row is None:
        raise ValueError('active contract not found')
    return dict(mark=number(row['markPx'], positive=True), oracle=number(row['oraclePx'], positive=True),
                mid=number(row['midPx'], positive=True) if row.get('midPx') is not None else None,
                oi=number(row['openInterest'], nonnegative=True), oi_unit=asset,
                funding_fraction_per_hour=number(row['funding']), collateral='USDC')


def candle_data(rows, asset, interval, asof):
    unique = {}
    warnings = []
    for raw in rows:
        if raw['s'] != asset or raw['i'] != interval:
            raise ValueError('candle market or interval mismatch')
        start, end = utc_ms(raw['t']), utc_ms(raw['T'] + 1)
        o, h, l, c = (number(raw[k], positive=True) for k in ('o', 'h', 'l', 'c'))
        v = number(raw['v'], nonnegative=True)
        duration = (raw['T'] + 1) - raw['t']
        valid_duration = (28 * PERIOD_MS['1d'] <= duration <= 32 * PERIOD_MS['1d']
                          if interval == '1M' else duration == PERIOD_MS[interval])
        if not (start <= asof and valid_duration and l <= min(o, c) <= max(o, c) <= h):
            raise ValueError('invalid candle time, duration or OHLC')
        bar = [raw['t'], raw['T'] + 1, o, h, l, c, v, end <= asof]
        if raw['t'] in unique:
            if unique[raw['t']] != bar:
                raise ValueError('conflicting duplicate candle')
            warnings.append('identical candles deduplicated')
        unique[raw['t']] = bar
    ordered = sorted(unique.values())[-MAX_CANDLES:]
    closed = [bar for bar in ordered if bar[-1]]
    if not closed:
        raise ValueError('no closed candle')
    tail_start = 0
    for index in range(1, len(ordered)):
        if ordered[index - 1][1] != ordered[index][0]:
            tail_start = index
    if tail_start:
        warnings.append('gap/overlap: indicators use latest continuous segment only')
    tail = [bar for bar in ordered[tail_start:] if bar[-1]]
    asof_ms = int(asof.timestamp() * 1000)
    if (asof_ms - closed[-1][1] >= PERIOD_MS[interval] or
            (ordered[-1][-1] and asof_ms - ordered[-1][1] > 600_000)):
        warnings.append('latest expected candle missing')
    values = indicators([bar[5] for bar in tail])
    evidence = None
    if tail:
        close = tail[-1][5]
        evidence = {}
        for name, value, baseline in [
            ('close_vs_ema28', close, values['EMA28']),
            ('close_vs_ema99', close, values['EMA99']),
            ('rsi14_vs_50', values['RSI14'], 50),
            ('macd_histogram_vs_0', values['MACD_histogram'], 0),
        ]:
            evidence[name] = ('unavailable' if value is None or baseline is None
                              else 'above' if value > baseline else 'below' if value < baseline else 'equal')
        signs = set(evidence.values())
        evidence['mixed_signals'] = 'above' in signs and 'below' in signs
        if len(tail) > 20:
            baseline = sum(bar[6] for bar in tail[-21:-1]) / 20
            evidence['volume_vs_previous_20_mean'] = tail[-1][6] / baseline if baseline else None
    if any(v is None for v in values.values()):
        warnings.append('insufficient history for one or more indicators')
    return dict(interval=interval, volume_unit=asset, continuous_closed_bars=len(tail),
                indicators=values, technical_evidence=evidence, latest_closed=closed[-1], latest_open=next(
                    (bar for bar in reversed(ordered) if not bar[-1]), None),
                candle_fields=['open_ms','close_exclusive_ms','open','high','low','close','volume','is_closed'],
                candles=ordered), utc_ms(closed[-1][1]), sorted(set(warnings))


def get_candles(asset, interval, lookback):
    end = int(now().timestamp() * 1000)
    rows, retrieved = http(HL, {'type': 'candleSnapshot', 'req': dict(
        coin=asset, interval=interval, startTime=end - PERIOD_MS[interval] * lookback, endTime=end)})
    return rows, retrieved, utc_ms(end)


def calendar_rows(rows, asset, interval, asof):
    groups = {}
    for raw in rows:
        if raw['s'] != asset or raw['i'] != '1d':
            raise ValueError('unexpected daily market')
        t = utc_ms(raw['t'])
        if t > asof:
            raise ValueError('future daily candle')
        if (t.hour, t.minute, t.second, t.microsecond) != (0, 0, 0, 0):
            raise ValueError('daily source does not align with UTC midnight')
        if raw['T'] + 1 - raw['t'] != PERIOD_MS['1d']:
            raise ValueError('invalid daily duration')
        if interval == '1w':
            start = t - timedelta(days=t.weekday())
            end = start + timedelta(days=7)
        else:
            start = t.replace(day=1)
            end = (start + timedelta(days=32)).replace(day=1)
        group = groups.setdefault((start, end), {})
        if t in group and group[t] != raw:
            raise ValueError('conflicting daily duplicate')
        group[t] = raw

    output = []
    dropped = 0
    for (start, end), group in sorted(groups.items()):
        stop = min(asof.date() + timedelta(days=1), end.date())
        expected = (stop - start.date()).days
        if len(group) != expected:
            dropped += 1
            continue
        bars = [group[t] for t in sorted(group)]
        for bar in bars:
            o, h, l, c = [number(bar[k], positive=True) for k in 'ohlc']
            if not l <= min(o,c) <= max(o,c) <= h:
                raise ValueError('invalid component daily OHLC')
        output.append(dict(s=asset, i=interval, t=int(start.timestamp()*1000),
                           T=int(end.timestamp()*1000)-1, o=bars[0]['o'], c=bars[-1]['c'],
                           h=max(number(b['h']) for b in bars), l=min(number(b['l']) for b in bars),
                           v=sum(number(b['v'], nonnegative=True) for b in bars)))
    return output, dropped


def candles(asset, interval, daily):
    raw, retrieved, asof = (daily.result() if interval in ('1d','1w','1M')
                            else get_candles(asset, interval, MAX_CANDLES))
    dropped = 0
    if interval in ('1w','1M'):
        raw, dropped = calendar_rows(raw, asset, interval, asof)
    data, observed, warnings = candle_data(raw, asset, interval, asof)
    data['source_interval'] = '1d' if interval in ('1w','1M') else interval
    data['calendar'] = {'1w':'UTC Monday', '1M':'UTC calendar month'}.get(interval, 'source UTC')
    if dropped:
        data['discarded_incomplete_calendar_periods'] = dropped
        warnings.append('incomplete calendar periods excluded (can include first listing period)')
    return data, observed, retrieved, warnings


def spot_symbols():
    data, _ = http(HL, {'type': 'spotMeta'})
    names = {token['index']: token['name'] for token in data['tokens']}
    pairs = {}
    for pair in data['universe']:
        base, counter = (names.get(i) for i in pair['tokens'])
        if counter == 'USDC':
            pairs.setdefault(base, []).append(pair['name'])
    return {asset: pairs[name][0] for asset, name in SPOT_NAMES.items()
            if len(pairs.get(name, [])) == 1}


def trades(symbol, base):
    rows, retrieved = http(HL, {'type': 'recentTrades', 'coin': symbol})
    unique = {}
    for row in rows:
        if row['coin'] != symbol or row['side'] not in ('A', 'B'):
            raise ValueError('unexpected trade symbol or aggressor side')
        trade = (int(row['time']), number(row['px'], positive=True),
                 number(row['sz'], positive=True), 1 if row['side'] == 'B' else -1)
        key = (trade[0], int(row['tid']))
        if key in unique and trade != unique[key]:
            raise ValueError('conflicting duplicate trade')
        unique[key] = trade
    if not unique:
        raise ValueError('empty recentTrades response')
    times, prices, sizes, signs = zip(*[unique[key] for key in sorted(unique)])
    data = trade_profile(prices, sizes, signs)
    data.update(symbol=symbol, quantity_unit=base, from_time=utc_ms(times[0]).isoformat(),
                to_time=utc_ms(times[-1]).isoformat(), count=len(times),
                duplicate_count=len(rows) - len(times), sample='recentTrades response only',
                trade_times_ms=list(times))
    return data, utc_ms(times[-1]), retrieved, ['sample window only; full coverage unverified']


def book(symbol, base):
    raw, retrieved = http(HL, {'type':'l2Book','coin':symbol})
    if raw['coin'] != symbol or len(raw['levels']) != 2 or not all(raw['levels']):
        raise ValueError('invalid book sides or symbol')
    bids, asks = [[[number(level['px'], positive=True), number(level['sz'], positive=True),
                    int(level['n'])] for level in side] for side in raw['levels']]
    if (bids[0][0] >= asks[0][0] or
            any(a[0] <= b[0] for a, b in zip(bids, bids[1:])) or
            any(a[0] >= b[0] for a, b in zip(asks, asks[1:]))):
        raise ValueError('crossed or unsorted book')
    return dict(symbol=symbol, depth_unit=base, bids=bids, asks=asks,
                spread=asks[0][0] - bids[0][0]), utc_ms(raw['time']), retrieved, []


def gmo_price(raw, asset):
    data, retrieved = raw
    if data['status'] != 0:
        raise ValueError('GMO API status error')
    row = next((r for r in data['data'] if r['symbol'] == asset), None)
    if row is None:
        raise ValueError('GMO JPY spot symbol not listed')
    return dict(last=number(row['last'], positive=True), volume=number(row['volume'], nonnegative=True),
                volume_unit=asset), parse_time(row['timestamp']), retrieved, []


def bitbank_price(asset):
    data, retrieved = http(f'{BB}/{asset.lower()}_jpy/ticker')
    if data['success'] != 1:
        raise ValueError('bitbank API status error')
    row = data['data']
    return dict(last=number(row['last'], positive=True), volume=number(row['vol'], nonnegative=True),
                volume_unit=asset), utc_ms(row['timestamp']), retrieved, []


def cg_price(raw, asset, currency):
    data, retrieved = raw
    row = data[ASSETS[asset]]
    return dict(aggregate_price=number(row[currency.lower()], positive=True)), utc_ms(
        row['last_updated_at'] * 1000), retrieved, []


def onchain(asset):
    data, retrieved = http(CM, params=dict(assets=asset.lower(), frequency='1d', limit_per_asset=1,
                                         metrics='CapMVRVCur,CapMrktCurUSD,SplyCur'))
    row = data['data'][0]
    if row['asset'] != asset.lower():
        raise ValueError('Coin Metrics asset mismatch')
    mvrv = number(row['CapMVRVCur'], positive=True)
    cap = number(row['CapMrktCurUSD'], positive=True)
    supply = number(row['SplyCur'], positive=True)
    return dict(mvrv=mvrv, realized_price_usd_derived=cap / mvrv / supply,
                market_cap_usd=cap, current_supply=supply,
                assumption='same-row CapMrktCurUSD / CapMVRVCur / SplyCur; direct CapRealUSD not verified'
                ), parse_time(row['time']), retrieved, []


def cross_check(asset, records):
    jpy = {row['source']:row for row in records if row['asset'] == asset and
           row['kind'] == 'last_price' and row['quote'] == 'JPY' and row['status'] == 'ok'}
    if len(jpy) != 2:
        return dict(status='unverified', reason='two fresh JPY spot observations required')
    a, b = jpy[GMO], jpy[f'{BB}/{asset.lower()}_jpy/ticker']
    delta = abs((parse_time(a['observed_at']) - parse_time(b['observed_at'])).total_seconds())
    if delta > 60:
        return dict(status='unverified', timestamp_difference_seconds=delta)
    x, y = a['data']['last'], b['data']['last']
    deviation = abs(x - y) / ((x + y) / 2)
    return dict(status='divergence' if deviation > 0.01 else 'within_tolerance',
                relative_difference=deviation, timestamp_difference_seconds=delta,
                quote='JPY', market='spot', sources=[a['source'], b['source']],
                tolerance_relative=0.01, verification='cross-venue comparison; separate order books')


def collect(demo_key=None):
    started = now()
    tasks = []
    def add(kind, asset, source, market, currency, loader):
        tasks.append((kind, asset, source, market, currency, loader))

    with ThreadPoolExecutor(max_workers=8) as pool:
        perp = pool.submit(http, HL, {'type':'metaAndAssetCtxs'})
        gmo = pool.submit(http, GMO)
        cg = pool.submit(http, CG, params=dict(ids=','.join(ASSETS.values()), vs_currencies='usd,jpy',
                                              include_last_updated_at='true'),
                         headers={'x-cg-demo-api-key': demo_key} if demo_key else None)
        try:
            symbols = pool.submit(spot_symbols).result()
            spot_error = 'USDC pair missing or ambiguous in spotMeta'
        except (OSError, ValueError, KeyError, TypeError) as exc:
            symbols, spot_error = {}, f'spotMeta failed: {type(exc).__name__}'

        def get_perp(asset):
            payload, retrieved = perp.result()
            return perp_context(payload, asset), None, retrieved, ['endpoint has no market timestamp']

        def get_spot(asset, loader):
            if asset not in symbols:
                raise ValueError(spot_error)
            return loader(symbols[asset], SPOT_NAMES[asset])

        for asset in ASSETS:
            daily = pool.submit(get_candles, asset, '1d', 4000)
            currency = quote(asset)
            add('perp_context', asset, HL, 'perpetual', currency, lambda a=asset: get_perp(a))
            for interval in PERIOD_MS:
                add('candles', asset, HL, 'perpetual', currency,
                    lambda a=asset,i=interval,d=daily: candles(a,i,d))
            add('trades', asset, HL, 'perpetual', currency, lambda a=asset: trades(a,a))
            add('book', asset, HL, 'perpetual', currency, lambda a=asset: book(a,a))
            add('trades', asset, HL, 'spot', 'USDC', lambda a=asset: get_spot(a,trades))
            add('book', asset, HL, 'spot', 'USDC', lambda a=asset: get_spot(a,book))
            add('last_price', asset, GMO, 'spot', 'JPY', lambda a=asset: gmo_price(gmo.result(),a))
            add('last_price', asset, f'{BB}/{asset.lower()}_jpy/ticker', 'spot', 'JPY',
                lambda a=asset: bitbank_price(a))
            for fiat in ['USD','JPY']:
                add('aggregate_price', asset, CG, 'aggregate', fiat,
                    lambda a=asset,c=fiat: cg_price(cg.result(),a,c))
            add('onchain', asset, CM, 'onchain_daily', 'USD', lambda a=asset: onchain(a))

        records = list(pool.map(lambda args: observation(*args), tasks))
    return dict(schema=1, started_at=started.isoformat(), completed_at=now().isoformat(),
                maximum_live_age_seconds=LIVE_SECONDS, records=records,
                cross_checks={a:cross_check(a,records) for a in ASSETS},
                gaps={'liquidation_heatmap':'no verified public source for estimated liquidation levels',
                      'ETF_net_flows':'no verified automated issuer-level net flow source',
                      'complete_CVD_VPVR':'recent-trade response only; session/history coverage unverified',
                      'perpetual_independent_source':'same contract and quote not independently verified',
                      'true_USD_candles':'Hyperliquid candles are USDT or USDC; USD aggregate quotes only'})

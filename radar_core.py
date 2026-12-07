import math
import os
import re
import sqlite3
import time
from contextlib import closing

import numpy as np
import pandas as pd

QUOTE_MAX_AGE = 3600
FUTURE_TOLERANCE = 300
WINDOWS = {1: 30 * 60, 24: 2 * 3600}
MAX_EFFECTIVE_SPREAD = 5
CANDLE_COLUMNS = ['t', 'o', 'h', 'l', 'c']
QUOTE_COLUMNS = [
    'platform', 'platformItemId', 'sellPrice', 'sellCount', 'biddingPrice', 'biddingCount',
    'updateTime', 'valid', 'bid_valid', 'spread', 'effective_demand', 'demand_ratio', 'status',
]
WEIGHTS = {
    'MACD': 10, 'RSI': 10, 'KDJ': 10, '均线': 10, '布林带': 10, '支撑与压力': 10,
    '在售量变化': 15, '求购量变化': 10, '买卖价差': 5, '大盘趋势': 10,
}


def _number(value):
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _count(value):
    number = _number(value)
    return int(number) if number is not None and 0 <= number < 2**63 and number.is_integer() else None


def timestamp_seconds(value):
    number = _number(value)
    if number is None and isinstance(value, str) and re.match(r'^\d{4}-\d{2}-\d{2}', value):
        parsed = pd.to_datetime(value, utc=True, errors='coerce')
        return int(parsed.timestamp()) if pd.notna(parsed) and parsed.timestamp() > 0 else None
    if number is None or number <= 0:
        return None
    if number >= 1e11:
        number /= 1000
    # Keep timestamps within the range of pandas nanosecond timestamps.
    return int(number) if number <= 9_223_372_036 else None


def _fresh(timestamp, now, max_age=QUOTE_MAX_AGE):
    return timestamp is not None and -FUTURE_TOLERANCE <= now - timestamp <= max_age


def _records(data, field, description):
    rows = data.get(field) if isinstance(data, dict) else data
    if not isinstance(rows, list):
        raise ValueError(f'SteamDT {description}响应缺少 {field} 列表。')
    return rows


def candles(data):
    points = _records(data, 'points', 'K线')
    rows = []
    for point in points:
        if not isinstance(point, dict):
            continue
        timestamp = timestamp_seconds(point.get('timestamp'))
        o, h, l, c = (_number(point.get(field)) for field in ('open', 'high', 'low', 'close'))
        if timestamp is None or None in (o, h, l, c):
            continue
        if 0 < l <= min(o, c) <= max(o, c) <= h:
            rows.append((timestamp, o, h, l, c))
    frame = pd.DataFrame(rows, columns=CANDLE_COLUMNS).drop_duplicates('t', keep='last')
    frame['t'] = pd.to_datetime(frame['t'], unit='s', utc=True)
    frame = frame.sort_values('t', ignore_index=True)
    frame.attrs['discarded'] = len(points) - len(frame)
    return frame


def quotes(data, now=None):
    now = time.time() if now is None else now
    platforms = {}
    for quote in _records(data, 'platforms', '报价'):
        if not isinstance(quote, dict) or not isinstance(quote.get('platform'), str):
            continue
        platform = quote['platform'].strip().upper()
        if platform in ('', 'ALL'):
            continue
        timestamp = timestamp_seconds(quote.get('updateTime'))
        price = _number(quote.get('sellPrice'))
        supply = _count(quote.get('sellCount'))
        bid = _number(quote.get('biddingPrice'))
        demand = _count(quote.get('biddingCount'))
        fresh = _fresh(timestamp, now)
        valid = fresh and price is not None and price > 0 and supply is not None
        bid_valid = valid and bid is not None and demand is not None and (
            (demand == 0 and bid == 0) or (demand > 0 and 0.5 <= bid / price <= 1)
        )
        spread = 100 * (1 - bid / price) if bid_valid and demand > 0 else None
        effective_demand = demand if bid_valid and (
            demand == 0 or round(spread, 8) <= MAX_EFFECTIVE_SPREAD
        ) else None
        ratio = effective_demand / supply if effective_demand is not None and supply else None
        status = '有效'
        if not fresh:
            status = '更新时间缺失、过期或超前'
        elif not valid:
            status = '在售价格或数量无效'
        elif not bid_valid:
            status = '求购价格或数量无效'
        elif demand == 0:
            status = '暂无求购'
        elif effective_demand is None:
            status = '求购价距在售价超过 5%'
        previous = platforms.get(platform)
        if previous is None or (timestamp or 0) >= (previous['updateTime'] or 0):
            platforms[platform] = {
                'platform': platform, 'platformItemId': quote.get('platformItemId'),
                'sellPrice': price, 'sellCount': supply, 'biddingPrice': bid, 'biddingCount': demand,
                'updateTime': timestamp, 'valid': valid, 'bid_valid': bid_valid,
                'spread': spread, 'effective_demand': effective_demand, 'demand_ratio': ratio, 'status': status,
            }
    return pd.DataFrame(list(platforms.values()), columns=QUOTE_COLUMNS)


def db():
    connection = sqlite3.connect(os.getenv('RADAR_DB', 'radar.sqlite3'), timeout=20)
    try:
        connection.execute('''CREATE TABLE IF NOT EXISTS snapshots (
            item TEXT, platform TEXT, t INTEGER, price REAL, supply INTEGER, demand INTEGER,
            PRIMARY KEY(item, platform, t)
        )''')
        connection.execute('''CREATE TABLE IF NOT EXISTS snapshot_near_orders (
            item TEXT NOT NULL, platform TEXT NOT NULL, t INTEGER NOT NULL, demand INTEGER NOT NULL,
            PRIMARY KEY(item, platform, t)
        ) WITHOUT ROWID''')
    except Exception:
        connection.close()
        raise
    return connection


def snapshot_rows(name, frame):
    return [
        (name, row.platform, int(row.updateTime), float(row.sellPrice), int(row.sellCount),
         int(row.biddingCount) if row.bid_valid else None,
         int(row.effective_demand) if pd.notna(row.effective_demand) else None)
        for row in frame.itertuples() if row.valid
    ]


def write_snapshots(connection, rows):
    cursor = connection.executemany(
        'INSERT OR IGNORE INTO snapshots(item, platform, t, price, supply, demand) '
        'VALUES (?, ?, ?, ?, ?, ?)', (row[:6] for row in rows),
    )
    connection.executemany(
        '''INSERT OR IGNORE INTO snapshot_near_orders
           SELECT ?,?,?,? WHERE EXISTS (
               SELECT 1 FROM snapshots WHERE item=? AND platform=? AND t=? AND price=? AND supply=? AND demand=?
           )''',
        ((*row[:3], row[6], *row[:6]) for row in rows if row[6] is not None),
    )
    return cursor.rowcount


def save(name, frame):
    rows = snapshot_rows(name, frame)
    if not rows:
        return 0
    with closing(db()) as connection, connection:
        return write_snapshots(connection, rows)


def history(name, platform):
    with closing(db()) as connection:
        return pd.read_sql_query(
            '''SELECT s.*, n.demand AS near_demand FROM snapshots s
               LEFT JOIN snapshot_near_orders n USING (item, platform, t)
               WHERE s.item=? AND s.platform=? ORDER BY s.t''',
            connection, params=(name, platform),
        )


def _wilder(series, period):
    seeded = series.copy()
    seeded.iloc[:period] = np.nan
    if len(series) > period:
        seeded.iloc[period] = series.iloc[1:period + 1].mean()
    return seeded.ewm(alpha=1 / period, adjust=False).mean()


def indicators(frame):
    frame = frame.copy()
    close = frame['c'].astype(float)
    for period in (5, 10, 20, 60):
        frame[f'MA{period}'] = close.rolling(period).mean()

    fast = close.ewm(span=12, adjust=False, min_periods=12).mean()
    slow = close.ewm(span=26, adjust=False, min_periods=26).mean()
    frame['MACD'] = fast - slow
    frame['DEA'] = frame['MACD'].ewm(span=9, adjust=False, min_periods=9).mean()
    frame['HIST'] = 2 * (frame['MACD'] - frame['DEA'])
    previous_hist = frame['HIST'].shift()
    frame['MACD_UP'] = (previous_hist <= 0) & (frame['HIST'] > 0)
    frame['MACD_DOWN'] = (previous_hist >= 0) & (frame['HIST'] < 0)

    change = close.diff()
    gains = change.clip(lower=0)
    losses = -change.clip(upper=0)
    gain = _wilder(gains, 14)
    loss = _wilder(losses, 14)
    frame['RSI'] = (100 * gain / (gain + loss)).mask((gain == 0) & (loss == 0), 50)
    previous_close = close.shift()
    true_range = pd.concat([
        frame['h'] - frame['l'], (frame['h'] - previous_close).abs(), (frame['l'] - previous_close).abs(),
    ], axis=1).max(axis=1)
    frame['ATR14'] = _wilder(true_range, 14)

    low = frame['l'].rolling(9).min()
    high = frame['h'].rolling(9).max()
    rsv = (100 * (close - low) / (high - low)).mask(high == low, 50)
    seeded_rsv = rsv.copy()
    if len(seeded_rsv) >= 8:
        seeded_rsv.iloc[7] = 50
    k = seeded_rsv.ewm(alpha=1 / 3, adjust=False).mean()
    frame['K'] = k.where(rsv.notna())
    frame['D'] = k.ewm(alpha=1 / 3, adjust=False).mean().where(rsv.notna())
    frame['J'] = 3 * frame['K'] - 2 * frame['D']

    sd = close.rolling(20).std(ddof=0)
    frame['UPPER'] = frame['MA20'] + 2 * sd
    frame['LOWER'] = frame['MA20'] - 2 * sd
    frame['SUPPORT'] = frame['l'].shift().rolling(20).min()
    frame['RESIST'] = frame['h'].shift().rolling(20).max()
    return frame


def _delta(current, previous):
    return current - previous if pd.notna(current) and pd.notna(previous) else None


def _pct(delta, previous):
    return 100 * delta / previous if delta is not None and previous > 0 else None


def flow_changes(history_frame, quote):
    if quote is None or not quote.valid or history_frame.empty:
        return {}
    changes = {}
    for hours, tolerance in WINDOWS.items():
        target = quote.updateTime - hours * 3600
        baseline = history_frame.loc[
            (history_frame.t <= target) & (history_frame.t >= target - tolerance)
        ]
        if baseline.empty:
            continue
        old = baseline.iloc[-1]
        supply = _delta(quote.sellCount, old.supply)
        prior_demand = old.get('near_demand')
        demand = _delta(quote.effective_demand, prior_demand)
        price_pct = _pct(_delta(quote.sellPrice, old.price), old.price)
        supply_pct = _pct(supply, old.supply)
        demand_pct = _pct(demand, prior_demand)
        alerts = []
        if supply_pct is not None and price_pct is not None and (
            abs(price_pct) >= 3 and abs(supply_pct) >= 10 and price_pct * supply_pct > 0
        ):
            alerts.append('价格与在售量同向变化')
        for label, count, pct in (('在售量', supply, supply_pct), ('求购量', demand, demand_pct)):
            if pct is not None and abs(pct) >= 30 and abs(count) >= 5:
                alerts.append(f'{label}{"激增" if count > 0 else "骤减"}')
        changes[hours] = {
            'elapsed_hours': (quote.updateTime - old.t) / 3600,
            'baseline_at': int(old.t), 'baseline_supply': old.supply,
            'supply': supply, 'demand': demand, 'price_pct': price_pct,
            'supply_pct': supply_pct, 'demand_pct': demand_pct, 'alerts': alerts,
        }
    return changes


def broad_index(data, now=None):
    if not isinstance(data, dict):
        raise ValueError('SteamDT 大盘指数响应格式不符。')
    now = time.time() if now is None else now
    index = _number(data.get('broadMarketIndex'))
    delta = _number(data.get('diffYesterday'))
    timestamp = timestamp_seconds(data.get('updateTime'))
    if index is None or index <= 0:
        raise ValueError('SteamDT 未返回可用的大盘指数。')
    return {
        'index': index, 'delta': delta, 'timestamp': timestamp,
        'fresh': _fresh(timestamp, now, max_age=86400),
    }


def score(frame, changes, spread=None, broad_delta=None):
    checks = {}

    def add(name, values, up, down):
        if all(pd.notna(value) for value in values):
            checks[name] = bool(up), bool(down)

    # Always pass the complete indicator frame, including warm-up rows.
    if len(frame) >= 2:
        a = frame.iloc[-1]
        b = frame.iloc[-2]
        add('MACD', [a.HIST, b.HIST], a.HIST > 0 and a.HIST > b.HIST,
            a.HIST < 0 and a.HIST < b.HIST)
        add('RSI', [a.RSI, b.RSI], 30 < a.RSI < 65 and a.RSI > b.RSI,
            a.RSI > 70 or a.RSI < b.RSI)
        add('KDJ', [a.K, a.D], a.K > a.D and a.K < 80, a.K < a.D)
        add('均线', [a.MA5, a.MA20], a.MA5 > a.MA20, a.MA5 < a.MA20)
        add('布林带', [a.MA20, a.UPPER, a.LOWER], a.MA20 < a.c < a.UPPER,
            a.LOWER < a.c < a.MA20)
        add('支撑与压力', [a.SUPPORT, a.RESIST], a.c <= a.SUPPORT * 1.05 and
            a.RESIST > a.c * 1.03, a.c >= a.RESIST * .98 and a.c < b.c)

    technical_up = sum(WEIGHTS[name] for name, (up, _) in checks.items() if up)
    technical_down = sum(WEIGHTS[name] for name, (_, down) in checks.items() if down)
    if pd.notna(spread):
        add('买卖价差', [spread], spread <= 5 and technical_up > technical_down,
            spread <= 5 and technical_down > technical_up)

    one_hour = changes.get(1, {})
    supply = one_hour.get('supply')
    demand = one_hour.get('demand')
    if pd.notna(supply):
        add('在售量变化', [supply], supply < 0, supply > 0)
    if pd.notna(demand):
        add('求购量变化', [demand], demand > 0, demand < 0)
    if pd.notna(broad_delta):
        add('大盘趋势', [broad_delta], broad_delta > 0, broad_delta < 0)

    rules = [(name, weight, *checks.get(name, (None, None))) for name, weight in WEIGHTS.items()]
    coverage = sum(weight for name, weight in WEIGHTS.items() if name in checks)
    up = sum(weight for _, weight, hit, _ in rules if hit)
    down = sum(weight for _, weight, _, hit in rules if hit)
    return up if coverage else None, down if coverage else None, coverage, rules

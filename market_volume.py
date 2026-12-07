import json
import math
import time
from contextlib import closing

import httpx

from radar_core import db

SKINPORT_URL = 'https://api.skinport.com/v1/sales/history'
SALES_BATCH = 12
SALES_TTL = 30 * 60
SALES_STALE = 2 * 60 * 60
REQUEST_INTERVAL = 60
VOLUME_POINTS_PER_PERIOD = 2
MAX_BUY_VOLUME_POINTS = 2 * VOLUME_POINTS_PER_PERIOD
SALES_WINDOWS = {'24h': 'last_24_hours', '7d': 'last_7_days', '30d': 'last_30_days'}
SALES_SCHEMA = """
CREATE TABLE IF NOT EXISTS skinport_sales (
    item TEXT PRIMARY KEY, fetched_at REAL NOT NULL, versions TEXT NOT NULL
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS skinport_sales_clock (
    id INTEGER PRIMARY KEY CHECK (id=1), ready_at REAL NOT NULL
);
"""


class SalesError(Exception):
    def __init__(self, message, delay=0):
        super().__init__(message)
        self.delay = delay


def _connect():
    connection = db()
    try:
        connection.executescript(SALES_SCHEMA)
    except Exception:
        connection.close()
        raise
    return connection


def _parse_history(data, names):
    if not isinstance(data, list):
        raise SalesError('Skinport 的成交数据格式发生变化。')
    selected = {name: {} for name in names}
    for row in data:
        if not isinstance(row, dict) or not isinstance(row.get('market_hash_name'), str):
            raise SalesError('Skinport 返回了无法核对的饰品记录。')
        name = row['market_hash_name']
        if name not in selected:
            continue
        version = row.get('version')
        if row.get('currency') != 'CNY' or (version is not None and not isinstance(version, str)):
            raise SalesError('Skinport 返回的币种或版本与请求不符。')
        windows = {}
        for label, field in SALES_WINDOWS.items():
            window = row.get(field)
            if not isinstance(window, dict):
                continue
            volume = window.get('volume')
            median = window.get('median')
            if type(volume) is not int or not 0 <= volume < 2**63:
                continue
            if type(median) not in (int, float) or not 0 < median < math.inf or not volume:
                median = None
            windows[label] = {'volume': volume, 'median': median}
        if not windows:
            raise SalesError('Skinport 成交记录缺少可验证的数量。')
        if version in selected[name] and selected[name][version] != windows:
            raise SalesError('Skinport 返回了互相矛盾的同版本成交记录。')
        selected[name][version] = windows
    return {item: [{'version': version, 'windows': windows} for version, windows in versions.items()]
            for item, versions in selected.items()}


def _fetch_history(names):
    try:
        with httpx.Client(timeout=httpx.Timeout(10, connect=5), follow_redirects=False) as api:
            response = api.get(SKINPORT_URL, params={
                'app_id': 730, 'currency': 'CNY', 'market_hash_name': ','.join(names),
            }, headers={'Accept-Encoding': 'br'})
    except httpx.HTTPError:
        raise SalesError('暂时无法读取 Skinport 成交数据。') from None
    if response.status_code == 429:
        retry = response.headers.get('Retry-After', '')
        delay = max(300, int(retry)) if retry.isascii() and retry.isdigit() and len(retry) <= 8 else 300
        raise SalesError('Skinport 成交接口达到调用频率限制，等待后重试。', delay)
    if response.status_code != 200:
        raise SalesError(f'Skinport 成交接口暂不可用（HTTP {response.status_code}）。')
    try:
        data = response.json()
    except ValueError:
        raise SalesError('Skinport 成交响应无法解析。') from None
    return _parse_history(data, names)


def refresh_sales(names):
    names = list(dict.fromkeys(name for name in names if name and ',' not in name))[:SALES_BATCH]
    if not names:
        return 'Skinport 的精确查询暂不支持带逗号的市场名。'
    now = time.time()
    with closing(_connect()) as connection, connection:
        connection.execute('BEGIN IMMEDIATE')
        holders = ','.join('?' for _ in names)
        fresh = {row[0] for row in connection.execute(
            f'SELECT item FROM skinport_sales WHERE fetched_at>=? AND item IN ({holders})',
            (now - SALES_TTL, *names),
        )}
        pending = [name for name in names if name not in fresh]
        if not pending:
            return ''
        claimed = connection.execute(
            """INSERT INTO skinport_sales_clock VALUES (1,?)
               ON CONFLICT(id) DO UPDATE SET ready_at=excluded.ready_at
               WHERE skinport_sales_clock.ready_at<=?""",
            (now + REQUEST_INTERVAL, now),
        )
        if not claimed.rowcount:
            return '成交接口正在冷却，请稍后查看。'
    try:
        sales = _fetch_history(pending)
    except SalesError as exc:
        if exc.delay:
            with closing(_connect()) as connection, connection:
                connection.execute(
                    'UPDATE skinport_sales_clock SET ready_at=MAX(ready_at,?) WHERE id=1', (time.time() + exc.delay,),
                )
        return str(exc)
    fetched = time.time()
    with closing(_connect()) as connection, connection:
        connection.executemany(
            """INSERT INTO skinport_sales VALUES (?,?,?)
               ON CONFLICT(item) DO UPDATE SET fetched_at=excluded.fetched_at, versions=excluded.versions
               WHERE skinport_sales.fetched_at<=excluded.fetched_at""",
            ((name, fetched, json.dumps(versions, ensure_ascii=False, allow_nan=False))
             for name, versions in sales.items()),
        )
    return ''


def read_sales(item):
    with closing(_connect()) as connection:
        row = connection.execute('SELECT fetched_at,versions FROM skinport_sales WHERE item=?', (item,)).fetchone()
    return (row[0], json.loads(row[1])) if row else (None, [])


def volume_trend(windows, recent, baseline, recent_days, baseline_days):
    a, b = windows.get(recent), windows.get(baseline)
    if not a or not b or b['volume'] < a['volume']:
        return None
    previous = (b['volume'] - a['volume']) * recent_days / (baseline_days - recent_days)
    multiple = a['volume'] / previous if previous else None
    move = (a['median'] / b['median'] - 1) * 100 if a['median'] is not None and b['median'] is not None else None
    if move is not None and not math.isfinite(move):
        move = None
    label = '量价变化待确认'
    direction = None
    if not previous or a['volume'] < max(5, 2 * recent_days) or previous < 3 * recent_days:
        label = '可比成交样本偏少'
    elif move is None:
        label = '成交价数据不足'
    elif multiple >= 1.5:
        label = '放量上涨' if move >= 2 else '放量下跌' if move <= -2 else '放量，成交价变化较小'
        direction = 'buy' if move >= 2 else 'sell' if move <= -2 else None
    elif multiple <= 2 / 3:
        label = '缩量上涨' if move >= 2 else '缩量下跌' if move <= -2 else '缩量，成交价变化较小'
    return {'volume': a['volume'], 'previous': previous, 'multiple': multiple, 'price_move': move,
            'label': label, 'direction': direction}


def volume_check(technical, fetched_at, versions, now):
    if not technical or fetched_at is None or not 0 <= now - fetched_at <= SALES_STALE:
        return None
    if len(versions) != 1 or versions[0]['version'] is not None:
        return None
    windows = versions[0]['windows']
    periods = {}
    for period, recent, baseline, days, span in (('day', '24h', '7d', 1, 7), ('week', '7d', '30d', 7, 30)):
        kline = technical.get(period, {}).get('side', 'missing')
        move = volume_trend(windows, recent, baseline, days, span)
        orders = move['direction'] if move else None
        status = 'unconfirmed'
        if orders and kline in ('buy', 'sell'):
            status = 'support' if kline == orders else 'conflict'
        elif orders and kline == 'neutral':
            status = 'lead'
        periods[period] = {'kline': kline, 'sales': move, 'status': status}
    day, week = periods['day'], periods['week']
    blocked_side = None
    if day['status'] == week['status'] == 'conflict' and day['kline'] == week['kline']:
        blocked_side = day['kline']
        label = '日周线与放量成交双双冲突，暂缓原方向计划'
    elif any(p['status'] == 'conflict' for p in periods.values()):
        label = 'K 线与成交出现分歧，优先复核对应周期'
    elif day['status'] == week['status'] == 'support' and day['kline'] == week['kline']:
        label = '放量成交支持日周线同向'
    elif any(p['status'] == 'support' for p in periods.values()):
        label = '一个周期获得成交支持，继续核对另一个周期'
    elif any(p['status'] == 'lead' for p in periods.values()):
        label = '成交出现放量方向，等待 K 线确认'
    else:
        label = '成交暂未给出明确的放量确认'
    return {'fetched_at': fetched_at, 'periods': periods, 'blocked_side': blocked_side, 'label': label}


def volume_blocks(check, side, now):
    return bool(check and check['blocked_side'] == side and 0 <= now - check['fetched_at'] <= SALES_STALE)


def early_volume_conflict(check, now):
    if not check or not 0 <= now - check['fetched_at'] <= SALES_STALE:
        return False
    return any((entry.get('sales') or {}).get('direction') == 'sell'
               for entry in check.get('periods', {}).values())


def buy_volume_points(check, now, *, early):
    if not check or now is None or not 0 <= now - check['fetched_at'] <= SALES_STALE:
        return {}
    points = {}
    for period, entry in check['periods'].items():
        valid_kline = entry['kline'] == 'buy' or (early and period == 'week' and entry['kline'] == 'neutral')
        sales = (entry.get('sales') or {}).get('direction')
        if valid_kline and sales in ('buy', 'sell'):
            points[period] = VOLUME_POINTS_PER_PERIOD if sales == 'buy' else -VOLUME_POINTS_PER_PERIOD
    return points

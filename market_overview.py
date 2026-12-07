from collections import defaultdict
from contextlib import closing
from math import isfinite
from statistics import median

from market_population import POPULATION_MAX, POPULATION_MIN, POPULATION_TTL
from market_scan import _connect
from market_signals import TIMEFRAMES, closed_klines
from names_zh import non_stattrak_sql
from radar_core import FUTURE_TOLERANCE, QUOTE_MAX_AGE, WINDOWS

WEAPON_SECTORS = {
    '步枪': {'AK-47', 'AUG', 'FAMAS', 'Galil AR', 'M4A1-S', 'M4A4', 'SG 553'},
    '狙击枪': {'AWP', 'G3SG1', 'SCAR-20', 'SSG 08'},
    '手枪': {'CZ75-Auto', 'Desert Eagle', 'Dual Berettas', 'Five-SeveN', 'Glock-18', 'P2000',
           'P250', 'R8 Revolver', 'Tec-9', 'USP-S'},
    '冲锋枪': {'MAC-10', 'MP5-SD', 'MP7', 'MP9', 'P90', 'PP-Bizon', 'UMP-45'},
    '重武器': {'M249', 'MAG-7', 'Negev', 'Nova', 'Sawed-Off', 'XM1014'},
}
SECTORS = {weapon: sector for sector, weapons in WEAPON_SECTORS.items() for weapon in weapons}
MIN_BOOK = 5
MIN_COVERAGE = .20
MOVE = .5


def sector_for(item):
    weapon, separator, _ = item.partition(' | ')
    if not separator:
        return None
    if weapon.startswith('★ '):
        return '手套' if weapon.endswith(('Gloves', 'Wraps')) else '刀具'
    return SECTORS.get(weapon.removeprefix('Souvenir '))


def _sample_rows(platform, hours, now):
    offset = hours * 3600
    with closing(_connect()) as connection:
        return connection.execute(
            f"""SELECT s.item,m.label,s.t,s.price,s.supply,n.demand,
                       h.t AS base_at,h.price AS base_price,h.supply AS base_supply,bn.demand AS base_demand
                FROM market_latest l
                JOIN market_items m ON m.run_id=l.run_id AND m.item=l.item
                JOIN market_population p ON p.item=l.item
                JOIN snapshots s ON s.item=l.item AND s.platform=l.platform AND s.t=m.quote_at
                LEFT JOIN snapshots h ON h.item=s.item AND h.platform=s.platform
                  AND h.t=(SELECT MAX(b.t) FROM snapshots b WHERE b.item=s.item AND b.platform=s.platform
                           AND b.t BETWEEN s.t-? AND s.t-? AND b.price>0 AND b.supply>=?)
                LEFT JOIN snapshot_near_orders n ON n.item=s.item AND n.platform=s.platform AND n.t=s.t
                LEFT JOIN snapshot_near_orders bn ON bn.item=h.item AND bn.platform=h.platform AND bn.t=h.t
                WHERE l.platform=? AND s.t BETWEEN ? AND ? AND s.price>0 AND s.supply>=?
                  AND m.signal NOT IN ('risk','volatile') AND {non_stattrak_sql('l.item')}
                  AND p.fetched_at BETWEEN ? AND ? AND p.copies BETWEEN ? AND ?""",
            (offset + WINDOWS[hours], offset, MIN_BOOK, platform, now - QUOTE_MAX_AGE, now + FUTURE_TOLERANCE,
             MIN_BOOK, now - POPULATION_TTL, now, POPULATION_MIN, POPULATION_MAX),
        ).fetchall()


def _movement(row):
    baseline = row['base_price']
    if not baseline:
        return None
    price_pct = (row['price'] / baseline - 1) * 100
    if not isfinite(price_pct):
        return None
    supply_delta = row['supply'] - row['base_supply']
    supply_pct = supply_delta / row['base_supply'] * 100 if row['base_supply'] else None
    demand, old_demand = row['demand'], row['base_demand']
    demand_delta = demand - old_demand if demand is not None and old_demand is not None else None
    demand_pct = demand_delta / old_demand * 100 if demand_delta is not None and old_demand else None
    order_readable = (supply_pct is not None and demand_pct is not None
                      and min(demand, old_demand) >= MIN_BOOK)
    kind = ''
    if order_readable and -1.5 <= price_pct <= 3:
        if supply_delta <= -5 and supply_pct <= -15 and demand_delta >= 5 and demand_pct >= 20:
            kind = '承接迹象'
        elif supply_delta >= 5 and supply_pct >= 15 and demand_delta <= -5 and demand_pct <= -20:
            kind = '抛压迹象'
    return dict(row) | {
        'price_pct': price_pct, 'supply_delta': supply_delta, 'demand_delta': demand_delta,
        'order_readable': order_readable, 'kind': kind,
    }


def _statistics(moves, total, minimum):
    n = len(moves)
    order_n = sum(row['order_readable'] for row in moves)
    prices = [row['price_pct'] for row in moves]
    return {
        'total': total, 'n': n, 'coverage': n / total if total else 0,
        'enough': bool(total and n >= minimum and n / total >= MIN_COVERAGE),
        'median': median(prices) if prices else None,
        'up': sum(p >= MOVE for p in prices) / n if n else None,
        'down': sum(p <= -MOVE for p in prices) / n if n else None,
        'order_n': order_n,
        'support': sum(row['kind'] == '承接迹象' for row in moves),
        'pressure': sum(row['kind'] == '抛压迹象' for row in moves),
    }


def summarize_sectors(rows):
    groups = defaultdict(list)
    for row in rows:
        sector = sector_for(row['item'])
        if sector:
            groups[sector].append(row)
    moves = {sector: [move for row in members if (move := _movement(row))] for sector, members in groups.items()}
    broad_sample = _statistics([move for rows in moves.values() for move in rows], sum(map(len, groups.values())), 20)
    sectors = {}
    for sector, members in groups.items():
        stats = _statistics(moves[sector], len(members), 8)
        relative = None
        labels = []
        if stats['enough']:
            if broad_sample['enough']:
                relative = stats['median'] - broad_sample['median']
                if relative >= .75 and stats['median'] >= MOVE and stats['up'] >= .60:
                    labels.append('相对领涨')
                elif relative <= -.75 and stats['median'] <= -MOVE and stats['down'] >= .60:
                    labels.append('相对走弱')
            if stats['order_n'] >= 6:
                if stats['support'] >= 3 and stats['support'] / stats['order_n'] >= .25:
                    labels.append('挂单承接集中')
                if stats['pressure'] >= 3 and stats['pressure'] / stats['order_n'] >= .25:
                    labels.append('挂单抛压集中')
        sectors[sector] = stats | {
            'relative': relative, 'labels': labels, 'moves': moves[sector],
        }
    return broad_sample, sectors


def market_sample(platform, hours, now):
    return summarize_sectors(_sample_rows(platform, hours, now))


def index_trend(frame, period, now):
    label, _ = TIMEFRAMES[period]
    closed, anchor, duration = closed_klines(frame, period, now)
    closed['MA5'] = closed.c.rolling(5).mean()
    closed['MA10'] = closed.c.rolling(10).mean()
    chart = closed[['t', 'c', 'MA5', 'MA10']].tail(30)
    if len(closed) < 11:
        return {'side': 'missing', 'evidence': f'{label}仅有 {len(closed)} 根已收盘的 K 线。', 'chart': chart}
    recent = closed.tail(11)
    last, previous = recent.iloc[-1], recent.iloc[-2]
    if anchor - last.t > 3 * duration or not recent.bucket.diff().iloc[1:].eq(duration).all():
        return {'side': 'missing', 'evidence': f'{label}数据过期或最近 11 根 K 线不连续。', 'chart': chart}
    if last.c > last.MA5 > last.MA10 > previous.MA10:
        side, name = 'buy', '偏强'
    elif last.c < last.MA5 < last.MA10 < previous.MA10:
        side, name = 'sell', '偏弱'
    else:
        side, name = 'neutral', '震荡'
    evidence = f'{label}{name}。收盘 {last.c:,.2f}，MA5 {last.MA5:,.2f}，MA10 {last.MA10:,.2f}。'
    return {'side': side, 'evidence': evidence, 'chart': chart}


def entry_view(index, trends, day_sample, now):
    if not index or not index['timestamp'] or not -FUTURE_TOLERANCE <= now - index['timestamp'] <= 3600:
        return '数据待更新', '当前缺少 1 小时内的有效大盘指数，等待更新后再判断入场。'
    daily = trends.get('day', {}).get('side', 'missing')
    weekly = trends.get('week', {}).get('side', 'missing')
    rate = index.get('change_pct')
    if ((daily == weekly == 'sell') or (rate is not None and rate <= -1.5 and 'sell' in (daily, weekly))):
        return '暂缓开新仓', '大盘下行证据已出现。先等日线止弱，再复核具体饰品。'
    if day_sample['enough'] and day_sample['down'] >= .65 and day_sample['median'] <= -1:
        return '暂缓开新仓', '同平台 24 小时样本普遍走弱。先等市场上涨范围扩大。'
    if (daily == weekly == 'buy' and rate is not None and rate >= 0 and day_sample['enough']
            and day_sample['median'] >= MOVE and day_sample['up'] >= .55):
        return '可小额试单', '大盘日线、周线和 24 小时市场样本同向。仅复核通过单品买入条件的候选。'
    if (daily == 'buy' and weekly in ('neutral', 'sell') and rate is not None and rate > 0
            and day_sample['enough'] and day_sample['median'] >= MOVE and day_sample['up'] >= .55):
        weekly_note = '周线仍偏弱' if weekly == 'sell' else '周线尚未转强'
        return '回暖观察', f'大盘日线转强，同平台 24 小时上涨范围扩大。{weekly_note}，优先复核承接和相对领涨的板块。'
    if 'missing' in (daily, weekly) or not day_sample['enough']:
        return '先观察', '当前缺少可确认的日周趋势或足够的 24 小时样本。盘中板块变化可先列入观察。'
    return '先观察', '日线、周线和同平台 24 小时样本尚未同时转强，等下一次复核。'

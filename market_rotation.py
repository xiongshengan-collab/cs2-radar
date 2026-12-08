"""Compare same-platform quotes and verifiable routes from leaders to laggards."""

import json
from collections import defaultdict
from statistics import median

from market_item_graph import LIMITED_GROUP, RARITY_LABELS, item_graph, sector_for, skin_family
from market_population import POPULATION_MAX, POPULATION_MIN, POPULATION_TTL
from names_zh import non_stattrak_sql
from radar_core import FUTURE_TOLERANCE, QUOTE_MAX_AGE, WINDOWS, quotes, snapshot_rows

CASE_BATCH = 14
CASE_INTERVAL = 30 * 60
ROTATION_INTERVAL = 120
REPORT_MAX_AGE = 3 * ROTATION_INTERVAL
HOUR = 3600
MIN_BOOK = 5
MAX_LAGGARD_DAY = 3.0
MAX_LAGGARD_WEEK = 8.0
MAX_ROTATION_POINTS = 3
EDGE_LABEL = {
    'trade_up': '同收藏品汰换原料', 'gold': '同箱红皮汰换稀有物品',
    'case': '同箱产出', 'collection': '同收藏品', 'sector': '同类板块',
}


def rotation_status(entry):
    if entry.get('extended'):
        return '近 7 日与 24 小时均已拉升'
    if not entry['book_confirmed']:
        return '低涨幅预观察 · 等盘口承接'
    if entry['week'] is None:
        return '待核验近 7 日涨幅'
    if entry['daily'] in (None, 'missing') or entry['weekly'] in (None, 'missing'):
        return '待复核日周线'
    if entry['daily'] == entry['weekly'] == 'buy':
        return '日周线偏强 · 核对买入条件'
    return '盘口承接 · 等日周线确认'

SCHEMA = """
CREATE TABLE IF NOT EXISTS market_case_quotes (
    platform TEXT NOT NULL, item TEXT NOT NULL, checked_at INTEGER NOT NULL, quote_at INTEGER,
    PRIMARY KEY(platform,item)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS market_rotation_reports (
    platform TEXT PRIMARY KEY, computed_at INTEGER NOT NULL, detail TEXT NOT NULL
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS market_rotation_targets (
    platform TEXT NOT NULL, item TEXT NOT NULL, quote_at INTEGER NOT NULL, score REAL NOT NULL, detail TEXT NOT NULL,
    PRIMARY KEY(platform,item)
) WITHOUT ROWID;
"""


def due_case_names(connection, platform, now):
    names = tuple(item_graph()['cases'])
    placeholders = ','.join('?' for _ in names)
    return [row[0] for row in connection.execute(
        f"""SELECT c.item FROM market_catalog c
            LEFT JOIN market_case_quotes q ON q.item=c.item AND q.platform=?
            WHERE c.item IN ({placeholders}) AND COALESCE(q.checked_at,0)<=?
            ORDER BY COALESCE(q.checked_at,0),c.item LIMIT ?""",
        (platform, *names, now - CASE_INTERVAL, CASE_BATCH),
    )]


def case_observations(platform, names, records, now):
    observations, stored = [], []
    for name in names:
        frame = quotes(records.get(name, []), now=now)
        rows = snapshot_rows(name, frame.loc[frame.platform == platform])
        stored.extend(rows)
        observations.append((platform, name, int(now), rows[0][2] if rows and rows[0][4] >= MIN_BOOK else None))
    return observations, stored


def _samples(connection, platform, now, probe=None):
    item, result = probe if probe is not None else (None, {})
    return connection.execute(
        f"""WITH latest_skins AS (
                SELECT l.item,m.label,p.copies,
                       CASE WHEN l.item=:item THEN :quote_at ELSE m.quote_at END AS quote_at,
                       CASE WHEN l.item=:item THEN :signal ELSE m.signal END AS signal,
                       CASE WHEN l.item=:item THEN :detail ELSE m.detail END AS detail
                FROM market_latest l
                JOIN market_items m ON m.run_id=l.run_id AND m.item=l.item
                JOIN market_population p ON p.item=l.item
                WHERE l.platform=:platform AND {non_stattrak_sql('l.item')}
                  AND p.copies BETWEEN :population_min AND :population_max
                  AND p.fetched_at BETWEEN :population_fresh AND :now
            ), current AS (
                SELECT item,label,quote_at,copies,
                       json_extract(detail,'$.technical.day.side') AS daily,
                       json_extract(detail,'$.technical.week.side') AS weekly,
                       json_extract(detail,'$.technical.day.chart[#-1].c') AS close_recent,
                       json_extract(detail,'$.technical.day.chart[#-8].c') AS close_prior,
                       json_extract(detail,'$.technical.day.chart[#-1].t') AS day_recent,
                       json_extract(detail,'$.technical.day.chart[#-8].t') AS day_prior
                FROM latest_skins
                WHERE quote_at BETWEEN :fresh AND :future AND signal IN ('buy','sell','wait','review')
                UNION ALL
                SELECT q.item,c.label,q.quote_at,NULL,NULL,NULL,NULL,NULL,NULL,NULL
                FROM market_case_quotes q JOIN market_catalog c ON c.item=q.item
                WHERE q.platform=:platform AND q.quote_at BETWEEN :fresh AND :future
            )
            SELECT c.*,s.price,s.supply,n.demand,
                   b.price AS base_price,b.supply AS base_supply,bn.demand AS base_demand,
                   h.price AS hour_price,w.price AS week_price
            FROM current c JOIN snapshots s ON s.item=c.item AND s.platform=:platform AND s.t=c.quote_at
            LEFT JOIN snapshot_near_orders n ON n.item=s.item AND n.platform=s.platform AND n.t=s.t
            LEFT JOIN snapshots b ON b.item=s.item AND b.platform=s.platform
              AND b.t=(SELECT MAX(t) FROM snapshots WHERE item=s.item AND platform=s.platform
                       AND t BETWEEN s.t-:day_window AND s.t-86400 AND price>0 AND supply>=:minimum)
            LEFT JOIN snapshot_near_orders bn ON bn.item=b.item AND bn.platform=b.platform AND bn.t=b.t
            LEFT JOIN snapshots h ON h.item=s.item AND h.platform=s.platform
              AND h.t=(SELECT MAX(t) FROM snapshots WHERE item=s.item AND platform=s.platform
                       AND t BETWEEN s.t-:hour_window AND s.t-3600 AND price>0 AND supply>=:minimum)
            LEFT JOIN snapshots w ON w.item=s.item AND w.platform=s.platform
              AND w.t=(SELECT MAX(t) FROM snapshots WHERE item=s.item AND platform=s.platform
                       AND t BETWEEN s.t-:week_window AND s.t-604800 AND price>0 AND supply>=:minimum)
            WHERE s.price>0 AND s.supply>=:minimum""",
        {'platform': platform, 'now': now, 'fresh': now - QUOTE_MAX_AGE, 'future': now + FUTURE_TOLERANCE,
         'population_min': POPULATION_MIN, 'population_max': POPULATION_MAX, 'population_fresh': now - POPULATION_TTL,
         'day_window': 86400 + WINDOWS[24], 'hour_window': HOUR + WINDOWS[1], 'week_window': 7 * 86400 + 6 * HOUR,
         'minimum': MIN_BOOK, 'item': item, 'quote_at': result.get('quote_at'),
         'signal': result.get('signal'), 'detail': json.dumps({'technical': result.get('technical')})},
    ).fetchall()


def _pct(current, prior):
    return 100 * (current / prior - 1) if current is not None and prior else None


def _sample(row):
    if not row['base_price'] or not row['hour_price']:
        return None
    demand_change = None if row['demand'] is None or row['base_demand'] is None else row['demand'] - row['base_demand']
    week = _pct(row['price'], row['week_price'])
    week_source = '同平台报价'
    recent, older = row['day_recent'], row['day_prior']
    if (week is None and recent and older and recent - older == 7 * 86400
            and -FUTURE_TOLERANCE <= row['quote_at'] - recent <= 3 * 86400):
        week = _pct(row['close_recent'], row['close_prior'])
        week_source = '同平台已收盘日线'
    return dict(row) | {
        'family': skin_family(row['item']), 'sector': sector_for(row['item']),
        'day': _pct(row['price'], row['base_price']), 'past': _pct(row['hour_price'], row['base_price']),
        'hour': _pct(row['price'], row['hour_price']), 'week': week, 'week_source': week_source,
        'supply_delta': row['supply'] - row['base_supply'], 'supply_pct': _pct(row['supply'], row['base_supply']),
        'demand_delta': demand_change, 'demand_pct': _pct(row['demand'], row['base_demand']),
    }


def _supported(move, *, leader=False):
    if not (move['demand'] is not None and move['base_demand'] is not None
            and min(move['demand'], move['base_demand']) >= MIN_BOOK):
        return False
    supply = move['supply_delta'] <= -5 and move['supply_pct'] <= -10
    demand = move['demand_delta'] >= 3 and move['demand_pct'] >= 15
    if leader:
        return (supply or demand) and move['demand_pct'] >= -15 and move['supply_pct'] <= 15
    return supply and demand


def _is_leader(move, broad_move):
    return (max(3.5, broad_move + 1.5) <= move['day'] <= 20 and move['past'] >= 2.5
            and move['hour'] >= -1.5 and move['daily'] != 'sell' and _supported(move, leader=True))


def _is_laggard(move):
    return (move['copies'] is not None and -1.5 <= move['day'] <= MAX_LAGGARD_DAY and move['past'] <= 2
            and -1 <= move['hour'] <= 2.5 and (move['week'] is None or -5 <= move['week'] <= MAX_LAGGARD_WEEK)
            and 'sell' not in (move['daily'], move['weekly'])
            and move['demand'] is not None and move['base_demand'] is not None
            and min(move['demand'], move['base_demand']) >= MIN_BOOK
            and move['demand_pct'] >= -15 and move['supply_pct'] <= 15)


def _market_leaders(moves, leaders, key, minimum):
    groups = defaultdict(list)
    for move in moves:
        if group := key(move):
            groups[group].append(move)
    return {group: max(qualified, key=lambda m: (m['day'], m['demand'], m['item']))
            for group, members in groups.items() if len(members) >= minimum
            and sum(member['day'] >= .5 for member in members) >= 3
            and (qualified := [member for member in members if member['item'] in leaders])}


def _catalog_edges(move, graph, labels, family_leaders, case_leaders, collection_leaders):
    family = move['family']
    for group, grade in graph['member_collections'].get(family.removeprefix('Souvenir '), ()):
        if group == LIMITED_GROUP:
            continue
        name, tiers = graph['collections'][group]
        higher = tiers.get(str(grade + 1), ())
        for parent in higher:
            if leader := family_leaders.get(parent):
                souvenir = '可用纪念品作为符合条件的输入，产出为普通款。' if family.startswith('Souvenir ') else ''
                yield ('trade_up', name, leader, f'{RARITY_LABELS[grade + 1]}属于该收藏品的下一档。'
                       f'汰换用 10 件同级输入，该系列下一档有 {len(higher)} 种基础产出。{souvenir}')
        if leader := collection_leaders.get(group):
            yield ('collection', name, leader, '同收藏品题材出现领涨与盘口支持。')
    sources = graph['member_cases'].get(family, ())
    for case in sources:
        name = labels.get(case, case)
        if leader := case_leaders.get(case):
            yield ('case', name, leader, f'该箱含此饰品系列，目录共核实 {len(sources)} 条普通武器箱来源。')
        contents = graph['cases'][case]
        if family in contents['covert']:
            for parent in contents['special']:
                if leader := family_leaders.get(parent):
                    yield ('gold', name, leader, f'该箱的普通隐秘级属于这条稀有池路径，'
                           f'以 5 件符合规则的输入汰换。该箱稀有池有 {len(contents["special"])} 种基础款。')


def _matched(move, edge):
    kind, _, leader, _ = edge
    if (leader['family'] == move['family'] or abs(leader['quote_at'] - move['quote_at']) > 30 * 60
            or leader['day'] - move['day'] < 3 or leader['past'] - move['past'] < 2):
        return None
    supported = _supported(move)
    if not supported and kind == 'sector':
        return None
    return _rotation_entry(move, edge, supported)


def _rotation_entry(move, edge, supported):
    kind, group, leader, explanation = edge
    grade = {'trade_up': 24, 'gold': 24, 'case': 20, 'collection': 16, 'sector': 10}[kind]
    score = round(grade + min(22., 2.2 * leader['day']) + min(16., 2 * (leader['day'] - move['day']))
                  + min(12., max(0., -move['supply_pct'] / 2)) + min(12., max(0., move['demand_pct'] / 3))
                  + (7 if move['week'] is not None else 0)
                  + (7 if move['daily'] == move['weekly'] == 'buy' else 0), 1)
    return {
        'item': move['item'], 'label': move['label'], 'quote_at': move['quote_at'], 'score': score,
        'kind': kind, 'group': group, 'leader': leader['item'], 'leader_label': leader['label'],
        'leader_quote_at': leader['quote_at'], 'book_confirmed': supported,
        'leader_day': round(leader['day'], 2), 'leader_past': round(leader['past'], 2),
        'day': round(move['day'], 2), 'past': round(move['past'], 2), 'hour': round(move['hour'], 2),
        'week': round(move['week'], 2) if move['week'] is not None else None,
        'week_source': move['week_source'], 'daily': move['daily'], 'weekly': move['weekly'],
        'supply_delta': move['supply_delta'], 'supply_pct': round(move['supply_pct'], 2),
        'demand_delta': move['demand_delta'], 'demand_pct': round(move['demand_pct'], 2),
        'listing_ratio': round(100 * move['supply'] / move['copies'], 3),
        'relation': explanation,
    }


def _extended(move, edge):
    kind, _, leader, _ = edge
    if (kind not in ('case', 'gold', 'trade_up', 'collection')
            or move['week'] is None or move['week'] <= MAX_LAGGARD_WEEK
            or move['day'] < MAX_LAGGARD_DAY or abs(leader['quote_at'] - move['quote_at']) > 30 * 60
            or leader['family'] == move['family'] or leader['past'] - move['past'] < 1
            or move['demand_pct'] is None):
        return None
    return _rotation_entry(move, edge, False) | {'extended': True}


def analyze_rotation(rows, graph):
    labels = {row['item']: row['label'] for row in rows}
    moves = [move for row in rows if (move := _sample(row))]
    wear_moves = [move for move in moves if move['copies'] is not None]
    broad_move = median(m['day'] for m in wear_moves) if len(wear_moves) >= 20 else 0.
    leaders = {move['item']: move for move in moves if _is_leader(move, broad_move)}
    sector_leaders = _market_leaders(wear_moves, leaders, lambda m: m['sector'], 8)
    family_leaders, collections = {}, defaultdict(list)
    for move in sorted(wear_moves, key=lambda m: m['day']):
        if move['item'] in leaders:
            family_leaders[move['family']] = move
        for group, _ in graph['member_collections'].get(move['family'].removeprefix('Souvenir '), ()):
            if group != LIMITED_GROUP:
                collections[group].append(move)
    collection_leaders = {group: max(matches, key=lambda m: m['day']) for group, members in collections.items()
                          if len(members) >= 3 and (matches := [m for m in members if m['item'] in leaders])}
    case_leaders = {name: leaders[name] for name in graph['cases'] if name in leaders}
    targets, risks = [], []
    for move in wear_moves:
        low = _is_laggard(move)
        heat = move['week'] is not None and move['week'] > MAX_LAGGARD_WEEK and move['day'] >= MAX_LAGGARD_DAY
        if not (low or heat):
            continue
        edges = list(_catalog_edges(move, graph, labels, family_leaders, case_leaders, collection_leaders))
        if leader := sector_leaders.get(move['sector']):
            edges.append(('sector', move['sector'], leader, '同类中已有领涨与上涨扩散，候选盘口出现承接。'))
        describe = _matched if low else _extended
        matches = [match for edge in edges if (match := describe(move, edge))]
        if matches:
            (targets if low else risks).append(max(matches, key=lambda match: (
                match['book_confirmed'], match['score'], match['leader_day'],
            )))
    listed = ([('板块', group, leader) for group, leader in sector_leaders.items()]
              + [('收藏品', graph['collections'][group][0], leader) for group, leader in collection_leaders.items()]
              + [('武器箱', leader['label'], leader) for leader in case_leaders.values()])
    leader_rows = [{'kind': kind, 'group': group, 'item': lead['item'], 'label': lead['label'],
                    'day': round(lead['day'], 2), 'past': round(lead['past'], 2),
                    'supply_delta': lead['supply_delta'], 'demand_delta': lead['demand_delta']}
                   for kind, group, lead in sorted(listed, key=lambda entry: -entry[2]['day'])]
    case_moves = {move['item']: move['day'] for move in moves if move['copies'] is None}
    cases = [{'item': row['item'], 'label': row['label'], 'price': row['price'], 'supply': row['supply'],
              'demand': row['demand'], 'quote_at': row['quote_at'], 'day': case_moves.get(row['item'])}
             for row in rows if row['copies'] is None]
    return {
        'eligible': sum(row['copies'] is not None for row in rows), 'comparable': len(wear_moves),
        'case_quotes': len(cases), 'cases': sorted(cases, key=lambda row: row['label']),
        'case_comparable': len(moves) - len(wear_moves), 'case_total': len(graph['cases']),
        'leaders': leader_rows,
        'targets': sorted(targets, key=lambda item: (not item['book_confirmed'], -item['score'], item['item'])),
        'risks': risks,
    }


def update_rotation(connection, platform, now):
    report = analyze_rotation(_samples(connection, platform, now), item_graph())
    targets = report.pop('targets') + report.pop('risks')
    with connection:
        connection.execute(
            """INSERT INTO market_rotation_reports VALUES (?,?,?)
               ON CONFLICT(platform) DO UPDATE SET computed_at=excluded.computed_at,detail=excluded.detail""",
            (platform, int(now), json.dumps(report, ensure_ascii=False)),
        )
        connection.execute('DELETE FROM market_rotation_targets WHERE platform=?', (platform,))
        connection.executemany(
            'INSERT INTO market_rotation_targets VALUES (?,?,?,?,?)',
            ((platform, entry['item'], entry['quote_at'], entry['score'], json.dumps(entry, ensure_ascii=False))
             for entry in targets),
        )


LIVE_LEADER = """
    (EXISTS(
        SELECT 1 FROM market_case_quotes q WHERE q.platform=t.platform
          AND q.item=json_extract(t.detail,'$.leader') AND q.quote_at=json_extract(t.detail,'$.leader_quote_at')
    ) OR EXISTS(
        SELECT 1 FROM market_latest a JOIN market_items g ON g.run_id=a.run_id AND g.item=a.item
        WHERE a.platform=t.platform AND a.item=json_extract(t.detail,'$.leader')
          AND g.quote_at=json_extract(t.detail,'$.leader_quote_at') AND g.signal IN ('buy','sell','wait','review')
    ))
"""


def rotation_join(platform, item, quote_at, *, bounds='? AND ?'):
    return f"""LEFT JOIN market_rotation_reports rr ON rr.platform={platform} AND rr.computed_at BETWEEN {bounds}
               LEFT JOIN market_rotation_targets t ON t.platform=rr.platform AND t.item={item}
                 AND t.quote_at={quote_at} AND {LIVE_LEADER}"""


def rotation_detail_sql(platform, item, quote_at):
    return f"""(SELECT json_set(t.detail,'$.observed_at',rr.computed_at)
                FROM market_rotation_targets t JOIN market_rotation_reports rr ON rr.platform=t.platform
                WHERE t.platform={platform} AND t.item={item} AND t.quote_at={quote_at}
                  AND rr.computed_at BETWEEN :rotation_after AND :now AND {LIVE_LEADER})"""


def recheck_rotation(connection, platform, item, result, now):
    if result.get('quote_at') is None or result.get('signal') not in ('buy', 'sell', 'wait', 'review'):
        return None
    report = analyze_rotation(_samples(connection, platform, now, probe=(item, result)), item_graph())
    return next((entry | {'observed_at': int(now)} for entry in (*report['targets'], *report['risks'])
                 if entry['item'] == item and entry['quote_at'] == result['quote_at']), None)

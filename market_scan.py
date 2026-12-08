import json
import logging
import os
import sqlite3
import threading
import time
import traceback
from contextlib import closing
from pathlib import Path
from uuid import uuid4

import pandas as pd

from decision_summary import decision_evidence
from market_alerts import SCHEMA as ALERT_SCHEMA, deliver_next, ensure_trigger_score, notify_exit, record_buy_alert
from market_entry import LOW_ENTRY_STAGE
from market_population import (
    PAGE_INTERVAL, POPULATION_MAX, POPULATION_MIN, POPULATION_TTL, USER_AGENT,
    PopulationError, fetch_counts, page_client, read_robots,
)
from market_rotation import (
    MAX_ROTATION_POINTS, REPORT_MAX_AGE, ROTATION_INTERVAL, SCHEMA as ROTATION_SCHEMA, case_observations,
    due_case_names, recheck_rotation, rotation_join, update_rotation,
)
from market_signals import (
    ACTION_QUOTE_AGE, BEHAVIOR_VERSION, EARLY_BUY_MIN, TIMEFRAMES, assess, confirm,
    market_patterns, reclassify_risk, trend,
    with_market_score,
)
from market_volume import (
    MAX_BUY_VOLUME_POINTS, SALES_BATCH, SALES_SCHEMA, SALES_TTL, read_sales, refresh_sales, volume_check,
)
from names_zh import WEARS, is_stattrak, non_stattrak_sql
from radar_core import QUOTE_MAX_AGE, candles, db, history, quotes, save, snapshot_rows, write_snapshots
from steam_mcp import MCPError, call, call_klines
from steam_open import (
    BATCH_INTERVAL, BATCH_SIZE, CATALOG_INTERVAL, SteamOpenError, batch_prices, catalog, client,
    item_klines, item_prices,
)
from steam_watch import monitored_positions, next_position, sync_steam
from public_inventory import InventoryError
from trade_availability import delivery_status, exit_state
from trade_plan import trade_plan

LEASE_SECONDS = 180
OPEN_KLINE_INTERVAL = .65
MCP_KLINE_COOLDOWN = 300

SCHEMA = """
CREATE TABLE IF NOT EXISTS market_catalog (
    item TEXT PRIMARY KEY, label TEXT NOT NULL, fetched_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS market_runs (
    id INTEGER PRIMARY KEY, platform TEXT NOT NULL, fee REAL NOT NULL,
    state TEXT NOT NULL, owner TEXT NOT NULL, lease_until REAL NOT NULL,
    started_at INTEGER NOT NULL, catalog_at INTEGER,
    total INTEGER NOT NULL DEFAULT 0, processed INTEGER NOT NULL DEFAULT 0,
    valid INTEGER NOT NULL DEFAULT 0, note TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS market_items (
    run_id INTEGER NOT NULL, item TEXT NOT NULL, label TEXT NOT NULL,
    signal TEXT, quote_at INTEGER, buy INTEGER, sell INTEGER, coverage INTEGER,
    risks INTEGER, detail TEXT, PRIMARY KEY (run_id, item)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS market_items_signal ON market_items(run_id, signal, quote_at);
CREATE TABLE IF NOT EXISTS market_timing (name TEXT PRIMARY KEY, ready_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS market_wear_runs (
    run_id INTEGER PRIMARY KEY, checked INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS market_wear_queue (
    run_id INTEGER NOT NULL, family TEXT NOT NULL, item TEXT NOT NULL,
    choices TEXT NOT NULL, step INTEGER NOT NULL DEFAULT 0,
    done INTEGER NOT NULL DEFAULT 0, review INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(run_id, family), UNIQUE(run_id, item)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS market_wear_pending ON market_wear_queue(run_id, done, family);
CREATE INDEX IF NOT EXISTS market_wear_review ON market_wear_queue(run_id, review);
CREATE TABLE IF NOT EXISTS market_latest (
    platform TEXT NOT NULL, family TEXT NOT NULL, run_id INTEGER NOT NULL, item TEXT NOT NULL,
    patterns INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(platform, family)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS market_latest_item ON market_latest(platform,item);
CREATE TABLE IF NOT EXISTS market_watch (
    platform TEXT PRIMARY KEY, enabled INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS market_population (
    item TEXT PRIMARY KEY, copies INTEGER, fetched_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS market_population_runs (
    run_id INTEGER PRIMARY KEY, skipped INTEGER NOT NULL DEFAULT 0,
    unknown INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS market_holders (
    item TEXT PRIMARY KEY, holders INTEGER NOT NULL, fetched_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS market_position_reviews (
    item TEXT NOT NULL, platform TEXT NOT NULL, fee REAL NOT NULL, observed_at REAL NOT NULL,
    detail TEXT NOT NULL, PRIMARY KEY(item,platform)
);
CREATE TABLE IF NOT EXISTS market_supply_events (
    platform TEXT NOT NULL, item TEXT NOT NULL, label TEXT NOT NULL, quote_at INTEGER NOT NULL,
    hours INTEGER NOT NULL, baseline_at INTEGER NOT NULL, old_supply INTEGER NOT NULL, supply INTEGER NOT NULL,
    supply_pct REAL NOT NULL, price_pct REAL, demand_delta INTEGER, kind TEXT NOT NULL,
    PRIMARY KEY(platform,item,hours,quote_at)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS market_supply_recent ON market_supply_events(platform,hours,quote_at DESC);
"""


def _connect():
    connection = db()
    connection.row_factory = sqlite3.Row
    try:
        connection.executescript(SCHEMA + ALERT_SCHEMA + SALES_SCHEMA + ROTATION_SCHEMA)
        ensure_trigger_score(connection)
    except sqlite3.Error:
        connection.close()
        raise
    return connection


def _last_run(connection, platform):
    return connection.execute(
        """SELECT r.*, w.checked, p.run_id AS population_run, p.skipped, p.unknown,
                  COALESCE(s.enabled, 0) AS enabled
           FROM market_runs r JOIN market_wear_runs w ON w.run_id=r.id
           LEFT JOIN market_population_runs p ON p.run_id=r.id
           LEFT JOIN market_watch s ON s.platform=r.platform
           WHERE r.platform=? ORDER BY r.id DESC LIMIT 1""", (platform,),
    ).fetchone()


def progress(platform):
    with closing(_connect()) as connection:
        run = _last_run(connection, platform)
        if run is None:
            return None
        status = dict(run)
        now = time.time()
        if run['state'] in ('running', 'pausing') and run['lease_until'] <= now:
            status.update(state='paused', note='后台进程已中断，可以继续扫描。')
        status['fresh'] = connection.execute(
            f"""SELECT COUNT(*) FROM market_latest l
               JOIN market_items m ON m.run_id=l.run_id AND m.item=l.item
               JOIN market_population p ON p.item=m.item
               WHERE l.platform=? AND m.quote_at>=? AND p.fetched_at>=?
               AND p.copies BETWEEN ? AND ? AND {non_stattrak_sql('m.item')}""",
            (platform, now - QUOTE_MAX_AGE, now - POPULATION_TTL, POPULATION_MIN, POPULATION_MAX),
        ).fetchone()[0]
        status['last_quote'] = connection.execute(
            f"SELECT MAX(quote_at) FROM market_items WHERE run_id=? AND {non_stattrak_sql('item')}", (run['id'],),
        ).fetchone()[0]
        status['total'], status['processed'], status['reviews'] = connection.execute(
            f"""SELECT COUNT(*), COALESCE(SUM(done),0), COALESCE(SUM(review),0)
                FROM market_wear_queue WHERE run_id=? AND {non_stattrak_sql('item')}""", (run['id'],),
        ).fetchone()
        timing = connection.execute("SELECT ready_at FROM market_timing WHERE name='batch'").fetchone()
        status['next_at'] = timing['ready_at'] if timing else now
        status['population_ready'] = connection.execute(
            f"""SELECT COUNT(*) FROM market_wear_queue q JOIN market_population p ON p.item=q.item
               WHERE q.run_id=? AND q.done=0 AND p.fetched_at>=? AND p.copies BETWEEN ? AND ?
               AND {non_stattrak_sql('q.item')}""",
            (run['id'], now - POPULATION_TTL, POPULATION_MIN, POPULATION_MAX),
        ).fetchone()[0]
        status['population_cached'] = connection.execute(
            f"SELECT COUNT(*) FROM market_population WHERE fetched_at>=? AND copies IS NOT NULL AND {non_stattrak_sql('item')}",
            (now - POPULATION_TTL,),
        ).fetchone()[0]
        return status


def standings(run_id, signal, include_old=False, term='', min_buy=EARLY_BUY_MIN, *, review_type=None, pattern_kinds=()):
    now = time.time()
    filters = [
        'l.platform=(SELECT platform FROM market_runs WHERE id=?)',
        'p.fetched_at>=?', 'p.copies BETWEEN ? AND ?', non_stattrak_sql('m.item'),
    ]
    params = [run_id, now - POPULATION_TTL, POPULATION_MIN, POPULATION_MAX]
    if signal == 'patterns':
        filters.append('l.patterns>0')
    elif signal == 'watch':
        filters.extend(("m.signal IN ('wait','review','buy')",
                        """(json_extract(m.detail,'$.buy_setup')=1
                          OR json_type(m.detail,'$.low_entry')='object'
                          OR (json_extract(m.detail,'$.book_support.sustained')=1 AND json_type(m.detail,'$.technical') IS NULL)
                          OR (t.detail IS NOT NULL AND NOT COALESCE(json_extract(t.detail,'$.extended'),0)))"""))
    elif signal == 'buy':
        filters.append("(m.signal='buy' OR (m.signal='wait' AND json_extract(m.detail, '$.candidate')='buy'))")
        filters.append('m.buy>=?')
        params.append(max(min_buy, EARLY_BUY_MIN) - MAX_BUY_VOLUME_POINTS - MAX_ROTATION_POINTS)
    elif signal == 'wait':
        filters.append("m.signal IN ('wait','buy')")
    elif signal != 'all':
        filters.append('m.signal=?')
        params.append(signal)
    if review_type is not None:
        filters.append("EXISTS (SELECT 1 FROM json_each(m.detail,'$.review_types') WHERE value=?)")
        params.append(review_type)
    if pattern_kinds:
        kinds = ','.join('?' for _ in pattern_kinds)
        filters.append(f"EXISTS (SELECT 1 FROM json_each(m.detail,'$.patterns') j WHERE json_extract(j.value,'$.kind') IN ({kinds}))")
        params.extend(pattern_kinds)
    if not include_old and signal != 'unpriced':
        filters.append('m.quote_at>=?')
        max_age = ACTION_QUOTE_AGE if signal in ('buy', 'sell', 'watch') else QUOTE_MAX_AGE
        params.append(now - max_age)
    if term.strip():
        filters.append('(instr(lower(m.item), lower(?))>0 OR instr(m.label, ?)>0)')
        params.extend([term.strip(), term.strip()])
    order = {
        'buy': 'buy DESC', 'sell': 'sell DESC', 'risk': 'risks DESC',
        'volatile': "MAX(ABS(COALESCE(json_extract(m.detail,'$.flow.24.price_pct'),0)), "
                    "ABS(COALESCE(json_extract(m.detail,'$.flow.1.price_pct'),0))) DESC",
        'patterns': """EXISTS (SELECT 1 FROM json_each(m.detail,'$.patterns') j
                       WHERE json_extract(j.value,'$.confidence') IN ('book','confirmed','neckline')) DESC""",
        'watch': "m.signal='wait' DESC, json_extract(m.detail, '$.metrics.modeled_edge') DESC",
    }.get(signal, 'risks DESC, MAX(COALESCE(buy,0), COALESCE(sell,0)) DESC')
    limit = '' if signal in ('buy', 'watch', 'wait') else 'LIMIT 100'
    with closing(_connect()) as connection:
        rows = connection.execute(
            f'SELECT m.run_id,m.item,m.label,m.detail,r.fee,p.copies,p.fetched_at,h.holders,'
            f's.fetched_at AS sales_at,s.versions AS sales_versions,'
            f'json_set(t.detail,\'$.observed_at\',rr.computed_at) AS rotation_detail FROM market_latest l '
            f'JOIN market_items m ON m.run_id=l.run_id AND m.item=l.item '
            f'JOIN market_population p ON p.item=m.item '
            f'LEFT JOIN market_holders h ON h.item=p.item AND h.fetched_at>=p.fetched_at '
            f'LEFT JOIN skinport_sales s ON s.item=m.item '
            f'JOIN market_runs r ON r.id=m.run_id {rotation_join("l.platform", "l.item", "m.quote_at")} '
            f'WHERE {" AND ".join(filters)} ORDER BY {order}, m.quote_at DESC, m.item {limit}',
            (now - REPORT_MAX_AGE, now, *params),
        ).fetchall()
    records = [dict(_review_with_market_data(row, now),
        item=row['item'], label=row['label'], round_id=row['run_id'], fee=row['fee'],
        population=row['copies'], population_at=row['fetched_at'], holders=row['holders'],
    ) for row in rows]
    if signal == 'watch':
        records = [row for row in records if row['signal'] in ('wait', 'review')
                   and (row.get('buy_setup') or row.get('low_entry')
                        or ((row.get('book_support') or {}).get('sustained') and not row.get('technical'))
                        or (row.get('rotation') and not row['rotation'].get('extended')))]
    elif signal in ('buy', 'wait'):
        records = [row for row in records if row['signal'] == signal]
    if signal == 'buy':
        records = [row for row in records if row['buy'] >= max(min_buy, EARLY_BUY_MIN)]
        records.sort(key=lambda row: (row.get('buy_stage') != LOW_ENTRY_STAGE, -row['buy'], -(row['quote_at'] or 0), row['item']))
    elif signal == 'watch':
        records.sort(key=lambda row: (bool(row.get('buy_heat')), not bool((row.get('low_entry') or {}).get('sustained')),
                                      not bool(row.get('low_entry')), row.get('buy_rotation_points', 0) <= 0,
                                      not bool((row.get('rotation') or {}).get('book_confirmed'))))
    return records[:100]


def _review_with_market_data(row, now):
    detail = json.loads(row['detail'])
    detail.pop('rotation', None)
    if rotation := row['rotation_detail']:
        detail['rotation'] = json.loads(rotation)
    check = volume_check(
        detail.get('technical'), row['sales_at'], json.loads(row['sales_versions'] or '[]'), now,
    )
    return with_market_score(detail, check, now)


def _refresh_priority_sales(platform):
    now = time.time()
    try:
        with closing(_connect()) as connection:
            rows = connection.execute(
                f"""WITH focus AS (
                    SELECT e.item,e.quote_at,CASE WHEN e.kind IN ('support','pressure') THEN 0 ELSE 2 END AS priority
                    FROM market_supply_events e WHERE e.platform=? AND e.quote_at>=? AND e.kind!='unverified'
                    UNION ALL
                    SELECT l.item,m.quote_at,CASE WHEN json_type(m.detail,'$.low_entry')='object' THEN -1 ELSE 1 END
                    FROM market_latest l
                    JOIN market_items m ON m.run_id=l.run_id AND m.item=l.item
                    WHERE l.platform=? AND m.quote_at>=? AND
                    (m.signal IN ('buy','sell') OR json_extract(m.detail,'$.buy_setup')=1
                     OR json_type(m.detail,'$.low_entry')='object')
                )
                SELECT f.item FROM focus f LEFT JOIN skinport_sales s ON s.item=f.item
                WHERE (s.fetched_at IS NULL OR s.fetched_at<?) AND instr(f.item,',')=0
                AND {non_stattrak_sql('f.item')}
                GROUP BY f.item ORDER BY MIN(f.priority),MAX(f.quote_at) DESC,f.item LIMIT ?""",
                (platform, now - 2 * 3600, platform, now - ACTION_QUOTE_AGE, now - SALES_TTL, SALES_BATCH),
            ).fetchall()
        if rows:
            refresh_sales([row['item'] for row in rows])
        with closing(_connect()) as connection, connection:
            connection.execute('BEGIN IMMEDIATE')
            _record_buy_observations(connection, platform, time.time())
    except sqlite3.Error:
        logging.getLogger(__name__).warning('本次成交量采集暂无法访问数据库。')


def supply_observations(platform, hours, since, *, term='', item=None):
    filters = ['platform=?', 'hours=?', 'quote_at>=?', non_stattrak_sql('item')]
    params = [platform, hours, since]
    if item is not None:
        filters.append('item=?')
        params.append(item)
    if term.strip():
        filters.append('(instr(lower(item), lower(?))>0 OR instr(label, ?)>0)')
        params.extend([term.strip(), term.strip()])
    with closing(_connect()) as connection:
        order = 'quote_at DESC' if item is not None else (
            "(kind IN ('support','pressure')) DESC, (kind='unverified'), quote_at DESC, ABS(supply_pct) DESC"
        )
        latest = '' if item is not None else 'WHERE position=1'
        return [dict(row) for row in connection.execute(
            f"""WITH events AS (
                    SELECT *, ROW_NUMBER() OVER (PARTITION BY item ORDER BY quote_at DESC) AS position
                    FROM market_supply_events WHERE {' AND '.join(filters)}
                )
                SELECT * FROM events {latest} ORDER BY {order}, item LIMIT 100""", params,
        )]


def _observation_time(result, checked_at):
    observed = result.get('quote_at') or result.get('metrics', {}).get('source_time')
    return observed if observed and 0 < observed <= time.time() + 300 else checked_at


def save_position_review(platform, item, fee, result):
    if is_stattrak(item):
        return
    observed_at = _observation_time(result, time.time())
    with closing(_connect()) as connection, connection:
        connection.execute(
            """INSERT INTO market_position_reviews VALUES (?,?,?,?,?)
               ON CONFLICT(item,platform) DO UPDATE SET fee=excluded.fee, observed_at=excluded.observed_at,
                   detail=excluded.detail WHERE excluded.observed_at>=market_position_reviews.observed_at""",
            (item, platform, fee, observed_at, json.dumps(result, ensure_ascii=False, allow_nan=False)),
        )


def position_results(items):
    """Return the newest bulk or exact-wear review per held item and platform."""
    names = list(dict.fromkeys(item for item in items if not is_stattrak(item)))
    if not names:
        return {}
    chosen = {}
    now = time.time()
    with closing(_connect()) as connection:
        for start in range(0, len(names), 400):
            batch = names[start:start + 400]
            placeholders = ','.join('(?)' for _ in batch)
            rows = connection.execute(
                f"""WITH held(item) AS (VALUES {placeholders})
                    SELECT l.item,l.platform,r.fee,m.detail,p.copies,p.fetched_at,r.started_at AS observed_at,0 AS exact,
                           s.fetched_at AS sales_at,s.versions AS sales_versions,
                           json_set(t.detail,'$.observed_at',rr.computed_at) AS rotation_detail
                    FROM held h JOIN market_latest l ON l.item=h.item
                    JOIN market_items m ON m.run_id=l.run_id AND m.item=l.item
                    JOIN market_runs r ON r.id=m.run_id LEFT JOIN market_population p ON p.item=l.item
                    LEFT JOIN skinport_sales s ON s.item=l.item
                    {rotation_join('l.platform', 'l.item', 'm.quote_at')}
                    UNION ALL
                    SELECT w.item,w.platform,w.fee,w.detail,p.copies,p.fetched_at,w.observed_at,1,s.fetched_at,s.versions,
                           json_set(t.detail,'$.observed_at',rr.computed_at)
                    FROM held h JOIN market_position_reviews w ON w.item=h.item
                    LEFT JOIN market_population p ON p.item=w.item
                    LEFT JOIN skinport_sales s ON s.item=w.item
                    {rotation_join('w.platform', 'w.item', "json_extract(w.detail,'$.quote_at')")}""",
                (*batch, now - REPORT_MAX_AGE, now, now - REPORT_MAX_AGE, now),
            )
            for row in rows:
                detail = _review_with_market_data(row, now)
                observed_at = row['observed_at'] if row['exact'] else _observation_time(detail, row['observed_at'])
                rank = (observed_at, row['exact'])
                key = (row['item'], row['platform'])
                if key not in chosen or rank >= chosen[key][0]:
                    detail.update(fee=row['fee'], population=row['copies'], population_at=row['fetched_at'])
                    chosen[key] = rank, detail
    return {key: detail for key, (_, detail) in chosen.items()}


def latest_result(platform, item):
    return position_results([item]).get((item, platform))


def current_sell_signals(results, now, *, positions=None):
    signals, ranks = {}, {}
    for (item, platform), result in results.items():
        position = positions.get(item) if positions is not None else None
        if positions is not None and (not position or not position.get('exit_tracking', True)):
            continue
        if result['signal'] != 'sell' or not trade_plan(result, now)['steps']:
            continue
        ready = position and exit_state(delivery_status(position, platform, now), result['quote_at']) == 'ready'
        rank = (bool(ready), result['sell'], result['quote_at'])
        if item not in ranks or rank > ranks[item]:
            ranks[item] = rank
            signals[item] = (platform, result)
    return signals


def population_info(item):
    with closing(_connect()) as connection:
        row = connection.execute(
            """SELECT p.copies AS population,p.fetched_at AS population_at,h.holders
               FROM market_population p LEFT JOIN market_holders h ON h.item=p.item AND h.fetched_at>=p.fetched_at
               WHERE p.item=? AND p.fetched_at>=?""", (item, time.time() - POPULATION_TTL),
        ).fetchone()
    return dict(row) if row is not None else {}


def collection_case_labels(items):
    if not items:
        return {}
    placeholders = ','.join('?' for _ in items)
    with closing(_connect()) as connection:
        return dict(connection.execute(f'SELECT item,label FROM market_catalog WHERE item IN ({placeholders})', items))


def wear_groups(items):
    """Group canonical names by finish and edition, sorting outer wear best first."""
    order = {wear: rank for rank, wear in enumerate(WEARS)}
    groups = {}
    for item, label in items:
        family, separator, wear = item.rpartition(' (')
        if separator and item.endswith(')') and wear[:-1] in order and not is_stattrak(item):
            wear = wear[:-1]
            groups.setdefault(family, []).append((order[wear], item, label, WEARS[wear]))
    return {
        family: [(item, label, wear) for _, item, label, wear in sorted(variants)]
        for family, variants in groups.items()
    }


def _new_round(connection, platform, fee, owner, now):
    run_id = connection.execute(
        """INSERT INTO market_runs(platform,fee,state,owner,lease_until,started_at)
           VALUES (?,?,'running',?,?,?)""", (platform, fee, owner, now + LEASE_SECONDS, int(now)),
    ).lastrowid
    connection.execute('INSERT INTO market_wear_runs(run_id) VALUES (?)', (run_id,))
    connection.execute('INSERT INTO market_population_runs(run_id) VALUES (?)', (run_id,))
    return run_id


def _claim_run(platform, fee, *, background=False, external_request=False):
    now = time.time()
    owner = uuid4().hex
    with closing(_connect()) as connection, connection:
        connection.execute('BEGIN IMMEDIATE')
        connection.execute(
            """UPDATE market_runs SET state='paused', note='后台进程已中断，可以继续扫描。'
               WHERE state IN ('running','pausing') AND lease_until<=?""", (now,),
        )
        if connection.execute("SELECT 1 FROM market_runs WHERE state IN ('running','pausing')").fetchone():
            if background:
                return None
            raise ValueError('已有一轮全盘扫描正在运行，请先暂停该平台的扫描。')
        previous = _last_run(connection, platform)
        if background:
            monitored = connection.execute('SELECT enabled FROM market_watch WHERE platform=?', (platform,)).fetchone()
            if monitored is None or not monitored['enabled']:
                return None
            if previous is not None:
                fee = previous['fee']
        if previous is not None and previous['state'] == 'paused' and previous['population_run'] is not None:
            run_id = previous['id']
            connection.execute(
                "UPDATE market_runs SET state='running', owner=?, lease_until=?, note='' WHERE id=?",
                (owner, now + LEASE_SECONDS, run_id),
            )
        else:
            run_id = _new_round(connection, platform, fee, owner, now)
        connection.execute(
            'INSERT INTO market_watch VALUES (?,1) ON CONFLICT(platform) DO UPDATE SET enabled=1',
            (platform,),
        )
        if external_request:
            connection.execute(
                "UPDATE market_runs SET state='paused', lease_until=0, note='等待独立扫描进程接手。' WHERE id=?", (run_id,),
            )
    return run_id, owner


def start_scan(key, platform, fee):
    if not key.strip():
        raise ValueError('请先配置 SteamDT API Key。')
    if not 0 <= fee <= .30:
        raise ValueError('卖出手续费率需在 0% 至 30% 之间。')
    external = os.getenv('RADAR_EXTERNAL_SCANNER') == '1'
    run_id, owner = _claim_run(platform, fee, external_request=external)
    if external:
        return
    worker = threading.Thread(target=_watch, args=(key, run_id, owner), name='market-scan', daemon=True)
    try:
        worker.start()
    except RuntimeError:
        _finish(run_id, owner, 'paused', '后台扫描未能启动，可以继续扫描。')
        raise ValueError('后台扫描未能启动。') from None


def pause_scan(run_id):
    with closing(_connect()) as connection, connection:
        platform = connection.execute('SELECT platform FROM market_runs WHERE id=?', (run_id,)).fetchone()
        if platform is not None:
            connection.execute('UPDATE market_watch SET enabled=0 WHERE platform=?', (platform['platform'],))
            connection.execute(
                "UPDATE market_runs SET state='pausing' WHERE platform=? AND state='running'", (platform['platform'],),
            )


def _finish(run_id, owner, state, note=''):
    with closing(_connect()) as connection, connection:
        saved = connection.execute(
            'UPDATE market_runs SET state=?, note=?, lease_until=0 WHERE id=? AND owner=?',
            (state, note, run_id, owner),
        )
        if saved.rowcount and state == 'paused':
            connection.execute(
                'UPDATE market_watch SET enabled=0 WHERE platform=(SELECT platform FROM market_runs WHERE id=?)',
                (run_id,),
            )


def _queue(api, run_id, owner):
    with closing(_connect()) as connection:
        run = connection.execute(
            "SELECT total FROM market_runs WHERE id=? AND owner=? AND state='running'", (run_id, owner),
        ).fetchone()
        if run is None or run['total']:
            return
        cached_at = connection.execute('SELECT MAX(fetched_at) FROM market_catalog').fetchone()[0]
    items = None
    note = ''
    if cached_at is None or time.time() - cached_at >= CATALOG_INTERVAL:
        try:
            items = catalog(api)
        except SteamOpenError as exc:
            if cached_at is None or not (exc.rate_limited or exc.retryable):
                raise
            note = '目录刷新暂不可用，本轮沿用上一份 SteamDT 目录。'
    with closing(_connect()) as connection, connection:
        connection.execute('BEGIN IMMEDIATE')
        if not connection.execute(
            "SELECT 1 FROM market_runs WHERE id=? AND owner=? AND total=0 AND state IN ('running','pausing')",
            (run_id, owner),
        ).fetchone():
            return
        if items is not None:
            cached_at = int(time.time())
            connection.execute('DELETE FROM market_catalog')
            connection.executemany(
                'INSERT INTO market_catalog VALUES (?,?,?)',
                ((name, label, cached_at) for name, label in items.items()),
            )
        groups = wear_groups(connection.execute('SELECT item,label FROM market_catalog'))
        if not groups:
            raise SteamOpenError('SteamDT 目录没有可识别磨损外观的饰品。')
        connection.executemany(
            'INSERT INTO market_wear_queue(run_id,family,item,choices) VALUES (?,?,?,?)',
            ((run_id, family, choices[0][0], json.dumps(choices, ensure_ascii=False))
             for family, choices in groups.items()),
        )
        connection.execute(
            'UPDATE market_runs SET total=?, catalog_at=?, lease_until=?, note=? WHERE id=?',
            (len(groups), cached_at, time.time() + LEASE_SECONDS, note, run_id),
        )


def _reserve_batch(run_id, owner):
    with closing(_connect()) as connection, connection:
        connection.execute('BEGIN IMMEDIATE')
        run = connection.execute(
            'SELECT * FROM market_runs WHERE id=? AND owner=?', (run_id, owner),
        ).fetchone()
        if run is None or run['state'] not in ('running', 'pausing'):
            return None, [], 0
        now = time.time()
        if run['state'] == 'running':
            _advance_population(connection, run_id, now)
            run = connection.execute('SELECT * FROM market_runs WHERE id=?', (run_id,)).fetchone()
        finished_quotes = run['total'] and not connection.execute(
            f"SELECT 1 FROM market_wear_queue WHERE run_id=? AND done=0 AND {non_stattrak_sql('item')} LIMIT 1",
            (run_id,),
        ).fetchone()
        if finished_quotes and not connection.execute(
            f"SELECT 1 FROM market_wear_queue WHERE run_id=? AND review=1 AND {non_stattrak_sql('item')} LIMIT 1",
            (run_id,),
        ).fetchone():
            connection.execute("UPDATE market_runs SET state='done', lease_until=0 WHERE id=?", (run_id,))
            return None, [], 0
        if run['state'] == 'pausing':
            connection.execute("UPDATE market_runs SET state='paused', lease_until=0 WHERE id=?", (run_id,))
            return None, [], 0
        connection.execute('UPDATE market_runs SET lease_until=? WHERE id=?', (now + LEASE_SECONDS, run_id))
        if finished_quotes:
            return run, [], 0
        timing = connection.execute("SELECT ready_at FROM market_timing WHERE name='batch'").fetchone()
        if timing and timing['ready_at'] > now:
            return run, [], timing['ready_at'] - now
        rows = connection.execute(
            f"""SELECT q.item FROM market_wear_queue q JOIN market_population p ON p.item=q.item
               WHERE q.run_id=? AND q.done=0 AND p.fetched_at>=? AND p.copies BETWEEN ? AND ?
               AND {non_stattrak_sql('q.item')}
               ORDER BY EXISTS (
                   SELECT 1 FROM market_supply_events e
                   WHERE e.platform=? AND e.item=q.item AND e.quote_at>=?
                   AND e.kind IN ('support','pressure')
               ) DESC, q.family LIMIT ?""",
            (run_id, now - POPULATION_TTL, POPULATION_MIN, POPULATION_MAX,
             run['platform'], now - 24 * 3600, BATCH_SIZE),
        ).fetchall()
        if not rows or (len(rows) < min(20, BATCH_SIZE) and _uncached_item(connection, run_id, now)):
            return run, [], 0
        connection.execute(
            """INSERT INTO market_timing(name,ready_at) VALUES ('batch',?)
               ON CONFLICT(name) DO UPDATE SET ready_at=excluded.ready_at""",
            (now + BATCH_INTERVAL,),
        )
        return run, [row['item'] for row in rows], 0


def _advance_population(connection, run_id, now):
    rejected = connection.execute(
        f"""SELECT q.family,q.choices,q.step,p.copies FROM market_wear_queue q
           JOIN market_population p ON p.item=q.item
           WHERE q.run_id=? AND q.done=0 AND p.fetched_at>=?
           AND (p.copies IS NULL OR p.copies<? OR p.copies>?) AND {non_stattrak_sql('q.item')}
           LIMIT 500""", (run_id, now - POPULATION_TTL, POPULATION_MIN, POPULATION_MAX),
    ).fetchall()
    completed = skipped = unknown = 0
    for row in rejected:
        choices, next_step = json.loads(row['choices']), row['step'] + 1
        if next_step < len(choices):
            connection.execute(
                'UPDATE market_wear_queue SET item=?,step=? WHERE run_id=? AND family=?',
                (choices[next_step][0], next_step, run_id, row['family']),
            )
            continue
        names = [item for item, _, _ in choices]
        binds = ','.join('?' for _ in names)
        states = connection.execute(
            f"""SELECT MAX(copies BETWEEN ? AND ?) AS qualified, MAX(copies IS NULL) AS missing
                FROM market_population WHERE item IN ({binds})""", (POPULATION_MIN, POPULATION_MAX, *names),
        ).fetchone()
        if not states['qualified']:
            if states['missing']:
                unknown += 1
            else:
                skipped += 1
        completed += 1
        connection.execute(
            'UPDATE market_wear_queue SET done=1 WHERE run_id=? AND family=?', (run_id, row['family']),
        )
    if completed:
        connection.execute(
            'UPDATE market_runs SET processed=processed+? WHERE id=?', (completed, run_id),
        )
        connection.execute(
            'UPDATE market_population_runs SET skipped=skipped+?,unknown=unknown+? WHERE run_id=?',
            (skipped, unknown, run_id),
        )


def _uncached_item(connection, run_id, now):
    row = connection.execute(
        f"""SELECT q.item FROM market_wear_queue q LEFT JOIN market_population p ON p.item=q.item
           WHERE q.run_id=? AND q.done=0 AND (p.fetched_at IS NULL OR p.fetched_at<?)
           AND {non_stattrak_sql('q.item')}
           ORDER BY q.family LIMIT 1""",
        (run_id, now - POPULATION_TTL),
    ).fetchone()
    return row['item'] if row else None


def _pending_population(run_id):
    with closing(_connect()) as connection:
        return _uncached_item(connection, run_id, time.time())


def cache_population(counts, primary=None, holders=None):
    checked_at = time.time()
    with closing(_connect()) as connection, connection:
        connection.executemany(
            """INSERT INTO market_population(item,copies,fetched_at)
               SELECT ?,?,? WHERE EXISTS (SELECT 1 FROM market_catalog WHERE item=?)
               ON CONFLICT(item) DO UPDATE SET copies=excluded.copies,fetched_at=excluded.fetched_at""",
            ((item, count, checked_at, item) for item, count in counts.items()),
        )
        if holders and counts.get(primary) and holders <= counts[primary]:
            connection.execute(
                """INSERT INTO market_holders(item,holders,fetched_at)
                   SELECT ?,?,? WHERE EXISTS (SELECT 1 FROM market_population WHERE item=?)
                   ON CONFLICT(item) DO UPDATE SET holders=excluded.holders,fetched_at=excluded.fetched_at""",
                (primary, holders, checked_at, primary),
            )


def _evaluate_batch(run, names, records, now):
    placeholders = ','.join('?' for _ in names)
    platform, fee = run['platform'], run['fee']
    with closing(_connect()) as connection:
        previous = pd.read_sql_query(
            f'''SELECT s.item,s.t,s.price,s.supply,n.demand AS near_demand FROM snapshots s
                LEFT JOIN snapshot_near_orders n USING (item, platform, t)
                WHERE s.platform=? AND s.t>=? AND s.item IN ({placeholders}) ORDER BY s.t''',
            connection, params=(platform, now - 28 * 3600, *names),
        )
    histories = dict(tuple(previous.groupby('item')))
    empty = previous.iloc[:0]
    results, snapshots = [], []
    for name in names:
        frame = quotes(records.get(name, []), now=now)
        result = assess(frame, platform, histories.get(name, empty), fee)
        results.append((name, result))
        snapshots.extend(snapshot_rows(name, frame.loc[frame.platform == platform]))
    return results, snapshots


def _commit_batch(run_id, owner, results, snapshots, case_quotes=()):
    with closing(_connect()) as connection, connection:
        connection.execute('BEGIN IMMEDIATE')
        if not connection.execute(
            "SELECT 1 FROM market_runs WHERE id=? AND owner=? AND state IN ('running','pausing')",
            (run_id, owner),
        ).fetchone():
            return False
        platform = connection.execute('SELECT platform FROM market_runs WHERE id=?', (run_id,)).fetchone()['platform']
        done = valid = 0
        for name, result in results:
            row = connection.execute(
                'SELECT family, choices, step FROM market_wear_queue WHERE run_id=? AND item=? AND done=0',
                (run_id, name),
            ).fetchone()
            if row is None:
                raise ValueError('扫描批次位置已变化。')
            choices, step = json.loads(row['choices']), row['step']
            _, label, wear = choices[step]
            events = result.get('supply_events', [])
            if events:
                connection.executemany(
                    """INSERT OR IGNORE INTO market_supply_events VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                    ((platform, name, label, result['metrics']['source_time'], event['hours'], event['baseline_at'],
                      event['old_supply'], event['supply'], event['supply_pct'], event['price_pct'],
                      event['demand_delta'], event['kind']) for event in events),
                )
            if result['signal'] == 'unpriced' and step + 1 < len(choices):
                connection.execute(
                    'DELETE FROM market_latest WHERE platform=? AND family=? AND item=?',
                    (platform, row['family'], name),
                )
                connection.execute(
                    'UPDATE market_wear_queue SET item=?, step=? WHERE run_id=? AND family=?',
                    (choices[step + 1][0], step + 1, run_id, row['family']),
                )
                continue
            result.update(wear=wear, first_wear=choices[0][2], wear_attempts=step + 1)
            if result['signal'] == 'unpriced':
                result['reason'] = '本轮符合存世量条件的外观未取得所选平台的有效在售报价。'
            connection.execute(
                """INSERT INTO market_items(run_id,item,label,signal,quote_at,buy,sell,coverage,risks,detail)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""", (run_id, name, label) + _result_fields(result),
            )
            connection.execute(
                'UPDATE market_wear_queue SET done=1, review=? WHERE run_id=? AND family=?',
                (int(result.get('needs_review', False)), run_id, row['family']),
            )
            connection.execute(
                """INSERT INTO market_latest(platform,family,run_id,item) VALUES (?,?,?,?)
                   ON CONFLICT(platform,family) DO UPDATE SET run_id=excluded.run_id,item=excluded.item,patterns=0""",
                (platform, row['family'], run_id, name),
            )
            done += 1
            valid += result['quote_at'] is not None
        write_snapshots(connection, snapshots)
        connection.executemany(
            """INSERT INTO market_case_quotes VALUES (?,?,?,?)
               ON CONFLICT(platform,item) DO UPDATE SET checked_at=excluded.checked_at,quote_at=excluded.quote_at""",
            case_quotes,
        )
        connection.execute(
            """UPDATE market_runs SET processed=processed+?, valid=valid+?, lease_until=?,
                      note=CASE WHEN note LIKE '%将自动重试这批报价。' THEN '' ELSE note END WHERE id=?""",
            (done, valid, time.time() + LEASE_SECONDS, run_id),
        )
        connection.execute('UPDATE market_wear_runs SET checked=checked+? WHERE run_id=?', (len(results), run_id))
        return True


def _result_fields(result):
    return (
        result['signal'], result['quote_at'], result['buy'], result['sell'], result['coverage'],
        len(result['flags']), json.dumps(result, ensure_ascii=False, allow_nan=False),
    )


def _read_technical_group(key, names, platform, schemas):
    requests = [
        {'marketHashName': name, 'platform': platform, 'granularity': granularity, 'recentPoints': 100}
        for name in names for granularity in TIMEFRAMES
    ]
    replies = call_klines(key, requests, schemas)
    analysis = {name: {} for name in names}
    now = time.time()
    for params, reply in zip(requests, replies):
        granularity = params['granularity']
        try:
            if isinstance(reply, MCPError):
                raise reply
            result = trend(candles(reply), granularity, now)
            result['source'] = 'SteamDT MCP'
        except (MCPError, ValueError) as exc:
            if isinstance(exc, MCPError) and (exc.retryable or exc.blocked):
                raise
            result = {'side': 'missing', 'evidence': str(exc), 'chart': []}
        analysis[params['marketHashName']][granularity] = result
    return analysis


def _mcp_temporarily_unavailable(exc):
    return exc.retryable or '配额' in str(exc)


def _read_open_technical(api, names, platform):
    analysis = {}
    now = time.time()
    for name in names:
        analysis[name] = {}
        for period in TIMEFRAMES:
            try:
                frame = candles(item_klines(api, name, platform, period))
                result = trend(frame, period, now)
            except (SteamOpenError, ValueError) as exc:
                if isinstance(exc, SteamOpenError) and (exc.retryable or exc.rate_limited):
                    raise
                result = {'side': 'missing', 'evidence': str(exc), 'chart': []}
            finally:
                time.sleep(OPEN_KLINE_INTERVAL)
            analysis[name][period] = dict(result, source='SteamDT 开放接口')
    return analysis


def inspect_item(key, name, platform, fee):
    schemas = None
    use_open = False
    try:
        schemas = call(key)
        data = call(key, 'get_item_prices', {'marketHashName': name}, schemas=schemas)
    except MCPError as exc:
        if not _mcp_temporarily_unavailable(exc):
            raise
        use_open = True
        try:
            with client(key) as api:
                data = item_prices(api, name)
        except SteamOpenError as fallback:
            raise MCPError(str(fallback), retryable=fallback.retryable or fallback.rate_limited) from None
    frame = quotes(data)
    result = assess(frame, platform, history(name, platform), fee)
    save(name, frame.loc[frame.platform == platform])
    if not use_open:
        try:
            technical = _read_technical_group(key, [name], platform, schemas)[name]
        except MCPError as exc:
            if not _mcp_temporarily_unavailable(exc):
                raise
            use_open = True
    if use_open:
        try:
            with client(key) as api:
                technical = _read_open_technical(api, [name], platform)[name]
        except SteamOpenError as exc:
            raise MCPError(str(exc), retryable=exc.retryable or exc.rate_limited) from None
    if result['rules']:
        confirm(result, technical)
    else:
        long, patterns = market_patterns(result, technical)
        result.update(technical=technical, long=long, patterns=patterns, behavior_version=BEHAVIOR_VERSION)
    fetched_at, versions = read_sales(name)
    now = time.time()
    result['volume_check'] = volume_check(technical, fetched_at, versions, now)
    try:
        with closing(_connect()) as connection:
            if rotation := recheck_rotation(connection, platform, name, result, now):
                result['rotation'] = rotation
    except (OSError, ValueError, sqlite3.Error):
        logging.getLogger(__name__).warning('饰品联动数据暂不可用，已返回基础复核。')
    return result


def _pending_reviews(run_id, limit):
    with closing(_connect()) as connection:
        return connection.execute(
            f"""SELECT m.item,m.detail FROM market_wear_queue q
               JOIN market_items m ON m.run_id=q.run_id AND m.item=q.item
               JOIN market_runs r ON r.id=q.run_id
               {rotation_join("r.platform", "q.item", "m.quote_at")}
               WHERE q.run_id=? AND q.review=1 AND {non_stattrak_sql('q.item')}
               ORDER BY m.quote_at>=? DESC,
                        COALESCE(json_extract(m.detail,'$.book_support.sustained'),0) DESC,
                        EXISTS (SELECT 1 FROM json_each(m.detail, '$.supply_events') j
                                WHERE json_extract(j.value, '$.kind') IN ('support','pressure')) DESC,
                        COALESCE(json_extract(t.detail,'$.book_confirmed'),0) DESC,
                        CASE WHEN NOT COALESCE(json_extract(t.detail,'$.extended'),0) THEN COALESCE(t.score,0) ELSE 0 END DESC,
                        m.signal='review' DESC, m.signal='volatile' DESC,
                        COALESCE(json_array_length(m.detail, '$.supply_events'), 0) DESC,
                        m.quote_at, m.item LIMIT ?""",
            (time.time() - REPORT_MAX_AGE, time.time(), run_id, time.time() - ACTION_QUOTE_AGE, limit),
        ).fetchall()


def _refresh_rotation(run_id, platform, now):
    try:
        with closing(_connect()) as connection:
            update_rotation(connection, platform, now)
            with connection:
                connection.execute('BEGIN IMMEDIATE')
                connection.execute(
                    """UPDATE market_wear_queue SET review=1 WHERE run_id=? AND item IN (
                           SELECT q.item FROM market_wear_queue q
                           JOIN market_items m ON m.run_id=q.run_id AND m.item=q.item
                           JOIN market_rotation_targets t ON t.item=q.item AND t.platform=? AND t.quote_at=m.quote_at
                           WHERE q.run_id=? AND q.done=1 AND q.review=0 AND m.quote_at>=?
                             AND m.signal IN ('wait','review') AND json_type(m.detail,'$.technical') IS NULL
                             AND NOT COALESCE(json_extract(t.detail,'$.extended'),0)
                           ORDER BY json_extract(t.detail,'$.book_confirmed') DESC,t.score DESC,q.item LIMIT 6
                       )""", (run_id, platform, run_id, now - ACTION_QUOTE_AGE),
                )
                _record_buy_observations(connection, platform, now)
    except (OSError, ValueError, sqlite3.Error):
        logging.getLogger(__name__).warning('板块联动暂时无法更新，本轮继续复核普通行情。')


def _record_buy_observations(connection, platform, now, item=None):
    observations = connection.execute(
        f"""SELECT l.item,m.label,m.detail,r.fee,p.copies AS population,p.fetched_at AS population_at,
                   s.fetched_at AS sales_at,s.versions AS sales_versions,
                   json_set(t.detail,'$.observed_at',rr.computed_at) AS rotation_detail
           FROM market_latest l JOIN market_items m ON m.run_id=l.run_id AND m.item=l.item
           JOIN market_runs r ON r.id=m.run_id JOIN market_population p ON p.item=m.item
           LEFT JOIN skinport_sales s ON s.item=m.item
           {rotation_join("l.platform", "l.item", "m.quote_at")}
           WHERE l.platform=? AND m.quote_at BETWEEN ? AND ? AND (? IS NULL OR m.item=?)
             AND (m.signal='buy' OR (m.signal='wait' AND json_extract(m.detail,'$.candidate')='buy'))""",
        (now - REPORT_MAX_AGE, now, platform, now - ACTION_QUOTE_AGE, now + 300, item, item),
    ).fetchall()
    for observation in observations:
        fields = dict(observation)
        result = json.loads(fields.pop('detail'))
        result.pop('rotation', None)
        if rotation := fields.pop('rotation_detail'):
            result['rotation'] = json.loads(rotation)
        check = volume_check(result.get('technical'), fields.pop('sales_at'),
                             json.loads(fields.pop('sales_versions') or '[]'), now)
        record_buy_alert(connection, {**result, **fields, 'platform': platform, 'volume_check': check}, now)


def _commit_review(run_id, owner, item, result):
    sell_platform = None
    with closing(_connect()) as connection, connection:
        saved = connection.execute(
            """UPDATE market_items SET signal=?, quote_at=?, buy=?, sell=?, coverage=?, risks=?, detail=?
               WHERE run_id=? AND item=?
               AND EXISTS (SELECT 1 FROM market_runs WHERE id=? AND owner=? AND state IN ('running','pausing'))""",
            _result_fields(result) + (run_id, item, run_id, owner),
        )
        if saved.rowcount:
            connection.execute(
                'UPDATE market_wear_queue SET review=0 WHERE run_id=? AND item=?', (run_id, item),
            )
            connection.execute(
                'UPDATE market_latest SET patterns=? WHERE run_id=? AND item=?',
                (len(result.get('patterns', [])), run_id, item),
            )
            if result['signal'] in ('buy', 'sell') or result.get('candidate') == 'buy':
                platform = connection.execute('SELECT platform FROM market_runs WHERE id=?', (run_id,)).fetchone()[0]
                if result['signal'] == 'sell':
                    sell_platform = platform
                else:
                    _record_buy_observations(connection, platform, time.time(), item)
    if sell_platform:
        try:
            now = time.time()
            if item in monitored_positions(now):
                held_review = latest_result(sell_platform, item)
                if held_review:
                    notify_exit(dict(held_review, item=item, platform=sell_platform), now)
        except sqlite3.Error:
            logging.getLogger(__name__).warning('本次扫描的持仓出手记录暂无法写入，将在持仓复核时重试。')


def _retry_batch(run_id, owner, message, delay):
    with closing(_connect()) as connection, connection:
        saved = connection.execute(
            "UPDATE market_runs SET note=? WHERE id=? AND owner=? AND state='running'",
            (message, run_id, owner),
        )
        if saved.rowcount:
            connection.execute(
                "UPDATE market_timing SET ready_at=MAX(ready_at,?) WHERE name='batch'",
                (time.time() + delay,),
            )


def _watch(key, run_id, owner):
    while True:
        _run(key, run_id, owner)
        with closing(_connect()) as connection, connection:
            connection.execute('BEGIN IMMEDIATE')
            finished = connection.execute(
                """SELECT r.platform,r.fee FROM market_runs r JOIN market_watch w ON w.platform=r.platform
                   WHERE r.id=? AND r.owner=? AND r.state='done' AND w.enabled=1""",
                (run_id, owner),
            ).fetchone()
            active = connection.execute("SELECT 1 FROM market_runs WHERE state IN ('running','pausing')").fetchone()
            if finished is None or active is not None:
                return
            run_id = _new_round(connection, finished['platform'], finished['fee'], owner, time.time())


def update_risk_labels(run_id=None):
    before, after = 0, 0
    with closing(_connect()) as connection, connection:
        connection.execute('BEGIN IMMEDIATE')
        rows = connection.execute(
            f"""SELECT m.run_id,m.item,m.detail FROM market_latest l
               JOIN market_items m ON m.run_id=l.run_id AND m.item=l.item
               WHERE m.signal='risk' AND {non_stattrak_sql('m.item')}
               AND json_type(m.detail,'$.review_types') IS NULL""",
        ).fetchall()
        for row in rows:
            result = json.loads(row['detail'])
            before += 1
            if reclassify_risk(result):
                connection.execute(
                    """UPDATE market_items SET signal=?, quote_at=?, buy=?, sell=?, coverage=?, risks=?, detail=?
                       WHERE run_id=? AND item=?""",
                    _result_fields(result) + (row['run_id'], row['item']),
                )
                if (row['run_id'] == run_id and result['signal'] == 'volatile' and result['needs_review']
                        and (result.get('quote_at') or 0) >= time.time() - QUOTE_MAX_AGE):
                    connection.execute(
                        'UPDATE market_wear_queue SET review=1 WHERE run_id=? AND item=? AND done=1',
                        (run_id, row['item']),
                    )
            after += result['signal'] == 'risk'
    return before, after


def review_saved_early_buys(run_id):
    """Apply the early-entry rule to fresh quotes already reviewed before an upgrade."""
    with closing(_connect()) as connection, connection:
        rows = connection.execute(
            f"""SELECT m.run_id,m.item,m.detail FROM market_latest l
               JOIN market_items m ON m.run_id=l.run_id AND m.item=l.item
               WHERE l.platform=(SELECT platform FROM market_runs WHERE id=?)
               AND m.signal='wait' AND m.quote_at>=? AND {non_stattrak_sql('m.item')}
               AND json_extract(m.detail,'$.buy_setup')=1
               AND json_extract(m.detail,'$.candidate')='buy'
               AND json_extract(m.detail,'$.technical.day.side')='buy'
               AND json_extract(m.detail,'$.technical.week.side')='neutral'
               AND json_type(m.detail,'$.buy_stage') IS NULL""",
            (run_id, time.time() - ACTION_QUOTE_AGE),
        ).fetchall()
        for row in rows:
            result = json.loads(row['detail'])
            confirm(result, result['technical'])
            connection.execute(
                """UPDATE market_items SET signal=?, quote_at=?, buy=?, sell=?, coverage=?, risks=?, detail=?
                   WHERE run_id=? AND item=? AND detail=?""",
                _result_fields(result) + (row['run_id'], row['item'], row['detail']),
            )


def refresh_saved_behavior(run_id):
    with closing(_connect()) as connection, connection:
        rows = connection.execute(
            f"""SELECT m.run_id,m.item,m.detail FROM market_latest l
               JOIN market_items m ON m.run_id=l.run_id AND m.item=l.item
               WHERE l.platform=(SELECT platform FROM market_runs WHERE id=?)
               AND m.quote_at>=? AND {non_stattrak_sql('m.item')}
               AND json_type(m.detail,'$.technical.day')='object'
               AND json_type(m.detail,'$.technical.week')='object'
               AND COALESCE(json_extract(m.detail,'$.behavior_version'),0)<?""",
            (run_id, time.time() - QUOTE_MAX_AGE, BEHAVIOR_VERSION),
        ).fetchall()
        for row in rows:
            result = json.loads(row['detail'])
            if not result.get('rules'):
                continue
            confirm(result, result['technical'])
            updated = connection.execute(
                """UPDATE market_items SET signal=?, quote_at=?, buy=?, sell=?, coverage=?, risks=?, detail=?
                   WHERE run_id=? AND item=? AND detail=?""",
                _result_fields(result) + (row['run_id'], row['item'], row['detail']),
            )
            if updated.rowcount:
                connection.execute(
                    'UPDATE market_latest SET patterns=? WHERE run_id=? AND item=?',
                    (len(result['patterns']), row['run_id'], row['item']),
                )


def _update_checked_signal(alert, current):
    with closing(_connect()) as connection, connection:
        connection.execute('BEGIN IMMEDIATE')
        prior = connection.execute(
            """SELECT m.detail FROM market_latest l JOIN market_items m ON m.run_id=l.run_id AND m.item=l.item
               WHERE l.platform=? AND l.item=? AND l.run_id=? AND m.buy=? AND m.quote_at=?
               AND (m.signal='buy' OR (m.signal='wait' AND json_extract(m.detail,'$.candidate')='buy'))""",
            (alert['platform'], alert['item'], alert['run_id'], alert['score'], alert['quote_at']),
        ).fetchone()
        if prior is None:
            return
        old = json.loads(prior['detail'])
        detail = dict(current, **{field: old[field] for field in ('wear', 'first_wear', 'wear_attempts') if field in old})
        connection.execute(
            """UPDATE market_items SET signal=?,quote_at=?,buy=?,sell=?,coverage=?,risks=?,detail=?
               WHERE run_id=? AND item=?""",
            _result_fields(detail) + (alert['run_id'], alert['item']),
        )
        connection.execute(
            'UPDATE market_latest SET patterns=? WHERE platform=? AND run_id=? AND item=?',
            (len(current.get('patterns', [])), alert['platform'], alert['run_id'], alert['item']),
        )


def _confirm_notification_quote(key, alert):
    try:
        current = inspect_item(key, alert['item'], alert['platform'], alert['fee'])
    except (MCPError, ValueError, sqlite3.Error):
        return None
    if current['quote_at'] is None:
        if (current['metrics'].get('source_time') or 0) >= alert['quote_at']:
            _update_checked_signal(alert, current)
            return False
        return None
    if current['quote_at'] < alert['quote_at']:
        return None
    now = time.time()
    scored = with_market_score(current, current.get('volume_check'), now)
    row = dict(scored, fee=alert['fee'], population=alert['population'], population_at=alert['population_at'])
    plan = trade_plan(row, now)
    if (scored['signal'] != 'buy' or not plan or not plan['ready']
            or current['metrics']['ask'] > float(alert['max_price'])):
        _update_checked_signal(alert, current)
        return False
    reason = '\n\n'.join(decision_evidence(row))
    return {'score': scored['buy'], 'max_price': plan['price'], 'target': plan['target'], 'reason': reason,
            'buy_stage': scored.get('buy_stage')}


def _check_holding(key, platform, fee):
    try:
        sync_steam()
        item = next_position(platform, time.time())
        if item is None:
            return
        row = inspect_item(key, item, platform, fee)
        save_position_review(platform, item, fee, row)
        now = time.time()
        reviewed = with_market_score(dict(row, item=item, platform=platform, fee=fee), row.get('volume_check'), now)
        notify_exit(reviewed, now)
    except (InventoryError, MCPError, ValueError, sqlite3.Error):
        logging.getLogger(__name__).warning('本次持仓复核暂不可用，将继续扫描其他饰品。')


def _run(key, run_id, owner, *, until=None):
    try:
        update_risk_labels(run_id)
        refresh_saved_behavior(run_id)
        review_saved_early_buys(run_id)
        with client(key) as api, page_client() as site:
            _queue(api, run_id, owner)
            failures = 0
            schemas = None
            use_open_until = 0
            review_ready_at = 0
            alert_check_at = 0
            holding_check_at = 0
            population_ready_at = 0
            sales_check_at = 0
            rotation_check_at = 0
            robots = None
            while until is None or time.monotonic() < until:
                run, names, delay = _reserve_batch(run_id, owner)
                if run is None:
                    return
                if time.time() >= alert_check_at and not names:
                    try:
                        deliver_next(recheck=lambda alert: _confirm_notification_quote(key, alert))
                    except sqlite3.Error:
                        logging.getLogger(__name__).warning('暂时无法写入推送状态。')
                    alert_check_at = time.time() + 15
                if not names:
                    if time.monotonic() >= rotation_check_at:
                        _refresh_rotation(run_id, run['platform'], time.time())
                        rotation_check_at = time.monotonic() + ROTATION_INTERVAL
                    if time.monotonic() >= sales_check_at:
                        threading.Thread(target=_refresh_priority_sales, args=(run['platform'],), daemon=True).start()
                        sales_check_at = time.monotonic() + 90
                    if time.time() >= holding_check_at:
                        _check_holding(key, run['platform'], run['fee'])
                        holding_check_at = time.time() + 30
                    if 0 < delay < 5:
                        time.sleep(min(delay, 3))
                        continue
                    pending = []
                    if time.time() >= review_ready_at:
                        limit = min(6, max(1, int(delay / 2))) if delay else 6
                        pending = _pending_reviews(run_id, limit)
                    if not pending:
                        robots, population_ready_at = _population_step(
                            site, robots, run_id, owner, population_ready_at,
                        )
                        pause = min(delay or 2, max(.1, population_ready_at - time.time()), 3)
                        time.sleep(pause)
                        continue
                    recent = {}
                    for row in pending:
                        result = json.loads(row['detail'])
                        if time.time() - result['quote_at'] <= QUOTE_MAX_AGE:
                            recent[row['item']] = result
                        else:
                            _finish_review(run_id, owner, row['item'], result)
                    if recent:
                        try:
                            if time.time() < use_open_until:
                                read = _read_open_technical(api, recent, run['platform'])
                            else:
                                if schemas is None:
                                    schemas = call(key)
                                read = _read_technical_group(key, list(recent), run['platform'], schemas)
                        except MCPError as exc:
                            if _mcp_temporarily_unavailable(exc):
                                use_open_until = time.time() + MCP_KLINE_COOLDOWN
                                continue
                            raise
                        except SteamOpenError as exc:
                            if exc.retryable or exc.rate_limited:
                                review_ready_at = time.time() + BATCH_INTERVAL
                                continue
                            raise
                        for item, result in recent.items():
                            confirm(result, read[item])
                            _finish_review(run_id, owner, item, result)
                    continue
                try:
                    with closing(_connect()) as connection:
                        cases = due_case_names(connection, run['platform'], time.time())
                except (OSError, ValueError, sqlite3.Error):
                    cases = []
                names = names[:BATCH_SIZE - len(cases)]
                try:
                    records = batch_prices(api, names + cases)
                except SteamOpenError as exc:
                    if not exc.retryable and not exc.rate_limited:
                        raise
                    failures += 1
                    delay = max(BATCH_INTERVAL, min(300, 30 * 2 ** min(failures, 4)))
                    _retry_batch(run_id, owner, f'{exc} 将自动重试这批报价。', delay)
                    continue
                failures = 0
                now = time.time()
                results, snapshots = _evaluate_batch(run, names, records, now)
                case_quotes, case_snapshots = case_observations(run['platform'], cases, records, now)
                if not _commit_batch(run_id, owner, results, snapshots + case_snapshots, case_quotes):
                    return
    except SteamOpenError as exc:
        _finish(run_id, owner, 'paused', f'{exc} 已保存进度，可以继续扫描。')
    except PopulationError as exc:
        _finish(run_id, owner, 'paused', f'{exc} 已保存存世量和扫描进度。')
    except MCPError as exc:
        _finish(run_id, owner, 'paused', f'日周线复核遇到问题。{exc} 已保存进度。')
    except Exception as exc:
        frames = traceback.extract_tb(exc.__traceback__, limit=-4)
        location = ' → '.join(f'{Path(frame.filename).name}:{frame.lineno}' for frame in frames)
        logging.getLogger(__name__).error('全盘扫描中断（%s · %s）', type(exc).__name__, location)
        _finish(run_id, owner, 'paused', '本批未入库，已保留此前进度。可继续扫描。')


def _finish_review(run_id, owner, item, result):
    if result['signal'] not in ('risk', 'volatile') and time.time() - result['quote_at'] > QUOTE_MAX_AGE:
        result.update(signal='wait', reason='候选报价已过期。需要新报价才能形成方向信号。')
    _commit_review(run_id, owner, item, result)


def _population_step(site, robots, run_id, owner, earliest):
    now = time.time()
    if earliest > now:
        return robots, earliest
    item = _pending_population(run_id)
    if item is None:
        return robots, now + 2
    try:
        if robots is None:
            robots = read_robots(site)
        started = time.time()
        counts, holders = fetch_counts(site, robots, item)
        cache_population(counts, item, holders)
    except PopulationError as exc:
        if not exc.delay:
            raise
        with closing(_connect()) as connection, connection:
            connection.execute(
                "UPDATE market_runs SET note=? WHERE id=? AND owner=? AND state='running'",
                (f'存世量核验延后。{exc} 继续处理已核验数据。', run_id, owner),
            )
        return robots, time.time() + exc.delay
    with closing(_connect()) as connection, connection:
        connection.execute(
            "UPDATE market_runs SET note='' WHERE id=? AND owner=? AND note LIKE '存世量核验延后。%'",
            (run_id, owner),
        )
    delay = max(PAGE_INTERVAL, robots.crawl_delay(USER_AGENT) or 0)
    request_rate = robots.request_rate(USER_AGENT)
    if request_rate and request_rate.requests > 0:
        delay = max(delay, request_rate.seconds / request_rate.requests)
    return robots, started + delay


def _serve(key, platform, fee):
    while True:
        try:
            claim = _claim_run(platform, fee, background=True)
            if claim is not None:
                _watch(key, *claim)
        except sqlite3.Error:
            logging.getLogger(__name__).error('后台扫描暂时无法访问数据库，将重新连接。')
        time.sleep(15)


if __name__ == '__main__':
    import argparse

    import streamlit as st

    parser = argparse.ArgumentParser(description='持续运行 SteamDT 最佳外观扫描')
    parser.add_argument('platform', choices=('YOUPIN', 'BUFF', 'C5', 'HALOSKINS', 'STEAM'))
    parser.add_argument('--fee', type=float, default=2.5, help='卖出手续费，按百分数填写')
    parser.add_argument('--serve', action='store_true', help='常驻后台，恢复已经启用的扫描，尊重网页暂停状态')
    parser.add_argument('--enable', action='store_true', help='启用后台扫描')
    args = parser.parse_args()
    key = str(st.secrets.get('STEAMDT_API_KEY', '')).strip()
    if not key or not 0 <= args.fee <= 30:
        parser.error('请配置 SteamDT API Key，并将费率设为 0% 至 30%。')
    if args.serve:
        if args.enable:
            with closing(_connect()) as connection, connection:
                connection.execute(
                    'INSERT INTO market_watch VALUES (?,1) ON CONFLICT(platform) DO UPDATE SET enabled=1',
                    (args.platform,),
                )
        try:
            _serve(key, args.platform, args.fee / 100)
        except KeyboardInterrupt:
            pass
        raise SystemExit
    try:
        run_id, owner = _claim_run(args.platform, args.fee / 100)
        _watch(key, run_id, owner)
    except ValueError as exc:
        parser.error(str(exc))
    except KeyboardInterrupt:
        current = progress(args.platform)
        if current is not None:
            _finish(current['id'], owner, 'paused', '已手动停止。可继续扫描。')

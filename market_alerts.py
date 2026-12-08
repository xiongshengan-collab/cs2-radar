import json
import logging
import os
import re
import sqlite3
import time
import tomllib
from contextlib import closing
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from decision_summary import decision_evidence
from market_entry import LOW_ENTRY_STAGE, TRIAL_STAGES, entry_heat
from market_population import POPULATION_MAX, POPULATION_MIN, POPULATION_TTL
from market_rotation import REPORT_MAX_AGE, SCHEMA as ROTATION_SCHEMA, rotation_detail_sql
from market_signals import ACTION_QUOTE_AGE, with_market_score
from market_volume import SALES_SCHEMA, early_volume_conflict, volume_blocks, volume_check
from names_zh import is_stattrak, non_stattrak_sql
from radar_core import db
from steam_watch import exit_tracking_paused, monitored_positions, recent_position_text
from trade_availability import EXIT_LABELS, TRADE_PROTECTION_SECONDS, beijing_time, delivery_status, delivery_text, exit_state
from trade_plan import trade_plan

COOLDOWN = 12 * 3600
PUSH_DAILY_LIMIT = 5
RECHECK_INTERVAL = 120
BUY_PUSH_STATES = "('sent','sending','failed','uncertain')"
BLOCKED_EXIT_STATES = "('locked','verify','refresh')"

# The push provider places its credential in the request path.
logging.getLogger('httpx').setLevel(logging.WARNING)

# An alert describes one observed price and score. A newer observation of the
# same item can have a different entry limit even before the old price expires.
LIVE_OBSERVATION = f"""
    FROM market_latest l JOIN market_items m ON m.run_id=l.run_id AND m.item=l.item
    JOIN market_population p ON p.item=l.item
    WHERE l.platform=a.platform AND l.item=a.item
    AND (m.signal='buy' OR (m.signal='wait' AND json_extract(m.detail,'$.candidate')='buy'))
    AND {non_stattrak_sql('a.item')}
    AND m.quote_at=a.quote_at AND m.buy=a.score AND a.state NOT IN ('changed','expired')
    AND a.quote_at BETWEEN :quote_after AND :quote_before
    AND p.fetched_at BETWEEN :population_after AND :now
    AND p.copies BETWEEN :minimum AND :maximum
"""


def _bounds(now):
    return {'now': now, 'quote_after': now - ACTION_QUOTE_AGE, 'quote_before': now + 300,
            'rotation_after': now - REPORT_MAX_AGE,
            'population_after': now - POPULATION_TTL, 'minimum': POPULATION_MIN, 'maximum': POPULATION_MAX}

SCHEMA = """
CREATE TABLE IF NOT EXISTS market_alerts (
    id INTEGER PRIMARY KEY, platform TEXT NOT NULL, item TEXT NOT NULL, label TEXT NOT NULL,
    score REAL NOT NULL, quote_at INTEGER NOT NULL, created_at INTEGER NOT NULL,
    max_price TEXT NOT NULL, target TEXT NOT NULL, reason TEXT NOT NULL,
    state TEXT NOT NULL, push_attempt_at INTEGER, trigger_score REAL
);
CREATE INDEX IF NOT EXISTS market_alert_items ON market_alerts(platform,item,created_at);
CREATE INDEX IF NOT EXISTS market_alert_observation ON market_alerts(platform,item,quote_at);
CREATE INDEX IF NOT EXISTS market_alert_push_time ON market_alerts(platform,item,push_attempt_at);
CREATE INDEX IF NOT EXISTS market_alert_time ON market_alerts(created_at,id);
CREATE TABLE IF NOT EXISTS market_exit_alerts (
    id INTEGER PRIMARY KEY, platform TEXT NOT NULL, item TEXT NOT NULL, label TEXT NOT NULL,
    score REAL NOT NULL, quantity INTEGER NOT NULL, quote_at INTEGER NOT NULL,
    created_at INTEGER NOT NULL, price TEXT NOT NULL, net TEXT NOT NULL, reason TEXT NOT NULL,
    state TEXT NOT NULL, push_attempt_at INTEGER
);
CREATE INDEX IF NOT EXISTS market_exit_items ON market_exit_alerts(platform,item,created_at);
CREATE INDEX IF NOT EXISTS market_exit_observation ON market_exit_alerts(platform,item,quote_at);
CREATE INDEX IF NOT EXISTS market_exit_time ON market_exit_alerts(created_at,id);
"""


def ensure_trigger_score(connection):
    def has_column():
        return any(column[1] == 'trigger_score' for column in connection.execute('PRAGMA table_info(market_alerts)'))

    if not has_column():
        with connection:
            connection.execute('BEGIN IMMEDIATE')
            if not has_column():
                connection.execute('ALTER TABLE market_alerts ADD COLUMN trigger_score REAL')


def _db():
    connection = db()
    connection.row_factory = sqlite3.Row
    try:
        connection.executescript(SCHEMA + SALES_SCHEMA + ROTATION_SCHEMA)
        ensure_trigger_score(connection)
    except sqlite3.Error:
        connection.close()
        raise
    return connection


def push_key():
    value = os.getenv('SERVERCHAN_SENDKEY', '').strip()
    if not value:
        try:
            with Path('.streamlit/secrets.toml').open('rb') as config:
                value = str(tomllib.load(config).get('SERVERCHAN_SENDKEY', '')).strip()
        except (OSError, ValueError):
            return ''
    return value if re.fullmatch(r'SCT[A-Za-z0-9_-]{8,150}', value) else ''


def record_buy_alert(connection, row, now):
    if is_stattrak(row['item']):
        return False
    scored = with_market_score(row, row.get('volume_check'), now)
    if scored['signal'] != 'buy':
        return False
    plan = trade_plan(scored, now)
    if not plan or not plan['ready']:
        return False
    observed = (row['platform'], row['item'], row['quote_at'], row['buy'])
    recorded = connection.execute(
        'SELECT id,state FROM market_alerts WHERE platform=? AND item=? AND quote_at=? AND score=? ORDER BY id DESC LIMIT 1',
        observed,
    ).fetchone()
    if recorded and recorded[1] != 'app':
        return False
    cooling_down = connection.execute(
        f"""SELECT 1 FROM market_alerts WHERE platform=? AND item=? AND push_attempt_at>=?
            AND state IN {BUY_PUSH_STATES} LIMIT 1""",
        (row['platform'], row['item'], now - COOLDOWN),
    ).fetchone()
    if recorded:
        if not cooling_down:
            connection.execute("UPDATE market_alerts SET state='pending' WHERE id=?", (recorded[0],))
        return False
    score_text = (f'触发时综合买入分 {scored["buy"]:.1f}。若在记录时到账，'
                  f'预计最早 {beijing_time(plan["estimated_unlock_at"])}（北京时间）可以转手。')
    reason = '\n\n'.join((score_text, *decision_evidence(scored)))
    connection.execute(
        """INSERT INTO market_alerts(platform,item,label,score,quote_at,created_at,max_price,target,reason,state,trigger_score)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (row['platform'], row['item'], row['label'], row['buy'], row['quote_at'], int(now),
         str(plan['price']), str(plan['target']), reason, 'app' if cooling_down else 'pending', scored['buy']),
    )
    return True


def latest_alerts():
    now = time.time()
    with closing(_db()) as connection:
        if not connection.execute(f"SELECT 1 FROM market_alerts WHERE {non_stattrak_sql('item')} LIMIT 1").fetchone():
            return []
        rotation = rotation_detail_sql('a.platform', 'a.item', 'a.quote_at')
        rows = connection.execute(
            f'SELECT a.*, (SELECT m.detail {LIVE_OBSERVATION}) AS live_detail,s.fetched_at,s.versions,'
            f'{rotation} AS rotation_detail '
            f"FROM market_alerts a LEFT JOIN skinport_sales s ON s.item=a.item "
            f"WHERE {non_stattrak_sql('a.item')} ORDER BY a.id DESC LIMIT 30", _bounds(now),
        ).fetchall()
    return [_buy_live_status(dict(row), now) for row in rows]


def _buy_live_status(alert, now):
    detail = alert.pop('live_detail')
    fetched_at, versions = alert.pop('fetched_at'), alert.pop('versions')
    base = json.loads(detail) if detail else {}
    base.pop('rotation', None)
    if rotation := alert.pop('rotation_detail', None):
        base['rotation'] = json.loads(rotation)
    check = volume_check(base.get('technical'), fetched_at, json.loads(versions or '[]'), now) if detail else None
    scored = with_market_score(base, check, now)
    early_conflict = scored.get('buy_stage') in TRIAL_STAGES and early_volume_conflict(check, now)
    alert['is_current'] = (detail is not None and scored.get('signal', 'buy') == 'buy'
                           and not entry_heat(scored, scored.get('technical') or {})
                           and not early_conflict and not volume_blocks(check, 'buy', now))
    alert['current_score'] = scored.get('buy') if alert['is_current'] else None
    return alert


def signal_history(*, side='all', since=0, limit=21, now=None):
    now = time.time() if now is None else now
    with closing(_db()) as connection:
        has_market = connection.execute("SELECT 1 FROM sqlite_master WHERE name='market_latest'").fetchone()
        live_detail = f"CASE WHEN a.side='buy' THEN (SELECT m.detail {LIVE_OBSERVATION}) END" if has_market else 'NULL'
        rotation = f"CASE WHEN a.side='buy' THEN {rotation_detail_sql('a.platform', 'a.item', 'a.quote_at')} END" if has_market else 'NULL'
        rows = connection.execute(
            f"""WITH timeline AS (
                    SELECT 'buy' AS side,id,platform,item,label,score,quote_at,created_at,max_price AS price,
                           target, NULL AS net, NULL AS quantity,reason,state,trigger_score
                    FROM market_alerts WHERE :side IN ('all','buy') AND created_at>=:since
                        AND {non_stattrak_sql('item')}
                    UNION ALL
                    SELECT 'sell',id,platform,item,label,score,quote_at,created_at,price,
                           NULL, net, quantity,reason,state,NULL
                    FROM market_exit_alerts WHERE :side IN ('all','sell') AND created_at>=:since
                        AND {non_stattrak_sql('item')}
                    ORDER BY created_at DESC,id DESC,side LIMIT :limit
                )
                SELECT a.*, {live_detail} AS live_detail, {rotation} AS rotation_detail,
                       s.fetched_at,s.versions
                FROM timeline a LEFT JOIN skinport_sales s ON s.item=a.item AND a.side='buy'
                ORDER BY a.created_at DESC,a.id DESC,a.side""",
            dict(_bounds(now), side=side, since=since, limit=limit),
        ).fetchall()
    output = []
    for row in rows:
        alert = dict(row)
        if alert['side'] == 'buy':
            _buy_live_status(alert, now)
        else:
            for field in ('live_detail', 'rotation_detail', 'fetched_at', 'versions'):
                alert.pop(field)
        output.append(alert)
    return output


def latest_exit_alerts():
    with closing(_db()) as connection:
        return [dict(row) for row in connection.execute(
            'SELECT * FROM market_exit_alerts ORDER BY id DESC LIMIT 30',
        )]


def signal_time(timestamp):
    return datetime.fromtimestamp(timestamp, ZoneInfo('Asia/Shanghai')).strftime('%Y-%m-%d %H:%M:%S')


def _attempts_today(connection, now):
    today = datetime.fromtimestamp(now, ZoneInfo('Asia/Shanghai')).replace(hour=0, minute=0, second=0, microsecond=0)
    after = today.timestamp()
    buy = connection.execute(
        f"""SELECT COUNT(*) FROM market_alerts WHERE push_attempt_at>=?
            AND state IN {BUY_PUSH_STATES}""", (after,),
    ).fetchone()[0]
    sell = connection.execute(
        'SELECT COUNT(*) FROM market_exit_alerts WHERE push_attempt_at>=?', (after,),
    ).fetchone()[0]
    return buy + sell


def send_wechat(title, message, *, key=None, api=None):
    key = key or push_key()
    if not key:
        return 'unconfigured'
    try:
        post = api.post if api else httpx.post
        response = post(
            f'https://sctapi.ftqq.com/{key}.send', data={'title': title, 'desp': message},
            timeout=7, follow_redirects=False,
        )
        if response.status_code == 200:
            body = response.json()
            if isinstance(body, dict) and body.get('code') == 0:
                return 'sent'
    except httpx.RequestError:
        return 'uncertain'
    except ValueError:
        pass
    return 'failed'


def notify_exit(row, now, *, api=None, push=True):
    if row['signal'] != 'sell' or is_stattrak(row['item']):
        return False
    position = monitored_positions(now).get(row['item'])
    if position is None or not position.get('exit_tracking', True):
        return False
    label, quantity = position['label'], position['quantity']
    delivery = delivery_status(position, row['platform'], now)
    availability = exit_state(delivery, row['quote_at'])
    sellable = delivery['available'] if availability == 'ready' else 0
    plan = trade_plan(row, now, holding=quantity, sellable=sellable)
    if not plan['steps']:
        return False
    metric = row['metrics']
    detail = f'{EXIT_LABELS[availability]}。{delivery_text(delivery, now)}。'
    recent = recent_position_text(position)
    reason = '\n\n'.join(filter(None, (detail, recent, *decision_evidence(row))))
    key = push_key() if push and sellable else ''
    with closing(_db()) as connection, connection:
        connection.execute('BEGIN IMMEDIATE')
        if exit_tracking_paused(connection, row['item']):
            return False
        recorded = connection.execute(
            f'''SELECT id,state,created_at FROM market_exit_alerts WHERE platform=? AND item=? AND quote_at=?
                AND score=? AND quantity=? AND (state=? OR (?='ready' AND state NOT IN {BLOCKED_EXIT_STATES}))
                ORDER BY id DESC LIMIT 1''',
            (row['platform'], row['item'], row['quote_at'], row['sell'], quantity, availability, availability),
        ).fetchone()
        cooling_down = key and connection.execute(
            '''SELECT 1 FROM market_exit_alerts WHERE platform=? AND item=? AND created_at>=?
               AND push_attempt_at>=? LIMIT 1''',
            (row['platform'], row['item'], now - COOLDOWN - ACTION_QUOTE_AGE, now - COOLDOWN),
        ).fetchone()
        send = bool(key) and not cooling_down and _attempts_today(connection, now) < PUSH_DAILY_LIMIT
        if recorded is None:
            state = ('sending' if send else 'app') if sellable else availability
            alert_id = connection.execute(
                '''INSERT INTO market_exit_alerts(platform,item,label,score,quantity,quote_at,created_at,price,net,reason,state,push_attempt_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)''',
                (row['platform'], row['item'], label, row['sell'], quantity, row['quote_at'], int(now),
                 str(plan['price']), f'{metric["net_bid"]:.2f}', reason, state, int(now) if send else None),
            ).lastrowid
        else:
            if not send or recorded['state'] != 'app':
                return False
            alert_id = recorded['id']
            connection.execute(
                "UPDATE market_exit_alerts SET state='sending',push_attempt_at=? WHERE id=?", (int(now), alert_id),
            )
    if send:
        with closing(_db()) as connection, connection:
            if exit_tracking_paused(connection, row['item']):
                connection.execute("UPDATE market_exit_alerts SET state='app',push_attempt_at=NULL WHERE id=?", (alert_id,))
                return True
        title = f'CS2 持仓出手提醒 {row["sell"]:.1f} 分'
        source = '重点跟踪持仓。' if recent or position['registered_quantity'] else '来自已核对的 Steam 库存。'
        recorded_at = recorded['created_at'] if recorded else int(now)
        message = (f'{label} · {row["item"]}\n\n记录时间 {signal_time(recorded_at)}（北京时间）。'
                   f'平台 {row["platform"]}，核对持有 {quantity} 件。'
                   f'{source}'
                   f'当前可交付 {sellable} 件，首批参考 {plan["quantity"]} 件。'
                   f'参考求购 ¥{plan["price"]}，扣费后约 ¥{metric["net_bid"]:.2f} / 件。'
                   f'请先核对当前可交付的件数，再在「我的库存」查看分批计划。\n\n{reason}')
        state = send_wechat(title, message, key=key, api=api)
        with closing(_db()) as connection, connection:
            connection.execute('UPDATE market_exit_alerts SET state=? WHERE id=?', (state, alert_id))
    return True


def _claim(now):
    with closing(_db()) as connection, connection:
        connection.execute('BEGIN IMMEDIATE')
        connection.execute(
            "UPDATE market_alerts SET state='uncertain' WHERE state='sending' AND push_attempt_at<?",
            (now - ACTION_QUOTE_AGE,),
        )
        connection.execute(
            "UPDATE market_alerts SET state='expired' WHERE state='pending' AND quote_at<?",
            (now - ACTION_QUOTE_AGE,),
        )
        if _attempts_today(connection, now) >= PUSH_DAILY_LIMIT:
            return None
        alert = connection.execute(
            f"""SELECT a.*,r.id AS run_id,r.fee,p.copies AS population,p.fetched_at AS population_at
                FROM market_alerts a JOIN market_latest l ON l.platform=a.platform AND l.item=a.item
                JOIN market_runs r ON r.id=l.run_id JOIN market_population p ON p.item=a.item
                WHERE a.state='pending'
                AND (a.push_attempt_at IS NULL OR a.push_attempt_at<=:retry_before)
                AND EXISTS(SELECT 1 {LIVE_OBSERVATION})
                AND NOT EXISTS(
                    SELECT 1 FROM market_alerts previous
                    WHERE previous.platform=a.platform AND previous.item=a.item
                      AND previous.push_attempt_at>=:cooldown_after
                      AND previous.state IN {BUY_PUSH_STATES}
                )
                ORDER BY COALESCE(a.trigger_score,a.score) DESC,a.id LIMIT 1""",
            dict(_bounds(now), retry_before=now - RECHECK_INTERVAL, cooldown_after=now - COOLDOWN),
        ).fetchone()
        if alert is not None:
            connection.execute(
                "UPDATE market_alerts SET state='sending',push_attempt_at=? WHERE id=?", (int(now), alert['id']),
            )
        return alert


def deliver_next(now=None, *, api=None, recheck):
    key = push_key()
    if not key:
        return
    alert = _claim(time.time() if now is None else now)
    if alert is None:
        return
    try:
        checked = recheck(alert)
    except sqlite3.Error:
        checked = None
    checked_at = time.time() if now is None else now
    with closing(_db()) as connection, connection:
        if checked is None:
            # The provider was unavailable. Retry while the original signal is fresh.
            connection.execute("UPDATE market_alerts SET state='pending' WHERE id=?", (alert['id'],))
            return
        rotation = rotation_detail_sql('a.platform', 'a.item', 'a.quote_at')
        live_row = connection.execute(
            f"""SELECT (SELECT m.detail {LIVE_OBSERVATION}) AS live_detail,
                       s.fetched_at,s.versions,{rotation} AS rotation_detail
                FROM market_alerts a LEFT JOIN skinport_sales s ON s.item=a.item WHERE a.id=:id""",
            dict(_bounds(checked_at), id=alert['id']),
        ).fetchone()
        live = _buy_live_status(dict(live_row), checked_at) if live_row is not None else {}
        if not checked or not live.get('is_current'):
            state = 'expired' if checked_at - alert['quote_at'] > ACTION_QUOTE_AGE else 'changed'
            connection.execute(
                "UPDATE market_alerts SET state=?,push_attempt_at=NULL WHERE id=?", (state, alert['id']),
            )
            return
    details = checked if isinstance(checked, dict) else alert
    score = live.get('current_score') if details is alert else details['score']
    action = '低位试单' if isinstance(checked, dict) and checked.get('buy_stage') == LOW_ENTRY_STAGE else '买入'
    title = f'CS2 {action}提醒 {(details["score"] if score is None else score):.1f} 分'
    message = (f'{alert["label"]}\n\n{alert["item"]}\n\n'
               f'记录时间 {signal_time(alert["created_at"])}（北京时间）。'
               f'若现在到账，预计最早 {beijing_time(checked_at + TRADE_PROTECTION_SECONDS)}（北京时间）可以转手。'
               f'复核后的每件限价 ¥{details["max_price"]}，扣费目标挂牌 ¥{details["target"]}。'
               f'先看雷达里的最新盘口与预算，首笔以 1 件试单做复核。\n\n{details["reason"]}')
    state = send_wechat(title, message, key=key, api=api)
    with closing(_db()) as connection, connection:
        connection.execute('UPDATE market_alerts SET state=? WHERE id=?', (state, alert['id']))
        connection.execute(
            "UPDATE market_alerts SET state='app' WHERE platform=? AND item=? AND state='pending'",
            (alert['platform'], alert['item']),
        )

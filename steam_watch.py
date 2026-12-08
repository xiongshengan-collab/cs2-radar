import os
import sqlite3
import time
import tomllib
from contextlib import closing
from pathlib import Path

from inventory import holdings
from names_zh import is_stattrak, zh
from public_inventory import DELIVERY_FIELDS, InventoryError, _profile, read_inventory
from radar_core import db
from trade_availability import TRADE_PROTECTION_SECONDS, beijing_time

SYNC_INTERVAL = 300
SYNC_RETRY_INTERVAL = 900
MAX_AGE = 2700
ITEM_INTERVAL = 600
PURCHASE_INTERVAL = 300
STEAM_ONLY_SLOT = 120

SCHEMA = """
CREATE TABLE IF NOT EXISTS steam_watch (
    id INTEGER PRIMARY KEY CHECK(id=1), profile TEXT NOT NULL,
    attempted_at REAL NOT NULL DEFAULT 0, read_at INTEGER,
    complete INTEGER, note TEXT NOT NULL DEFAULT '', available INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS steam_owned (item TEXT PRIMARY KEY, quantity INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS steam_owned_delivery (
    item TEXT PRIMARY KEY, trade_ready INTEGER, trade_blocked INTEGER,
    market_ready INTEGER, market_blocked INTEGER, trade_unlock_at INTEGER, market_unlock_at INTEGER
);
CREATE TABLE IF NOT EXISTS steam_watch_checks (
    platform TEXT NOT NULL, item TEXT NOT NULL, checked_at REAL NOT NULL,
    PRIMARY KEY(platform,item)
);
CREATE TABLE IF NOT EXISTS steam_owned_assets (
    asset_id TEXT PRIMARY KEY, item TEXT, quantity INTEGER NOT NULL, observed_at INTEGER NOT NULL,
    recent_at INTEGER, source TEXT
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS steam_asset_coverage (id INTEGER PRIMARY KEY CHECK(id=1), read_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS inventory_exit_pauses (item TEXT PRIMARY KEY) WITHOUT ROWID;
"""


def _connect():
    connection = db()
    connection.row_factory = sqlite3.Row
    try:
        connection.executescript(SCHEMA)
    except sqlite3.Error:
        connection.close()
        raise
    return connection


def default_profile():
    profile = os.getenv('RADAR_STEAM_PROFILE', '').strip()
    if profile:
        return profile
    try:
        with Path('.streamlit/secrets.toml').open('rb') as secrets:
            value = tomllib.load(secrets).get('RADAR_STEAM_PROFILE', '')
            return value.strip() if isinstance(value, str) else ''
    except (OSError, ValueError):
        return ''


def configure_profile(reference, *, replace=True):
    kind, name = _profile(reference)
    canonical = name if kind == 'profiles' else f'https://steamcommunity.com/id/{name}'
    with closing(_connect()) as connection, connection:
        connection.execute('BEGIN IMMEDIATE')
        current = connection.execute('SELECT profile FROM steam_watch WHERE id=1').fetchone()
        if current is None:
            connection.execute('INSERT INTO steam_watch(id,profile) VALUES (1,?)', (canonical,))
        elif replace and current['profile'] != canonical:
            connection.execute('DELETE FROM steam_owned')
            connection.execute('DELETE FROM steam_owned_delivery')
            connection.execute('DELETE FROM steam_owned_assets')
            connection.execute('DELETE FROM steam_asset_coverage')
            connection.execute('DELETE FROM steam_watch_checks')
            connection.execute(
                '''UPDATE steam_watch SET profile=?,attempted_at=0,read_at=NULL,complete=NULL,note='',available=0
                   WHERE id=1''', (canonical,),
            )


def exit_tracking_paused(connection, item):
    return connection.execute('SELECT 1 FROM inventory_exit_pauses WHERE item=?', (item,)).fetchone() is not None


def set_exit_tracking(item, active):
    with closing(_connect()) as connection, connection:
        if active:
            connection.execute('DELETE FROM inventory_exit_pauses WHERE item=?', (item,))
            connection.execute('UPDATE steam_watch_checks SET checked_at=0 WHERE item=?', (item,))
        else:
            connection.execute('INSERT OR IGNORE INTO inventory_exit_pauses VALUES (?)', (item,))


def steam_snapshot(now=None):
    now = int(time.time() if now is None else now)
    with closing(_connect()) as connection, connection:
        connection.execute('BEGIN')
        source = connection.execute('SELECT * FROM steam_watch WHERE id=1').fetchone()
        if source is None:
            return None
        snapshot = dict(source)
        snapshot['counts'] = dict(connection.execute('SELECT item,quantity FROM steam_owned ORDER BY quantity DESC, item'))
        snapshot['delivery'] = {row['item']: dict(row) for row in connection.execute('SELECT * FROM steam_owned_delivery')}
        snapshot['recent'] = {row['item']: dict(row) for row in connection.execute(
            '''SELECT item,SUM(quantity) AS quantity,MAX(recent_at) AS recent_at,
                      SUM(CASE WHEN source='unlock' THEN quantity ELSE 0 END) AS estimated
               FROM steam_owned_assets WHERE observed_at=? AND recent_at BETWEEN ? AND ? AND item IS NOT NULL
               GROUP BY item''', (source['read_at'], now - TRADE_PROTECTION_SECONDS, now),
        )}
        return snapshot


def _store_steam_assets(connection, result):
    assets = result.get('assets')
    if assets is None:
        return set()
    at = result['read_at']
    coverage = connection.execute('SELECT read_at FROM steam_asset_coverage WHERE id=1').fetchone()
    can_detect = bool(coverage and 0 < at - coverage['read_at'] <= TRADE_PROTECTION_SECONDS)
    prior = {row['asset_id']: row for row in connection.execute('SELECT * FROM steam_owned_assets')}
    rows, changes = [], set()
    for asset, (item, quantity, unlock_at) in assets.items():
        saved = prior.get(asset)
        stamp, source = (saved['recent_at'], saved['source']) if saved else (None, None)
        if item and unlock_at is not None and 0 < unlock_at - at <= TRADE_PROTECTION_SECONDS:
            stamp, source = unlock_at - TRADE_PROTECTION_SECONDS, 'unlock'
        elif item and not saved and can_detect:
            stamp, source = at, 'seen'
        if item and stamp is not None and (saved is None or (stamp, source) != (saved['recent_at'], saved['source'])):
            changes.add(item)
        rows.append((asset, item, quantity, at, stamp, source))
    connection.executemany('INSERT OR REPLACE INTO steam_owned_assets VALUES (?,?,?,?,?,?)', rows)
    if result['assets_comparable']:
        connection.execute('DELETE FROM steam_owned_assets WHERE observed_at<>?', (at,))
        connection.execute('INSERT OR REPLACE INTO steam_asset_coverage VALUES (1,?)', (at,))
    return changes


def sync_steam(*, force=False, now=None):
    current_time = time.time() if now is None else now
    profile = default_profile()
    if profile:
        configure_profile(profile, replace=False)
    with closing(_connect()) as connection, connection:
        connection.execute('BEGIN IMMEDIATE')
        current = connection.execute('SELECT profile,attempted_at,read_at,available,note FROM steam_watch WHERE id=1').fetchone()
        if current is None:
            return False
        interval = SYNC_INTERVAL
        if force:
            interval = 30
        elif not current['available'] and current['note']:
            interval = SYNC_RETRY_INTERVAL
        elif current['read_at'] and 60 <= current_time - current['attempted_at'] < SYNC_INTERVAL:
            crossed = connection.execute(
                """SELECT 1 FROM steam_owned_delivery WHERE (trade_unlock_at>? AND trade_unlock_at<=?)
                   OR (market_unlock_at>? AND market_unlock_at<=?) LIMIT 1""",
                (current['read_at'], current_time, current['read_at'], current_time),
            ).fetchone()
            if crossed:
                interval = 60
        if current_time - current['attempted_at'] < interval:
            return False
        reference = current['profile']
        connection.execute('UPDATE steam_watch SET attempted_at=? WHERE id=1', (current_time,))

    try:
        result = read_inventory(reference, include_assets=True)
    except InventoryError as exc:
        with closing(_connect()) as connection, connection:
            connection.execute(
                'UPDATE steam_watch SET note=?,available=0 WHERE id=1 AND profile=? AND attempted_at=?',
                (str(exc), reference, current_time),
            )
        return False

    with closing(_connect()) as connection, connection:
        connection.execute('BEGIN IMMEDIATE')
        saved = connection.execute(
            '''UPDATE steam_watch SET read_at=?,complete=?,note=?,available=1
               WHERE id=1 AND profile=? AND attempted_at=?''',
            (result['read_at'], int(result['complete']), result['warning'], reference, current_time),
        )
        if not saved.rowcount:
            return False
        delivery = result.get('delivery', {})
        previous = {row['item']: row for row in connection.execute(
            'SELECT item,trade_ready,market_ready FROM steam_owned_delivery',
        )}
        gains = {item for item, status in delivery.items() if any(
            status.get(field, 0) > (previous[item][field] if item in previous else 0)
            for field in ('trade_ready', 'market_ready')
        )}
        connection.execute('DELETE FROM steam_owned')
        connection.executemany('INSERT INTO steam_owned VALUES (?,?)', result['counts'].items())
        connection.execute('DELETE FROM steam_owned_delivery')
        connection.executemany(
            'INSERT INTO steam_owned_delivery VALUES (?,?,?,?,?,?,?)',
            ((item, *(status.get(field, None if field.endswith('_at') else 0) for field in DELIVERY_FIELDS))
             for item, status in delivery.items()),
        )
        gains.update(_store_steam_assets(connection, result))
        connection.executemany('UPDATE steam_watch_checks SET checked_at=0 WHERE item=?', ((item,) for item in gains))
    return True


def steam_inventory_is_current(snapshot, now):
    return bool(snapshot and snapshot['available'] and snapshot['read_at'] and 0 <= now - snapshot['read_at'] <= MAX_AGE)


def merge_positions(records, snapshot, now, *, paused=()):
    positions = {
        row['item']: dict(row, registered_quantity=row['quantity'], steam_quantity=0)
        for row in records if not is_stattrak(row['item'])
    }
    if steam_inventory_is_current(snapshot, now):
        for item, quantity in snapshot['counts'].items():
            if quantity <= 0 or is_stattrak(item):
                continue
            position = positions.setdefault(item, {
                'item': item, 'label': zh(item), 'quantity': quantity, 'quantity_costed': 0,
                'registered_quantity': 0, 'last_purchase_at': None,
            })
            position['steam_quantity'] = quantity
            position['steam_delivery'] = snapshot.get('delivery', {}).get(item, {})
            position['quantity'] = max(position['quantity'], quantity)
            position['steam_recent'] = snapshot.get('recent', {}).get(item)
    for item, position in positions.items():
        position['exit_tracking'] = item not in paused
    return positions


def monitored_positions(now, *, records=None, snapshot=None):
    with closing(_connect()) as connection:
        paused = {row['item'] for row in connection.execute('SELECT item FROM inventory_exit_pauses')}
    return merge_positions(holdings(now) if records is None else records,
                           steam_snapshot(now) if snapshot is None else snapshot, now, paused=paused)


def recent_position_at(position):
    return max(position.get('recent_purchase_at') or 0, (position.get('steam_recent') or {}).get('recent_at', 0))


def recent_position_text(position):
    parts = []
    if count := position.get('recent_purchased'):
        parts.append(f'近期登记买入 {count} 件 · {beijing_time(position["recent_purchase_at"])}')
    if steam := position.get('steam_recent'):
        source = '按解锁时间估算' if steam['estimated'] == steam['quantity'] else (
            '首次核对或解锁估算' if steam['estimated'] else '首次看到时间'
        )
        parts.append(f'Steam 近期入库线索 {steam["quantity"]} 件 · {beijing_time(steam["recent_at"])}（{source}）')
    return ' / '.join(parts)


def next_position(platform, now):
    positions = monitored_positions(now)
    if not positions:
        return None
    with closing(_connect()) as connection, connection:
        connection.execute('BEGIN IMMEDIATE')
        previous = dict(connection.execute(
            'SELECT item,checked_at FROM steam_watch_checks WHERE platform=?', (platform,),
        ))
        purchases, steam_only = [], []
        last_purchase_check = last_steam_check = 0
        for item, position in positions.items():
            if not position['exit_tracking']:
                continue
            checked = previous.get(item, 0)
            recent = recent_position_at(position)
            if position['registered_quantity'] or recent:
                last_purchase_check = max(last_purchase_check, checked)
                changed_at = max(recent, position['last_purchase_at'] or 0, position.get('last_unlock_at') or 0,
                                 position.get('delivery_updated_at') or 0)
                if not checked or checked < changed_at or now - checked >= PURCHASE_INTERVAL:
                    purchases.append((checked if checked >= changed_at else 0, -recent, item))
            else:
                last_steam_check = max(last_steam_check, checked)
                if not checked or now - checked >= ITEM_INTERVAL:
                    steam_only.append((checked, 0, item))
        # Give the Steam-only queue a regular turn even while registered buys are overdue.
        steam_due = steam_only and (not purchases or (
            last_purchase_check and now - last_steam_check >= STEAM_ONLY_SLOT
        ))
        queue = steam_only if steam_due else purchases
        if not queue:
            return None
        _, _, item = min(queue)
        connection.execute(
            '''INSERT INTO steam_watch_checks VALUES (?,?,?)
               ON CONFLICT(platform,item) DO UPDATE SET checked_at=excluded.checked_at''',
            (platform, item, now),
        )
    return item

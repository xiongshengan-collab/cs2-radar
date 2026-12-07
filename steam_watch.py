import os
import sqlite3
import time
import tomllib
from contextlib import closing
from pathlib import Path

from inventory import holdings
from names_zh import is_stattrak, zh
from public_inventory import InventoryError, _profile, read_inventory
from radar_core import db

SYNC_INTERVAL = 900
MAX_AGE = 2700
ITEM_INTERVAL = 600

SCHEMA = """
CREATE TABLE IF NOT EXISTS steam_watch (
    id INTEGER PRIMARY KEY CHECK(id=1), profile TEXT NOT NULL,
    attempted_at REAL NOT NULL DEFAULT 0, read_at INTEGER,
    complete INTEGER, note TEXT NOT NULL DEFAULT '', available INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS steam_owned (item TEXT PRIMARY KEY, quantity INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS steam_watch_checks (
    platform TEXT NOT NULL, item TEXT NOT NULL, checked_at REAL NOT NULL,
    PRIMARY KEY(platform,item)
);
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
            connection.execute('DELETE FROM steam_watch_checks')
            connection.execute(
                '''UPDATE steam_watch SET profile=?,attempted_at=0,read_at=NULL,complete=NULL,note='',available=0
                   WHERE id=1''', (canonical,),
            )


def steam_snapshot():
    with closing(_connect()) as connection:
        source = connection.execute('SELECT * FROM steam_watch WHERE id=1').fetchone()
        if source is None:
            return None
        snapshot = dict(source)
        snapshot['counts'] = dict(connection.execute('SELECT item,quantity FROM steam_owned ORDER BY quantity DESC, item'))
        return snapshot


def sync_steam(*, force=False, now=None):
    current_time = time.time() if now is None else now
    profile = default_profile()
    if profile:
        configure_profile(profile, replace=False)
    with closing(_connect()) as connection, connection:
        connection.execute('BEGIN IMMEDIATE')
        current = connection.execute('SELECT profile,attempted_at FROM steam_watch WHERE id=1').fetchone()
        interval = 30 if force else SYNC_INTERVAL
        if current is None or current_time - current['attempted_at'] < interval:
            return False
        reference = current['profile']
        connection.execute('UPDATE steam_watch SET attempted_at=? WHERE id=1', (current_time,))

    try:
        result = read_inventory(reference)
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
        connection.execute('DELETE FROM steam_owned')
        connection.executemany('INSERT INTO steam_owned VALUES (?,?)', result['counts'].items())
    return True


def steam_inventory_is_current(snapshot, now):
    return bool(snapshot and snapshot['available'] and snapshot['read_at'] and 0 <= now - snapshot['read_at'] <= MAX_AGE)


def monitored_positions(now):
    snapshot = steam_snapshot()
    if snapshot is not None:
        if not steam_inventory_is_current(snapshot, now):
            return {}
        positions = {item: (zh(item), quantity) for item, quantity in snapshot['counts'].items()}
    else:
        positions = {row['item']: (row['label'], row['quantity']) for row in holdings()}
    return {item: position for item, position in positions.items() if not is_stattrak(item)}


def next_position(platform, now):
    positions = monitored_positions(now)
    if not positions:
        return None
    with closing(_connect()) as connection, connection:
        connection.execute('BEGIN IMMEDIATE')
        previous = dict(connection.execute(
            'SELECT item,checked_at FROM steam_watch_checks WHERE platform=?', (platform,),
        ))
        item = min(positions, key=lambda name: (previous.get(name, 0), name))
        if now - previous.get(item, 0) < ITEM_INTERVAL:
            return None
        connection.execute(
            '''INSERT INTO steam_watch_checks VALUES (?,?,?)
               ON CONFLICT(platform,item) DO UPDATE SET checked_at=excluded.checked_at''',
            (platform, item, now),
        )
    return (item, *positions[item])

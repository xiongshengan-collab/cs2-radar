import sqlite3
import time
from contextlib import closing
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from radar_core import db
from trade_availability import DELIVERY_MODES, TRADE_PROTECTION_SECONDS


def _connect():
    connection = db()
    connection.row_factory = sqlite3.Row
    try:
        connection.executescript("""
            CREATE TABLE IF NOT EXISTS inventory_lots (
                id INTEGER PRIMARY KEY, item TEXT NOT NULL, label TEXT NOT NULL,
                platform TEXT NOT NULL, purchased_at INTEGER NOT NULL,
                purchased INTEGER NOT NULL CHECK(purchased>0),
                remaining INTEGER NOT NULL CHECK(remaining>=0 AND remaining<=purchased),
                unit_cost_cents INTEGER CHECK(unit_cost_cents>=0)
            );
            CREATE INDEX IF NOT EXISTS inventory_lots_item ON inventory_lots(item,id);
            CREATE TABLE IF NOT EXISTS inventory_lot_delivery (
                lot_id INTEGER PRIMARY KEY REFERENCES inventory_lots(id),
                mode TEXT NOT NULL, unlock_at INTEGER, updated_at INTEGER NOT NULL
            );
        """)
    except sqlite3.Error:
        connection.close()
        raise
    return connection


def _quantity(quantity):
    if type(quantity) is not int or quantity < 1:
        raise ValueError('件数必须为正整数。')
    return quantity


def _cost_cents(unit_cost):
    if unit_cost is None:
        return None
    try:
        cost = Decimal(str(unit_cost))
        if not cost.is_finite() or not 0 <= cost <= Decimal('10000000'):
            raise ValueError('请输入有效的每件成本。')
        return int((cost * 100).quantize(Decimal('1'), rounding=ROUND_HALF_UP))
    except InvalidOperation:
        raise ValueError('请输入有效的每件成本。') from None


def held_quantity(item):
    with closing(_connect()) as connection:
        return connection.execute(
            'SELECT COALESCE(SUM(remaining),0) FROM inventory_lots WHERE item=?', (item,),
        ).fetchone()[0]


def _unlock_time(mode, delivery_at, now):
    if mode not in DELIVERY_MODES:
        raise ValueError('请选择批次的交易状态。')
    if delivery_at is not None and (type(delivery_at) is not int or not 0 < delivery_at < 253402300799):
        raise ValueError('请输入有效的北京时间。')
    if mode == 'estimate':
        received_at = delivery_at if delivery_at is not None else now
        if received_at > now:
            raise ValueError('到账时间不能晚于现在。未到账时请选待确认。')
        return received_at + TRADE_PROTECTION_SECONDS
    if mode == 'steam' and delivery_at is None:
        raise ValueError('请填写 Steam 显示的可交易时间。')
    return {'ready': now, 'steam': delivery_at}.get(mode)


def record_purchase(item, label, platform, quantity, unit_cost=None, *, delivery_mode='unknown', delivery_at=None):
    quantity = _quantity(quantity)
    cost = _cost_cents(unit_cost)
    if not item.strip():
        raise ValueError('请选择带有完整 Steam 市场名的饰品。')
    now = int(time.time())
    unlock_at = _unlock_time(delivery_mode, delivery_at, now)
    with closing(_connect()) as connection, connection:
        lot = connection.execute(
            """INSERT INTO inventory_lots(item,label,platform,purchased_at,purchased,remaining,unit_cost_cents)
               VALUES (?,?,?,?,?,?,?)""",
            (item, label, platform, now, quantity, quantity, cost),
        )
        connection.execute('INSERT INTO inventory_lot_delivery VALUES (?,?,?,?)',
                           (lot.lastrowid, delivery_mode, unlock_at, now))
        return connection.execute(
            'SELECT SUM(remaining) FROM inventory_lots WHERE item=?', (item,),
        ).fetchone()[0]


def record_exit(item, quantity):
    remaining_to_remove = _quantity(quantity)
    now = int(time.time())
    with closing(_connect()) as connection, connection:
        connection.execute('BEGIN IMMEDIATE')
        lots = connection.execute(
            """SELECT l.id,l.remaining FROM inventory_lots l LEFT JOIN inventory_lot_delivery d ON d.lot_id=l.id
               WHERE l.item=? AND l.remaining>0
               ORDER BY CASE WHEN d.unlock_at>? THEN 2 WHEN d.mode IN ('ready','steam') THEN 0 ELSE 1 END,l.id""",
            (item, now),
        ).fetchall()
        held = sum(lot['remaining'] for lot in lots)
        if held < remaining_to_remove:
            raise ValueError(f'当前库存只有 {held} 件。')
        for lot in lots:
            removed = min(lot['remaining'], remaining_to_remove)
            connection.execute(
                'UPDATE inventory_lots SET remaining=remaining-? WHERE id=?', (removed, lot['id']),
            )
            remaining_to_remove -= removed
            if remaining_to_remove == 0:
                break
        return held - quantity


def purchase_lots(item):
    with closing(_connect()) as connection:
        return [dict(row) for row in connection.execute(
            """SELECT l.id,l.platform,l.purchased_at,l.remaining,
                      COALESCE(d.mode,'unknown') AS mode,d.unlock_at
               FROM inventory_lots l LEFT JOIN inventory_lot_delivery d ON d.lot_id=l.id
               WHERE l.item=? AND l.remaining>0 ORDER BY l.id DESC""", (item,),
        )]


def update_lot_delivery(lot_id, mode, delivery_at=None):
    now = int(time.time())
    unlock_at = _unlock_time(mode, delivery_at, now)
    with closing(_connect()) as connection, connection:
        saved = connection.execute(
            """INSERT INTO inventory_lot_delivery(lot_id,mode,unlock_at,updated_at)
               SELECT id,?,?,? FROM inventory_lots WHERE id=? AND remaining>0
               ON CONFLICT(lot_id) DO UPDATE SET mode=excluded.mode,unlock_at=excluded.unlock_at,updated_at=excluded.updated_at""",
            (mode, unlock_at, now, lot_id),
        )
        if not saved.rowcount:
            raise ValueError('这个批次已无剩余持仓。')


def holdings(now=None):
    now = int(time.time() if now is None else now)
    with closing(_connect()) as connection:
        return [dict(row) for row in connection.execute("""
            SELECT item,MAX(label) AS label, SUM(remaining) AS quantity,
                   SUM(CASE WHEN unit_cost_cents IS NOT NULL THEN remaining ELSE 0 END) AS quantity_costed,
                   SUM(remaining*unit_cost_cents) AS known_cost_cents,
                   GROUP_CONCAT(DISTINCT platform) AS platforms, MAX(purchased_at) AS last_purchase_at,
                   SUM(CASE WHEN purchased_at BETWEEN :recent AND :now THEN remaining ELSE 0 END) AS recent_purchased,
                   MAX(CASE WHEN purchased_at BETWEEN :recent AND :now THEN purchased_at END) AS recent_purchase_at,
                   SUM(CASE WHEN d.unlock_at>:now THEN remaining ELSE 0 END) AS locked_quantity,
                   SUM(CASE WHEN d.unlock_at<=:now AND d.mode IN ('ready','steam') THEN remaining ELSE 0 END)
                       AS available_quantity,
                   MIN(CASE WHEN d.unlock_at>:now THEN d.unlock_at END) AS next_unlock_at,
                   MAX(CASE WHEN d.unlock_at<=:now THEN d.unlock_at END) AS last_unlock_at,
                   MAX(d.updated_at) AS delivery_updated_at
            FROM inventory_lots l LEFT JOIN inventory_lot_delivery d ON d.lot_id=l.id WHERE remaining>0
            GROUP BY item ORDER BY label, item
        """, {'now': now, 'recent': now - TRADE_PROTECTION_SECONDS})]

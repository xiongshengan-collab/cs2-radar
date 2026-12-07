import sqlite3
import time
from contextlib import closing
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from radar_core import db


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


def record_purchase(item, label, platform, quantity, unit_cost=None):
    quantity = _quantity(quantity)
    cost = _cost_cents(unit_cost)
    if not item.strip():
        raise ValueError('请选择带有完整 Steam 市场名的饰品。')
    with closing(_connect()) as connection, connection:
        connection.execute(
            """INSERT INTO inventory_lots(item,label,platform,purchased_at,purchased,remaining,unit_cost_cents)
               VALUES (?,?,?,?,?,?,?)""",
            (item, label, platform, int(time.time()), quantity, quantity, cost),
        )
        return connection.execute(
            'SELECT SUM(remaining) FROM inventory_lots WHERE item=?', (item,),
        ).fetchone()[0]


def record_exit(item, quantity):
    remaining_to_remove = _quantity(quantity)
    with closing(_connect()) as connection, connection:
        connection.execute('BEGIN IMMEDIATE')
        lots = connection.execute(
            'SELECT id,remaining FROM inventory_lots WHERE item=? AND remaining>0 ORDER BY id', (item,),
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


def holdings():
    with closing(_connect()) as connection:
        return [dict(row) for row in connection.execute("""
            SELECT item,MAX(label) AS label, SUM(remaining) AS quantity,
                   SUM(CASE WHEN unit_cost_cents IS NOT NULL THEN remaining ELSE 0 END) AS quantity_costed,
                   SUM(remaining*unit_cost_cents) AS known_cost_cents,
                   GROUP_CONCAT(DISTINCT platform) AS platforms, MAX(purchased_at) AS last_purchase_at
            FROM inventory_lots WHERE remaining>0
            GROUP BY item ORDER BY label, item
        """)]

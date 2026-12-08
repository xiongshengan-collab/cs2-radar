import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from inventory import held_quantity, holdings, purchase_lots, record_exit, record_purchase
from trade_availability import TRADE_PROTECTION_SECONDS, delivery_status


class InventoryTests(unittest.TestCase):
    def test_purchases_persist_and_exact_wears_stay_separate(self):
        first = 'AK-47 | Point Disarray (Factory New)'
        other = 'AK-47 | Point Disarray (Minimal Wear)'
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            os.environ, {'RADAR_DB': str(Path(tmp) / 'inventory.sqlite3')},
        ):
            self.assertEqual(record_purchase(first, '混沌点阵｜崭新出厂', 'YOUPIN', 3, '270.25'), 3)
            self.assertEqual(record_purchase(first, '混沌点阵｜崭新出厂', 'BUFF', 2), 5)
            record_purchase(other, '混沌点阵｜略有磨损', 'BUFF', 1, '100.00')
            self.assertEqual(held_quantity(first), 5)
            self.assertEqual(held_quantity(other), 1)
            row = next(row for row in holdings() if row['item'] == first)
            self.assertEqual((row['quantity_costed'], row['known_cost_cents']), (3, 81075))
            self.assertEqual(record_exit(first, 2), 3)
            self.assertEqual(held_quantity(first), 3)
            row = next(row for row in holdings() if row['item'] == first)
            self.assertEqual((row['quantity_costed'], row['known_cost_cents']), (1, 27025))
            with self.assertRaises(ValueError):
                record_exit(first, 4)
            self.assertEqual(held_quantity(first), 3)

    def test_mixed_lots_keep_separate_unlock_times_and_deduct_ready_stock_first(self):
        item = 'AK-47 | Point Disarray (Factory New)'
        now = 1_850_000_000
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            os.environ, {'RADAR_DB': str(Path(tmp) / 'inventory.sqlite3')},
        ), patch('inventory.time.time', return_value=now):
            record_purchase(item, item, 'YOUPIN', 3, delivery_mode='estimate')
            record_purchase(item, item, 'YOUPIN', 2, delivery_mode='steam', delivery_at=now + 3600)
            record_purchase(item, item, 'YOUPIN', 1, delivery_mode='ready')
            status = delivery_status(holdings(now)[0], 'YOUPIN', now)
            self.assertEqual((status['available'], status['restricted'], status['unlock_at']), (1, 5, now + 3600))
            self.assertEqual(record_exit(item, 1), 5)
            self.assertEqual([lot['remaining'] for lot in purchase_lots(item)], [2, 3])
            due = now + TRADE_PROTECTION_SECONDS
            status = delivery_status(holdings(due)[0], 'YOUPIN', due)
            self.assertEqual((status['available'], status['restricted'], status['unknown']), (2, 0, 3))

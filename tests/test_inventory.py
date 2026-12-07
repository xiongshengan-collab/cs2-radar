import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from inventory import held_quantity, holdings, record_exit, record_purchase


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

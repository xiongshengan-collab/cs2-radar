import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from market_volume import _parse_history, read_sales, refresh_sales, volume_check, volume_trend
from test_trade_workflow import ITEM, candidate
from trade_plan import trade_plan


def sales(day=30, week=90, month=180, version=None):
    return {
        'market_hash_name': ITEM, 'version': version, 'currency': 'CNY',
        'last_24_hours': {'volume': day, 'median': 85},
        'last_7_days': {'volume': week, 'median': 90},
        'last_30_days': {'volume': month, 'median': 100},
    }


class MarketVolumeTests(unittest.TestCase):
    def test_exact_names_and_versions_and_explicit_zero(self):
        other = dict(sales(), market_hash_name=ITEM.replace('Factory New', 'Minimal Wear'))
        rows = _parse_history([sales(day=0), sales(version='Phase 1'), other], [ITEM, 'Unknown'])
        self.assertEqual(rows['Unknown'], [])
        self.assertEqual([row['version'] for row in rows[ITEM]], [None, 'Phase 1'])
        zero = rows[ITEM][0]['windows']['24h']
        self.assertEqual(zero, {'volume': 0, 'median': None})
        self.assertIsNone(volume_check({'day': {'side': 'buy'}}, 10, rows[ITEM], 10))

    def test_baseline_excludes_recent_and_thin_samples_do_not_confirm(self):
        windows = _parse_history([sales()], [ITEM])[ITEM][0]['windows']
        day = volume_trend(windows, '24h', '7d', 1, 7)
        self.assertEqual((day['previous'], day['multiple'], day['direction']), (10, 3, 'sell'))
        thin = _parse_history([sales(day=3, week=4, month=6)], [ITEM])[ITEM][0]['windows']
        self.assertIsNone(volume_trend(thin, '24h', '7d', 1, 7)['direction'])

    def test_joint_conflict_changes_plan_until_volume_ages_out(self):
        now = time.time()
        row = candidate('buy', 76) | {'quote_at': now, 'population_at': now}
        records = _parse_history([sales()], [ITEM])[ITEM]
        check = volume_check(row['technical'], now, records, now)
        self.assertEqual(check['blocked_side'], 'buy')
        self.assertFalse(trade_plan(row | {'volume_check': check}, now)['ready'])
        self.assertIsNone(volume_check(row['technical'], now - 7201, records, now))
        self.assertTrue(trade_plan(row | {'volume_check': check | {'fetched_at': now - 7201}}, now)['ready'])
        day_only = _parse_history([sales(month=330)], [ITEM])[ITEM]
        mixed = volume_check(row['technical'], now, day_only, now)
        self.assertEqual(mixed['periods']['day']['status'], 'conflict')
        self.assertIsNone(mixed['blocked_side'])
        self.assertTrue(trade_plan(row | {'volume_check': mixed}, now)['ready'])

    def test_cache_retains_existing_data_and_respects_request_spacing(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
            'RADAR_DB': str(Path(tmp) / 'sales.sqlite3'),
        }), patch('market_volume._fetch_history', return_value=_parse_history([sales()], [ITEM])) as fetch:
            self.assertEqual(refresh_sales([ITEM]), '')
            captured, records = read_sales(ITEM)
            self.assertIsNotNone(captured)
            self.assertEqual(records[0]['windows']['24h']['volume'], 30)
            self.assertEqual(refresh_sales([ITEM]), '')
            self.assertIn('冷却', refresh_sales(['Other']))
            fetch.assert_called_once_with([ITEM])

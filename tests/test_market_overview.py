import json
import os
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from market_overview import entry_view, index_trend, market_sample, summarize_sectors
from market_scan import _connect, _new_round
from radar_core import candles


def quote_row(weapon, index, *, price=100, supply=30, demand=12):
    return {'item': f'{weapon} | Test {index} (Factory New)', 'price': price, 'base_price': 100,
            'supply': supply, 'base_supply': 30, 'demand': demand, 'base_demand': 12}


class MarketOverviewTests(unittest.TestCase):
    def test_rotation_with_clear_order_support_and_small_sample_guard(self):
        rifles = [quote_row('AK-47', i, price=101, supply=20, demand=19) for i in range(12)]
        pistols = [quote_row('USP-S', i, price=99, supply=38, demand=5) for i in range(14)]
        knives = [quote_row('★ Karambit', i, price=101, supply=20, demand=19) for i in range(3)]
        flat = [quote_row('MP9', i) for i in range(8)]
        broad, sectors = summarize_sectors(rifles + pistols + knives + flat)
        self.assertTrue(broad['enough'])
        self.assertEqual(sectors['步枪']['labels'], ['相对领涨', '挂单承接集中'])
        self.assertEqual(sectors['手枪']['labels'], ['相对走弱', '挂单抛压集中'])
        self.assertEqual(sectors['刀具']['labels'], [])
        self.assertEqual(sectors['步枪']['support'], 12)

    def test_missing_24_hour_coverage_blocks_market_entry(self):
        now = int(time.time())
        index = {'timestamp': now, 'change_pct': 1.4}
        trends = {'day': {'side': 'buy'}, 'week': {'side': 'buy'}}
        self.assertEqual(entry_view(index, trends, {'enough': False}, now)[0], '先观察')
        day = {'enough': True, 'median': 1., 'up': .70, 'down': .15}
        self.assertEqual(entry_view(index, trends, day, now)[0], '可小额试单')
        self.assertEqual(entry_view(index, trends, day, now + 4000)[0], '数据待更新')
        trends = {'day': {'side': 'sell'}, 'week': {'side': 'sell'}}
        self.assertEqual(entry_view(index, trends, day, now)[0], '暂缓开新仓')

    def test_index_ma_uses_closed_contiguous_bars(self):
        now = int(time.time())
        period = 7 * 86400
        points = [
            {'timestamp': now - (16 - index) * period, 'open': 99 + index,
             'high': 103 + index, 'low': 98 + index, 'close': 101 + index}
            for index in range(17)
        ]
        bullish = index_trend(candles({'points': points}), 'week', now)
        self.assertEqual(bullish['side'], 'buy')
        self.assertEqual(len(bullish['chart']), 16)
        self.assertEqual(index_trend(candles({'points': points[:-4] + points[-3:]}), 'week', now)['side'], 'missing')

    def test_snapshot_pairing_preserves_exact_wear_and_platform(self):
        now = int(time.time())
        item = 'AK-47 | Test (Factory New)'
        different_wear = 'AK-47 | Test (Minimal Wear)'
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {
            'RADAR_DB': str(Path(directory) / 'radar.sqlite3'),
        }):
            with closing(_connect()) as connection, connection:
                run = _new_round(connection, 'YOUPIN', .025, 'test', now)
                connection.execute('INSERT INTO market_population VALUES (?,?,?)', (item, 20_000, now))
                connection.execute('INSERT INTO market_latest VALUES (?,?,?,?,?)', ('YOUPIN', 'test', run, item, 0))
                connection.execute(
                    'INSERT INTO market_items VALUES (?,?,?,?,?,?,?,?,?,?)',
                    (run, item, '测试饰品', 'wait', now, None, None, 30, 0, json.dumps({})),
                )
                connection.executemany('INSERT INTO snapshots VALUES (?,?,?,?,?,?)', (
                    (item, 'YOUPIN', now, 100, 20, 18), (item, 'BUFF', now - 3700, 20, 30, 10),
                    (different_wear, 'YOUPIN', now - 3700, 40, 40, 30),
                ))
                connection.execute('INSERT INTO snapshot_near_orders VALUES (?,?,?,?)', (item, 'YOUPIN', now, 18))
            stats, _ = market_sample('YOUPIN', 1, now)
            self.assertEqual((stats['total'], stats['n']), (1, 0))
            with closing(_connect()) as connection, connection:
                connection.execute('INSERT INTO snapshots VALUES (?,?,?,?,?,?)', (item, 'YOUPIN', now - 3600, 99, 30, 12))
            _, sectors = market_sample('YOUPIN', 1, now)
            self.assertEqual(sectors['步枪']['moves'][0]['kind'], '')
            with closing(_connect()) as connection, connection:
                connection.execute('INSERT INTO snapshot_near_orders VALUES (?,?,?,?)', (item, 'YOUPIN', now - 3600, 12))
            _, sectors = market_sample('YOUPIN', 1, now)
            matches = sectors['步枪']['moves']
            self.assertEqual(len(matches), 1)
            self.assertEqual(matches[0]['kind'], '承接迹象')

    def test_daily_recovery_with_weak_week_is_observation(self):
        now = int(time.time())
        index = {'timestamp': now, 'change_pct': 1.4}
        day = {'enough': True, 'median': 1., 'up': .70, 'down': .15}
        trends = {'day': {'side': 'buy'}, 'week': {'side': 'sell'}}
        self.assertEqual(entry_view(index, trends, day, now)[0], '回暖观察')
        self.assertEqual(entry_view(index, trends, day | {'up': .4}, now)[0], '先观察')

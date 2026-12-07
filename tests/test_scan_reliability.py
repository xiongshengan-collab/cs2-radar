import json
import os
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

import market_alerts as alerts
import market_scan as scan
from steam_mcp import MCPError
from test_trade_workflow import ITEM, candidate


class AlertReliabilityTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {
            'RADAR_DB': str(Path(directory) / 'reliability.sqlite3'),
            'SERVERCHAN_SENDKEY': 'SCTOnlyForTests123',
        }))
        self.now = int(time.time())
        self.connection = self.enterContext(closing(scan._connect()))
        with self.connection:
            self.run_id = scan._new_round(self.connection, 'YOUPIN', .025, 'test-worker', self.now)
            self.connection.execute('INSERT INTO market_population VALUES (?,?,?)', (ITEM, 25000, self.now))
            self.connection.execute(
                'INSERT INTO market_latest VALUES (?,?,?,?,0)', ('YOUPIN', 'test-family', self.run_id, ITEM),
            )

    def record(self, score, when=None):
        when = self.now if when is None else when
        row = dict(candidate('buy', score), quote_at=when, population_at=self.now)
        with self.connection:
            self.connection.execute(
                'INSERT OR REPLACE INTO market_items VALUES (?,?,?,?,?,?,?,?,?,?)',
                (self.run_id, ITEM, row['label'], 'buy', when, score, row['sell'], row['coverage'], 0,
                 json.dumps(row)),
            )
            return alerts.record_buy_alert(self.connection, row, max(self.now, when))

    def test_upgrade_reaches_strong_alert_once_within_cooldown(self):
        self.assertTrue(self.record(63))
        self.assertFalse(self.record(67))
        self.assertTrue(self.record(75))
        self.assertFalse(self.record(75))
        rows = alerts.latest_alerts()
        self.assertEqual([(row['state'], bool(row['is_current'])) for row in rows], [('pending', True), ('app', False)])

    def test_history_stays_visible_when_same_platform_revises_to_sell(self):
        self.record(76)
        with self.connection:
            self.connection.execute("UPDATE market_items SET signal='sell'")
        self.assertFalse(alerts.latest_alerts()[0]['is_current'])
        self.assertIsNone(alerts._claim(self.now))

    def test_latest_volume_conflict_reaches_existing_signal_and_alert(self):
        self.assertTrue(self.record(76))
        opposed = [{
            'version': None, 'windows': {
                '24h': {'volume': 30, 'median': 85},
                '7d': {'volume': 90, 'median': 90},
                '30d': {'volume': 180, 'median': 100},
            },
        }]
        with self.connection:
            self.connection.execute('INSERT INTO skinport_sales VALUES (?,?,?)', (ITEM, self.now, json.dumps(opposed)))
        board = scan.standings(self.run_id, 'buy')[0]
        self.assertEqual(board['volume_check']['blocked_side'], 'buy')
        self.assertFalse(alerts.latest_alerts()[0]['is_current'])

    def test_stattrak_legacy_queue_and_alert_are_ignored(self):
        dark_gun = f'StatTrak™ {ITEM}'
        dark_knife = '★ StatTrak™ Karambit | Fade (Factory New)'
        regular_knife = dark_knife.replace('StatTrak™ ', '')
        names = {name: name for name in (ITEM, dark_gun, dark_knife, regular_knife)}
        self.assertEqual(set(scan.wear_groups(names.items())), {ITEM.rsplit(' (', 1)[0], regular_knife.rsplit(' (', 1)[0]})

        row = dict(candidate('buy', 76), item=dark_knife, quote_at=self.now, population_at=self.now)
        with self.connection:
            self.connection.execute('UPDATE market_runs SET total=3 WHERE id=?', (self.run_id,))
            for name, done, review in ((ITEM, 0, 0), (dark_gun, 0, 0), (dark_knife, 1, 1)):
                self.connection.execute(
                    'INSERT INTO market_wear_queue VALUES (?,?,?,?,0,?,?)',
                    (self.run_id, name, name, json.dumps([[name, name, '崭新出厂']]), done, review),
                )
            self.connection.execute('INSERT INTO market_population VALUES (?,?,?)', (dark_knife, 25000, self.now))
            self.connection.execute(
                'INSERT INTO market_latest VALUES (?,?,?,?,0)', ('YOUPIN', dark_knife, self.run_id, dark_knife),
            )
            self.connection.execute(
                'INSERT INTO market_items VALUES (?,?,?,?,?,?,?,?,?,?)',
                (self.run_id, dark_knife, dark_knife, 'buy', self.now, 76, 0, 90, 0, '{}'),
            )
            self.assertFalse(alerts.record_buy_alert(self.connection, row, self.now))
            self.connection.execute(
                """INSERT INTO market_alerts(platform,item,label,score,quote_at,created_at,max_price,target,reason,state)
                   VALUES (?,?,?,?,?,?,?,?,?,'pending')""",
                ('YOUPIN', dark_knife, dark_knife, 76, self.now, self.now, '99.21', '103.79', '旧提醒'),
            )

        status = scan.progress('YOUPIN')
        self.assertEqual((status['total'], status['processed'], status['reviews'], status['fresh']), (1, 0, 0, 0))
        self.assertEqual(scan._pending_reviews(self.run_id, 5), [])
        self.assertIsNone(scan._pending_population(self.run_id))
        self.assertEqual(scan._reserve_batch(self.run_id, 'test-worker')[1], [ITEM])
        self.assertEqual(scan.standings(self.run_id, 'buy', include_old=True), [])
        self.assertEqual(alerts.latest_alerts(), [])
        self.assertIsNone(alerts._claim(self.now))
        with self.connection:
            self.connection.execute('UPDATE market_wear_queue SET done=1 WHERE item=?', (ITEM,))
        self.assertEqual(scan._reserve_batch(self.run_id, 'test-worker')[:2], (None, []))
        self.assertEqual(scan.progress('YOUPIN')['state'], 'done')
        self.assertEqual(self.connection.execute('SELECT COUNT(*) FROM market_alerts').fetchone()[0], 1)

    def test_recheck_retries_only_inside_original_quote_window(self):
        self.record(78)
        provider = Mock()
        alerts.deliver_next(self.now, api=provider, recheck=lambda _: None)
        self.assertEqual(alerts.latest_alerts()[0]['state'], 'pending')
        self.assertIsNone(alerts._claim(self.now + alerts.RECHECK_INTERVAL - 1))
        alerts.deliver_next(self.now + alerts.RECHECK_INTERVAL, api=provider, recheck=lambda _: None)
        alerts.deliver_next(self.now + alerts.ACTION_QUOTE_AGE + 1, api=provider, recheck=lambda _: True)
        self.assertEqual(alerts.latest_alerts()[0]['state'], 'expired')
        provider.post.assert_not_called()

    def test_another_scan_can_invalidate_signal_during_network_check(self):
        self.record(78)

        def recheck(_):
            with self.connection:
                self.connection.execute('UPDATE market_population SET copies=9999 WHERE item=?', (ITEM,))
            return True

        provider = Mock()
        alerts.deliver_next(self.now, api=provider, recheck=recheck)
        provider.post.assert_not_called()
        row = alerts.latest_alerts()[0]
        self.assertEqual(row['state'], 'changed')
        self.assertFalse(row['is_current'])

    def test_fresh_score_and_price_must_still_qualify(self):
        self.record(78)
        alert = alerts._claim(self.now)
        inspected = dict(candidate('buy', 74.9), quote_at=self.now, flags=[])
        for field in ('item', 'label', 'platform', 'fee', 'population', 'population_at'):
            inspected.pop(field)
        with patch.object(scan, 'inspect_item', return_value=inspected):
            self.assertFalse(scan._confirm_notification_quote('test-key', alert))
            self.assertEqual(scan.standings(self.run_id, 'buy')[0]['buy'], 74.9)
            self.assertFalse(alerts.latest_alerts()[0]['is_current'])
            inspected['buy'] = 76
            inspected['quote_at'] -= 1
            self.assertFalse(scan._confirm_notification_quote('test-key', alert))
            inspected['quote_at'] = self.now
            self.assertEqual(scan._confirm_notification_quote('test-key', alert)['score'], 76)
            inspected['metrics']['ask'] = 99.22
            self.assertFalse(scan._confirm_notification_quote('test-key', alert))
        with patch.object(scan, 'inspect_item', side_effect=MCPError('暂时无法连接', retryable=True)):
            self.assertIsNone(scan._confirm_notification_quote('test-key', alert))

    def test_older_candidate_disappears_as_soon_as_its_wear_loses_quotes(self):
        self.record(78)
        new_run = scan._new_round(self.connection, 'YOUPIN', .025, 'test-worker', self.now)
        later = 'AK-47 | Test Wear (Minimal Wear)'
        choices = [[ITEM, '测试饰品', '崭新出厂'], [later, '测试饰品', '略有磨损']]
        with self.connection:
            self.connection.execute(
                'INSERT INTO market_wear_queue(run_id,family,item,choices) VALUES (?,?,?,?)',
                (new_run, 'test-family', ITEM, json.dumps(choices)),
            )
        scan._commit_batch(new_run, 'test-worker', [(ITEM, {'signal': 'unpriced'})], [])
        self.assertEqual(scan.standings(new_run, 'buy'), [])
        self.assertFalse(alerts.latest_alerts()[0]['is_current'])
        self.assertEqual(self.connection.execute('SELECT COUNT(*) FROM market_items').fetchone()[0], 1)

import json
import os
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

from streamlit.testing.v1 import AppTest

import market_alerts as alerts
import market_scan as scan
from inventory import record_purchase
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
        return self.record_row(row)

    def record_row(self, row):
        when = row['quote_at']
        with self.connection:
            self.connection.execute(
                'INSERT OR REPLACE INTO market_items VALUES (?,?,?,?,?,?,?,?,?,?)',
                (self.run_id, ITEM, row['label'], 'buy', when, row['buy'], row['sell'], row['coverage'], 0,
                 json.dumps(row)),
            )
            return alerts.record_buy_alert(self.connection, row, max(self.now, when))

    def test_latest_ordinary_buy_sends_and_new_observations_respect_cooldown(self):
        self.assertTrue(self.record(63))
        self.assertTrue(self.record(67))
        self.assertFalse(self.record(67))
        reviewed = dict(candidate('buy', 66), quote_at=self.now)
        provider = Mock()
        provider.post.return_value.status_code = 200
        provider.post.return_value.json.return_value = {'code': 0}
        with patch.object(scan, 'inspect_item', return_value=reviewed):
            alerts.deliver_next(self.now, api=provider, recheck=lambda alert: scan._confirm_notification_quote('key', alert))
        self.assertTrue(self.record(68, self.now + 60))
        alerts.deliver_next(self.now + 60, api=provider, recheck=lambda _: True)
        provider.post.assert_called_once()
        self.assertIn('66.0 分', provider.post.call_args.kwargs['data']['title'])
        rows = alerts.latest_alerts()
        self.assertEqual([(row['state'], bool(row['is_current'])) for row in rows], [
            ('app', True), ('sent', False), ('app', False),
        ])

    def test_stabilization_trial_can_send_below_sixty(self):
        row = dict(candidate('buy', 48), buy_raw=48, buy_stage='early', quote_at=self.now, population_at=self.now)
        row['metrics']['ask'] = 97
        day = row['technical']['day']['chart']
        row['technical']['day']['chart'] = [*day[:-1], day[-1] | {'ma5': 93}]
        row['technical']['week'] = {
            'side': 'neutral',
            'chart': [{'l': 78, 'h': 100, 'c': 92}] * 3 + [{'l': 80, 'h': 99, 'c': 96, 'ma5': 93}],
        }
        row['long']['position'] = 35
        self.assertTrue(self.record_row(row))
        provider = Mock()
        provider.post.return_value.status_code = 200
        provider.post.return_value.json.return_value = {'code': 0}
        with patch.object(scan, 'inspect_item', return_value=row):
            alerts.deliver_next(self.now, api=provider, recheck=lambda alert: scan._confirm_notification_quote('key', alert))
        provider.post.assert_called_once()
        self.assertIn('48.0 分', provider.post.call_args.kwargs['data']['title'])
        self.assertEqual(alerts.latest_alerts()[0]['state'], 'sent')

    def test_overnight_buy_and_sell_are_visible_by_default_with_both_timestamps(self):
        buy_at = self.now - 8 * 3600
        sell_at = buy_at + 120
        buy = dict(candidate('buy', 76), quote_at=buy_at - 30, population_at=buy_at - 300)
        sell = dict(candidate('sell', 70), quote_at=sell_at - 20)
        sell['metrics']['net_bid'] = 93.60
        with self.connection:
            self.assertTrue(alerts.record_buy_alert(self.connection, buy, buy_at))
        with patch('inventory.time.time', return_value=buy_at - 600):
            record_purchase(ITEM, '隔夜测试饰品', 'YOUPIN', 1, delivery_mode='ready')
        self.assertTrue(alerts.notify_exit(sell, sell_at, push=False))
        self.assertFalse(alerts.notify_exit(sell, sell_at + 30, push=False))
        self.assertEqual([row['side'] for row in alerts.signal_history(since=self.now - 86400)], ['sell', 'buy'])
        self.assertEqual([row['side'] for row in alerts.signal_history(side='buy')], ['buy'])

        app = AppTest.from_string(
            "from dashboard_view import show_alerts\nshow_alerts({'YOUPIN': '悠悠有品'})"
        ).run()
        self.assertFalse(app.exception)
        self.assertEqual(app.radio(key='signal_direction').value, '全部信号')
        captions = ' '.join(caption.value for caption in app.caption)
        for stamp in (f'记录时间 {alerts.signal_time(buy_at)}', f'记录时间 {alerts.signal_time(sell_at)}',
                      f'报价时间 {alerts.signal_time(buy_at - 30)}', f'报价时间 {alerts.signal_time(sell_at - 20)}'):
            self.assertIn(stamp, captions)
        self.assertEqual(captions.count('历史信号'), 2)
        self.assertTrue(any('参考求购 ¥96.00' in block.value for block in app.markdown))

    def test_sell_observations_are_saved_during_push_cooldown(self):
        with patch('inventory.time.time', return_value=self.now - 60):
            record_purchase(ITEM, '出手测试饰品', 'YOUPIN', 2, delivery_mode='ready')
        first = dict(candidate('sell', 70), quote_at=self.now - 30)
        first['metrics']['net_bid'] = 93.60
        provider = Mock()
        provider.post.return_value.status_code = 200
        provider.post.return_value.json.return_value = {'code': 0}
        self.assertTrue(alerts.notify_exit(first, self.now - 20, push=False))
        self.assertTrue(alerts.notify_exit(first, self.now, api=provider))
        self.assertTrue(alerts.notify_exit(dict(first, quote_at=self.now + 30), self.now + 60, api=provider))
        provider.post.assert_called_once()
        rows = alerts.signal_history(side='sell')
        self.assertEqual([(r['created_at'], r['state']) for r in rows],
                         [(self.now + 60, 'app'), (self.now - 20, 'sent')])

    def test_regular_market_review_can_notify_a_currently_held_exact_item(self):
        with patch('inventory.time.time', return_value=self.now - 60):
            record_purchase(ITEM, '出手测试饰品', 'YOUPIN', 2, delivery_mode='ready')
        row = dict(candidate('sell', 70), quote_at=self.now, flags=[])
        row['metrics']['net_bid'] = 93.6
        with self.connection:
            self.connection.execute(
                'INSERT INTO market_items VALUES (?,?,?,?,?,?,?,?,?,?)',
                (self.run_id, ITEM, row['label'], 'wait', self.now, row['buy'], 0, row['coverage'], 0, '{}'),
            )
        with patch('market_alerts.send_wechat', return_value='sent') as send:
            scan._commit_review(self.run_id, 'test-worker', ITEM, row)
        send.assert_called_once()
        self.assertEqual([(r['item'], r['quantity'], r['state']) for r in alerts.signal_history(side='sell')],
                         [(ITEM, 2, 'sent')])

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
        inspected = dict(candidate('buy', 59.9), quote_at=self.now, flags=[])
        for field in ('item', 'label', 'platform', 'fee', 'population', 'population_at'):
            inspected.pop(field)
        with patch.object(scan, 'inspect_item', return_value=inspected):
            self.assertFalse(scan._confirm_notification_quote('test-key', alert))
            self.assertEqual(scan.standings(self.run_id, 'buy')[0]['buy'], 59.9)
            self.assertFalse(alerts.latest_alerts()[0]['is_current'])
            inspected['buy'] = 62
            inspected['quote_at'] -= 1
            self.assertFalse(scan._confirm_notification_quote('test-key', alert))
            inspected['quote_at'] = self.now
            self.assertEqual(scan._confirm_notification_quote('test-key', alert)['score'], 62)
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

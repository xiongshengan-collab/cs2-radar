import os
import tempfile
import time
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, patch

from inventory import held_quantity, record_exit, record_purchase
from market_alerts import latest_exit_alerts, notify_exit
from public_inventory import InventoryError
from steam_watch import PURCHASE_INTERVAL, configure_profile, monitored_positions, next_position, steam_snapshot, sync_steam
from trade_availability import delivery_status
from test_trade_workflow import ITEM, candidate

ID = '76561198012345678'


class SteamWatchTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {
            'RADAR_DB': str(Path(directory) / 'radar.sqlite3'), 'RADAR_STEAM_PROFILE': '',
            'SERVERCHAN_SENDKEY': 'SCTForInventoryTest99',
        }))
        self.enterContext(patch('steam_watch.default_profile', return_value=''))
        self.now = int(time.time())

    def snapshot(self, counts, *, delivery=None):
        return {'counts': counts, 'read_at': self.now, 'complete': False, 'warning': '', 'delivery': delivery or {}}

    def test_verified_steam_snapshot_tracks_exact_wear_and_pauses_after_read_failure(self):
        configure_profile(ID)
        dark = f'StatTrak™ {ITEM}'
        with patch('steam_watch.read_inventory', return_value=self.snapshot({ITEM: 3, dark: 6})):
            self.assertTrue(sync_steam(force=True, now=self.now))
        self.assertEqual(steam_snapshot()['counts'][dark], 6)
        self.assertEqual(set(monitored_positions(self.now)), {ITEM})
        self.assertEqual(next_position('YOUPIN', self.now), ITEM)
        self.assertIsNone(next_position('YOUPIN', self.now + 20))
        with patch('steam_watch.read_inventory', side_effect=InventoryError('库存现在不可读')):
            self.assertFalse(sync_steam(force=True, now=self.now + 31))
        self.assertEqual(monitored_positions(self.now + 31), {})
        self.assertEqual(steam_snapshot()['counts'][ITEM], 3)

    def test_confirmed_exit_only_notifies_a_current_holding_and_deduplicates(self):
        configure_profile(ID)
        with patch('steam_watch.read_inventory', return_value=self.snapshot({ITEM: 2}, delivery={ITEM: {'trade_ready': 2}})):
            sync_steam(force=True, now=self.now)
        row = dict(candidate('sell', 72), quote_at=self.now)
        row['metrics']['net_bid'] = 93.6
        service = Mock()
        service.post.return_value.status_code = 200
        service.post.return_value.json.return_value = {'code': 0}
        self.assertFalse(notify_exit(dict(row, item='Other Item'), self.now, api=service))
        self.assertTrue(notify_exit(row, self.now, api=service))
        self.assertFalse(notify_exit(row, self.now, api=service))
        service.post.assert_called_once()
        payload = service.post.call_args.kwargs['data']
        self.assertIn('核对持有 2 件', payload['desp'])
        self.assertIn('¥93.60', payload['desp'])
        self.assertEqual(latest_exit_alerts()[0]['state'], 'sent')

    def test_import_does_not_change_manual_purchase_records(self):
        record_purchase(ITEM, ITEM, 'YOUPIN', 1, Decimal('98.00'))
        self.assertEqual(monitored_positions(self.now)[ITEM]['quantity'], 1)
        configure_profile(ID)
        with patch('steam_watch.read_inventory', return_value=self.snapshot({ITEM: 2})):
            sync_steam(force=True, now=self.now)
        self.assertEqual(monitored_positions(self.now)[ITEM]['quantity'], 2)
        self.assertEqual(monitored_positions(self.now)[ITEM]['registered_quantity'], 1)
        self.assertEqual(held_quantity(ITEM), 1)

    def test_registered_buys_keep_their_priority_and_are_not_added_to_steam_counts(self):
        regular = 'AUG | Steam Only (Factory New)'
        tracked = 'USP-S | Registered (Minimal Wear)'
        with patch('inventory.time.time', return_value=self.now):
            record_purchase(tracked, '登记饰品', 'YOUPIN', 4)
        configure_profile(ID)
        with patch('steam_watch.read_inventory', return_value=self.snapshot({regular: 3, tracked: 2})):
            sync_steam(force=True, now=self.now)
        position = monitored_positions(self.now)[tracked]
        self.assertEqual((position['quantity'], position['steam_quantity'], position['registered_quantity']), (4, 2, 4))
        self.assertEqual(next_position('YOUPIN', self.now), tracked)
        self.assertEqual(next_position('YOUPIN', self.now + 30), regular)
        self.assertIsNone(next_position('YOUPIN', self.now + PURCHASE_INTERVAL - 1))
        self.assertEqual(next_position('YOUPIN', self.now + PURCHASE_INTERVAL), tracked)

    def test_pending_or_unavailable_steam_keeps_only_registered_positions_for_notifications(self):
        configure_profile(ID)
        tracked = ITEM
        regular = 'AUG | Steam Only (Factory New)'
        with patch('inventory.time.time', return_value=self.now - 60):
            record_purchase(tracked, '登记饰品', 'YOUPIN', 1, delivery_mode='ready')
        with patch('steam_watch.read_inventory', return_value=self.snapshot({regular: 3})):
            sync_steam(force=True, now=self.now)
        with patch('steam_watch.read_inventory', side_effect=InventoryError('库存现在不可读')):
            self.assertFalse(sync_steam(force=True, now=self.now + 31))
        self.assertEqual(set(monitored_positions(self.now + 31)), {tracked})
        row = dict(candidate('sell', 72), quote_at=self.now + 31)
        row['metrics']['net_bid'] = 93.6
        service = Mock()
        service.post.return_value.status_code = 200
        service.post.return_value.json.return_value = {'code': 0}
        self.assertFalse(notify_exit(dict(row, item=regular), self.now + 31, api=service))
        self.assertTrue(notify_exit(row, self.now + 31, api=service))
        self.assertIn('重点跟踪', service.post.call_args.kwargs['data']['desp'])
        record_exit(tracked, 1)
        self.assertFalse(notify_exit(dict(row, quote_at=self.now + 50000), self.now + 50000, api=service))
        service.post.assert_called_once()

    def test_steam_unlock_status_refreshes_and_requeues_before_the_normal_interval(self):
        configure_profile(ID)
        locked = {ITEM: {'trade_blocked': 2, 'trade_unlock_at': self.now + 30, 'market_ready': 2}}
        with patch('steam_watch.read_inventory', return_value=self.snapshot({ITEM: 2}, delivery=locked)):
            self.assertTrue(sync_steam(force=True, now=self.now))
        position = monitored_positions(self.now)[ITEM]
        self.assertEqual(delivery_status(position, 'YOUPIN', self.now)['unlock_at'], self.now + 30)
        self.assertEqual(delivery_status(position, 'STEAM', self.now)['available'], 2)
        self.assertEqual(next_position('YOUPIN', self.now), ITEM)
        self.assertIsNone(next_position('YOUPIN', self.now + 20))
        self.assertEqual(delivery_status(position, 'YOUPIN', self.now + 31)['available'], 0)
        unlocked = self.snapshot({ITEM: 2}, delivery={ITEM: {'trade_ready': 2, 'market_ready': 2}})
        unlocked['read_at'] = self.now + 31
        with patch('steam_watch.read_inventory', return_value=unlocked):
            self.assertTrue(sync_steam(force=True, now=self.now + 31))
        self.assertEqual(next_position('YOUPIN', self.now + 31), ITEM)
        self.assertEqual(delivery_status(monitored_positions(self.now + 31)[ITEM], 'YOUPIN', self.now + 31)['available'], 2)

    def test_locked_signal_is_recorded_and_actionable_push_waits_for_post_unlock_quote(self):
        unlock_at = self.now + 120
        with patch('inventory.time.time', return_value=self.now):
            record_purchase(ITEM, '登记饰品', 'YOUPIN', 2, delivery_mode='steam', delivery_at=unlock_at)
        row = dict(candidate('sell', 68), quote_at=self.now)
        row['metrics']['net_bid'] = 93.6
        service = Mock()
        service.post.return_value.status_code = 200
        service.post.return_value.json.return_value = {'code': 0}
        self.assertTrue(notify_exit(row, self.now, api=service))
        self.assertFalse(notify_exit(row, self.now + 10, api=service))
        self.assertTrue(notify_exit(row, unlock_at, api=service))
        service.post.assert_not_called()
        self.assertEqual(next_position('YOUPIN', self.now), ITEM)
        self.assertEqual(next_position('YOUPIN', unlock_at), ITEM)
        self.assertTrue(notify_exit(dict(row, quote_at=unlock_at + 1), unlock_at + 1, api=service))
        service.post.assert_called_once()
        self.assertIn('当前可交付 2 件', service.post.call_args.kwargs['data']['desp'])
        self.assertEqual([r['state'] for r in latest_exit_alerts()], ['sent', 'refresh', 'locked'])

import os
import tempfile
import time
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, patch

from inventory import held_quantity, record_purchase
from market_alerts import latest_exit_alerts, notify_exit
from public_inventory import InventoryError
from steam_watch import configure_profile, monitored_positions, next_position, steam_snapshot, sync_steam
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

    def snapshot(self, counts):
        return {'counts': counts, 'read_at': self.now, 'complete': False, 'warning': ''}

    def test_verified_steam_snapshot_tracks_exact_wear_and_pauses_after_read_failure(self):
        configure_profile(ID)
        dark = f'StatTrak™ {ITEM}'
        with patch('steam_watch.read_inventory', return_value=self.snapshot({ITEM: 3, dark: 6})):
            self.assertTrue(sync_steam(force=True, now=self.now))
        self.assertEqual(steam_snapshot()['counts'][dark], 6)
        self.assertEqual(set(monitored_positions(self.now)), {ITEM})
        self.assertEqual(next_position('YOUPIN', self.now)[0::2], (ITEM, 3))
        self.assertIsNone(next_position('YOUPIN', self.now + 20))
        with patch('steam_watch.read_inventory', side_effect=InventoryError('库存现在不可读')):
            self.assertFalse(sync_steam(force=True, now=self.now + 31))
        self.assertEqual(monitored_positions(self.now + 31), {})
        self.assertEqual(steam_snapshot()['counts'][ITEM], 3)

    def test_confirmed_exit_only_notifies_a_current_holding_and_deduplicates(self):
        configure_profile(ID)
        with patch('steam_watch.read_inventory', return_value=self.snapshot({ITEM: 2})):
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
        self.assertEqual(monitored_positions(self.now)[ITEM][1], 1)
        configure_profile(ID)
        with patch('steam_watch.read_inventory', return_value=self.snapshot({ITEM: 2})):
            sync_steam(force=True, now=self.now)
        self.assertEqual(monitored_positions(self.now)[ITEM][1], 2)
        self.assertEqual(held_quantity(ITEM), 1)

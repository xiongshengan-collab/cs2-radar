import json
import os
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from streamlit.testing.v1 import AppTest

from inventory import record_purchase
from market_scan import _connect, _new_round, current_sell_signals, position_results, save_position_review
from market_signals import ACTION_QUOTE_AGE
from steam_watch import configure_profile, sync_steam
from test_trade_workflow import ITEM, candidate


class InventorySignalTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {'RADAR_DB': str(Path(directory) / 'radar.sqlite3')}))
        self.enterContext(patch('steam_watch.default_profile', return_value=''))
        self.now = int(time.time())

    def result(self, signal='sell', *, age=0, score=68):
        result = dict(candidate('sell', score), signal=signal, quote_at=self.now - age)
        result['metrics']['net_bid'] = 93.6
        result['long'] = {'trend': '偏弱', 'score': 30, 'evidence': '周线回落'}
        return result

    def test_newer_or_same_quote_exact_review_removes_old_badge(self):
        bulk = self.result(age=10)
        with closing(_connect()) as connection, connection:
            run = _new_round(connection, 'YOUPIN', bulk['fee'], 'test', self.now)
            connection.execute('INSERT INTO market_latest VALUES (?,?,?,?,?)', ('YOUPIN', ITEM, run, ITEM, 0))
            connection.execute(
                'INSERT INTO market_items VALUES (?,?,?,?,?,?,?,?,?,?)',
                (run, ITEM, bulk['label'], 'sell', bulk['quote_at'], bulk['buy'], bulk['sell'], bulk['coverage'], 0,
                 json.dumps(bulk)),
            )
        self.assertIn(ITEM, current_sell_signals(position_results([ITEM]), self.now))
        save_position_review('YOUPIN', ITEM, .025, self.result('wait', age=10))
        self.assertEqual(current_sell_signals(position_results([ITEM]), self.now), {})
        save_position_review('YOUPIN', ITEM, .025, self.result(age=11))
        self.assertEqual(position_results([ITEM])[(ITEM, 'YOUPIN')]['signal'], 'wait')

    def test_inventory_marks_and_prioritizes_only_a_fresh_held_sell_signal(self):
        stale = 'AWP | Test Wear (Minimal Wear)'
        unowned = 'Glock-18 | Test Wear (Factory New)'
        configure_profile('76561198012345678')
        snapshot = {'counts': {stale: 4, ITEM: 2}, 'read_at': self.now, 'complete': True, 'warning': '',
                    'delivery': {ITEM: {'trade_ready': 2}, stale: {'trade_ready': 4}}}
        with patch('steam_watch.read_inventory', return_value=snapshot):
            self.assertTrue(sync_steam(force=True, now=self.now))
        record_purchase(ITEM, ITEM, 'YOUPIN', 1)
        save_position_review('YOUPIN', ITEM, .025, self.result())
        save_position_review('YOUPIN', stale, .025, self.result(age=ACTION_QUOTE_AGE + 30))
        save_position_review('YOUPIN', unowned, .025, self.result())

        app = AppTest.from_file(str(Path(__file__).resolve().parents[1] / 'app.py'))
        app.secrets['APP_PASSWORD'] = 'test-app'
        app.secrets['STEAMDT_API_KEY'] = 'test-api'
        app.query_params['view'] = 'inventory'
        app.session_state['authenticated'] = True
        app.run()
        self.assertFalse(app.exception)
        self.assertIn('1 款持仓有有效出手信号', app.warning[0].value)
        self.assertEqual(app.dataframe[0].value['持有件数'].tolist(), [2])
        steam_rows = app.dataframe[1].value
        self.assertEqual(steam_rows['Steam 市场名'].tolist(), [ITEM, stale])
        self.assertTrue(steam_rows['出手状态'].iloc[0].startswith('⚠ 出手信号'))
        self.assertEqual(steam_rows['出手状态'].iloc[1], '等待有效报价')
        self.assertTrue(app.dataframe[2].value['出手状态'].iloc[0].startswith('⚠ 出手信号'))

        next(button for button in app.button if button.label == '取消出手追踪（自用）').click().run()
        self.assertFalse(app.exception)
        self.assertFalse(any('有有效出手信号' in warning.value for warning in app.warning))
        self.assertEqual(app.dataframe[0].value['出手状态'].iloc[0], '自用 · 出手追踪已取消')
        self.assertEqual(app.dataframe[0].value['Steam 已核实件数'].iloc[0], 2)
        next(button for button in app.button if button.label == '恢复出手追踪').click().run()
        self.assertFalse(app.exception)
        self.assertIn('1 款持仓有有效出手信号', app.warning[0].value)

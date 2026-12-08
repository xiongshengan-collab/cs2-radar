import time
import unittest
from copy import deepcopy
from unittest.mock import patch

from streamlit.testing.v1 import AppTest

from market_signals import ACTION_QUOTE_AGE
from market_view import _active_candidates, _inspection_matches
from test_trade_workflow import ITEM, candidate


class MarketViewTests(unittest.TestCase):
    def test_manual_review_is_limited_to_its_snapshot_and_market(self):
        base = {'quote_at': 900, 'buy': 63, 'sell': 5, 'metrics': {'ask': 98}}
        identity = ('YOUPIN', 3, 'Example (Factory New)')
        cached = {'identity': identity, 'original': deepcopy(base), 'checked': 1000}
        self.assertTrue(_inspection_matches(cached, identity, base, 1000))
        self.assertFalse(_inspection_matches(cached, ('BUFF', *identity[1:]), base, 1000))
        self.assertFalse(_inspection_matches(cached, identity, base, 1001 + ACTION_QUOTE_AGE))
        base['metrics']['ask'] = 99
        self.assertFalse(_inspection_matches(cached, identity, base, 1000))

    def test_candidate_counts_exclude_rejected_plans(self):
        rows = [{'item': 'price moved'}, {'item': 'order book confirmed'}]
        with patch('market_view.standings', return_value=rows), patch(
            'market_view.trade_plan', side_effect=[{'steps': []}, {'steps': ['分批出手']}],
        ):
            actionable, capped = _active_candidates(1, 'sell', 1000)
        self.assertEqual(actionable, rows[1:])
        self.assertFalse(capped)

    def test_unstarted_scan_has_a_start_action_and_no_direction_counts(self):
        app = AppTest.from_string(
            "from market_view import show_market_scan\n"
            "show_market_scan('test', {'YOUPIN': '悠悠有品'})"
        )
        with patch('market_view.progress', return_value=None), patch('market_view.start_scan') as start:
            app.run()
        self.assertFalse(app.exception)
        self.assertFalse(app.radio)
        self.assertTrue(any(button.label == '开始持续扫描' for button in app.button))
        start.assert_not_called()

    def test_empty_buy_home_still_opens_a_current_decision(self):
        now = int(time.time())
        run = {'id': 1, 'platform': 'YOUPIN', 'state': 'running', 'fee': .025,
               'note': '', 'last_quote': now, 'fresh': 1, 'reviews': 0}
        row = {
            'item': 'Example (Factory New)', 'label': '测试饰品（崭新出厂）', 'signal': 'wait',
            'quote_at': now, 'round_id': 1, 'fee': .025, 'buy_setup': True,
            'buy': 36, 'sell': 3, 'coverage': 70, 'population': 20000, 'population_at': now,
            'wear_attempts': 1, 'reason': '等待周线确认。', 'metrics': {'ask': 8, 'buy_ceiling': 8.5},
            'buy_volume_points': {'day': 2, 'week': -2},
            'rules': [
                {'name': '日线', 'weight': 25, 'side': 'buy', 'points': 12, 'evidence': '日线偏强。'},
                {'name': '周线', 'weight': 25, 'side': 'neutral', 'points': 0, 'evidence': '周线方向待确认。'},
            ],
        }
        app = AppTest.from_string(
            "from market_view import show_market_scan\n"
            "show_market_scan('test', {'YOUPIN': '悠悠有品'})"
        )
        rows = {'buy': [], 'sell': [], 'watch': [row], 'all': [row]}
        with (patch('market_view.progress', return_value=run),
              patch('market_view.standings', side_effect=lambda run_id, signal, **kwargs: rows[signal]),
              patch('market_view._collect_details'), patch('market_view.monitored_positions', return_value={}),
              patch('market_view.show_volume', return_value=None), patch('market_view.purchase_form')):
            app.run()
            self.assertFalse(app.exception)
            self.assertIn('综合判断', [heading.value for heading in app.subheader])
            self.assertFalse(any('龙头跟随' in option for option in app.radio(key='market_board').options))
            self.assertTrue(any('没有通过买入条件' in message.value for message in app.info))
            next(button for button in app.button if button.label == '查看综合判断').click().run()
            self.assertFalse(app.exception)
            self.assertTrue(any('综合判断 · 折价观察' in block.value for block in app.markdown))
            breakdown = next(table.value for table in app.dataframe if '成交佐证调整' in table.value)
            self.assertEqual(breakdown.set_index('规则')['成交佐证调整'].to_dict(), {'日线': 2, '周线': -2})

    def test_sell_board_uses_exact_owned_reviews_and_prioritizes_registered_buys(self):
        now = int(time.time())
        steam = 'USP-S | Steam Only (Minimal Wear)'
        run = {'id': 1, 'platform': 'YOUPIN', 'state': 'running', 'fee': .025, 'note': '',
               'last_quote': now, 'fresh': 3, 'reviews': 0}
        positions = {
            ITEM: {'label': '登记买入饰品', 'quantity': 2, 'quantity_costed': 0, 'registered_quantity': 2,
                   'available_quantity': 2},
            steam: {'label': 'Steam 库存饰品', 'quantity': 3, 'quantity_costed': 0, 'registered_quantity': 0,
                    'steam_delivery': {'trade_ready': 3}},
        }
        results = {
            (ITEM, 'YOUPIN'): dict(candidate('sell', 55), quote_at=now, population=None),
            (steam, 'YOUPIN'): dict(candidate('sell', 77), quote_at=now),
        }
        app = AppTest.from_string(
            "from market_view import show_market_scan\n"
            "show_market_scan('test', {'YOUPIN': '悠悠有品'})"
        )
        with (patch('market_view.progress', return_value=run), patch('market_view._collect_details'),
              patch('market_view.monitored_positions', return_value=positions),
              patch('market_view.position_results', return_value=results) as reviews,
              patch('market_view.standings', return_value=[]) as market,
              patch('market_view._reason_card') as detail):
            app.run()
            app.radio(key='market_board').set_value('出手候选').run()
            self.assertFalse(app.exception)
            buttons = [button for button in app.button if button.label == '查看综合判断']
            self.assertEqual(len(buttons), 2)
            self.assertTrue(buttons[0].key.endswith(ITEM))
            self.assertTrue(buttons[1].key.endswith(steam))
            buttons[0].click().run()
            self.assertFalse(app.exception)
            self.assertIsNone(detail.call_args.args[0]['population'])
            self.assertEqual(detail.call_args.args[3], positions[ITEM])
            reviews.assert_called_with(positions)
            self.assertNotIn('sell', {call.args[1] for call in market.call_args_list})
            positions[ITEM]['exit_tracking'] = False
            next(button for button in app.button if button.label == '返回榜单').click().run()
            self.assertFalse(app.exception)
            buttons = [button for button in app.button if button.label == '查看综合判断']
            self.assertEqual(len(buttons), 1)
            self.assertTrue(buttons[0].key.endswith(steam))

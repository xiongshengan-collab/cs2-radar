import time
import unittest
from decimal import Decimal

import pandas as pd
from streamlit.testing.v1 import AppTest

from market_signals import assess
from radar_core import quotes
from trade_plan import trade_plan


def decision(side, score):
    now = int(time.time())
    chart = [{'l': 88, 'h': 102, 'c': 99}] * 11
    return {
        'signal': side, 'buy': score if side == 'buy' else 0, 'sell': score if side == 'sell' else 0,
        'coverage': 70, 'quote_at': now, 'fee': .025, 'population': 20_000, 'population_at': now,
        'long': {'score': 64}, 'technical': {key: {'side': side, 'chart': chart} for key in ('day', 'week')},
        'metrics': {'ask': 100, 'bid': 98, 'buy_ceiling': 102, 'net_gap': 4.45, 'supply': 25, 'demand': 5},
    }


class DecisionQualityTests(unittest.TestCase):
    def test_zero_budget_is_distinct_from_preview_through_ui(self):
        row = decision('buy', 60)
        app = AppTest.from_string(
            'from trade_plan_view import show_trade_plan\n'
            f'show_trade_plan({row!r}, None, "budget_test")'
        )
        app.run()
        self.assertFalse(app.exception)
        self.assertIsNone(app.number_input[0].value)
        self.assertTrue(any('预算至少 ¥400.00 可试 1 件' in block.value for block in app.markdown))
        app.number_input[0].set_value(0.).run()
        self.assertFalse(app.exception)
        self.assertTrue(any('暂买 0 件' in block.value for block in app.markdown))

    def test_budget_preview_matches_allocated_capital_and_net_proceeds(self):
        row = decision('buy', 75)
        plan = trade_plan(row, row['quote_at'])
        self.assertIn('预算至少 ¥250.00', plan['summary'])
        self.assertEqual(trade_plan(row, row['quote_at'], budget=249.99)['quantity'], 0)
        self.assertEqual(trade_plan(row, row['quote_at'], budget=250)['quantity'], 1)
        self.assertEqual(plan['net_bid'], Decimal('95.55'))
        self.assertEqual(plan['exit_gap'], Decimal('4.45'))
        self.assertIn('最高价 ¥102.00', plan['steps'][2])

    def test_exit_quantity_respects_whole_book_and_crossed_quotes_block(self):
        row = decision('sell', 70)
        plan = trade_plan(row, row['quote_at'], holding=333, sellable=150)
        self.assertEqual(plan['quantity'], 5)
        self.assertIn('按持仓比例原为 100 件', plan['steps'][0])
        for side in ('buy', 'sell'):
            with self.subTest(side=side):
                row = decision(side, 75)
                row['metrics']['bid'] = 101
                plan = trade_plan(row, row['quote_at'], holding=50, sellable=10)
                self.assertFalse(plan['ready'])
                self.assertEqual(plan['steps'], [])

    def test_zero_historical_base_does_not_increase_coverage(self):
        now = 1_800_000_000
        book = quotes([{'platform': 'YOUPIN', 'updateTime': now, 'sellPrice': 100, 'sellCount': 10,
                        'biddingPrice': 98, 'biddingCount': 12}], now=now)
        previous = pd.DataFrame([{'t': now - 3600, 'price': 100, 'supply': 0, 'near_demand': 0}])
        checked = assess(book, 'YOUPIN', previous, .025)
        rules = {entry['name']: entry for entry in checked['rules']}
        self.assertEqual((rules['在售量变化']['side'], rules['求购量变化']['side']), ('missing', 'missing'))
        self.assertEqual(checked['coverage'], 18)
        self.assertEqual(checked['flow']['1']['demand'], 12)
        self.assertNotIn('demand_pct', checked['flow']['1'])

        older = pd.DataFrame([{'t': now - 86400, 'price': 100, 'supply': 30, 'near_demand': 6}])
        checked = assess(book, 'YOUPIN', pd.concat([older, previous]), .025)
        rules = {entry['name']: entry for entry in checked['rules']}
        self.assertEqual((rules['在售量变化']['side'], rules['求购量变化']['side']), ('buy', 'buy'))
        self.assertIn('24.0 小时', rules['求购量变化']['evidence'])

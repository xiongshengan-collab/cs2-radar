import time
import unittest
from decimal import Decimal

import pandas as pd
from streamlit.testing.v1 import AppTest

from market_signals import assess
from radar_core import quotes
from trade_availability import TRADE_PROTECTION_SECONDS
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
    def test_wait_card_combines_the_blocking_pattern_with_price_volume_and_orders(self):
        row = decision('buy', 65)
        row.update(
            signal='wait', candidate='buy', reason='确认反向收盘，等待价格重新确认。',
            flags=['报价波动较大，核对当前挂单。'],
            behavior_block={'side': 'buy', 'label': '日线疑似诱多'},
            patterns=[{'kind': 'bull_trap', 'period': 'day', 'label': '疑似诱多', 'confidence': 'confirmed'}],
            rules=[{'side': 'buy', 'behavior_points': -1}],
            flow={'24': {'elapsed_hours': 24, 'supply_pct': 25}},
            volume_check={'periods': {'day': {
                'status': 'conflict', 'sales': {'label': '放量下跌', 'volume': 25, 'multiple': 2},
            }}},
        )
        app = AppTest.from_string(
            'from trade_plan_view import show_trade_plan\n'
            f'show_trade_plan({row!r}, None, "combined_test")'
        ).run()
        self.assertFalse(app.exception)
        self.assertEqual(app.markdown[0].value, '#### 综合判断 · 继续观察')
        self.assertFalse(app.expander)
        rendered = ' '.join(block.value for block in app.markdown)
        for expected in ('放量下跌', '周线偏强', '长线 64.0/100', '日线疑似诱多', '-1.0 分',
                         '近价求购 5 件', '在售 +25.0%', '报价波动较大'):
            self.assertIn(expected, rendered)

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
        self.assertEqual(plan['estimated_unlock_at'], row['quote_at'] + TRADE_PROTECTION_SECONDS)

    def test_sell_card_shows_locked_risk_and_limits_mixed_stock_to_deliverable_units(self):
        row = decision('sell', 70)
        for free in (0, 3):
            position = {'quantity': 8, 'quantity_costed': 0, 'available_quantity': free,
                        'locked_quantity': 8 - free, 'next_unlock_at': row['quote_at'] + TRADE_PROTECTION_SECONDS}
            app = AppTest.from_string(
                'from trade_plan_view import show_trade_plan\n'
                f'show_trade_plan({row!r}, {position!r}, "delivery_test", platform="YOUPIN")'
            ).run()
            self.assertFalse(app.exception)
            self.assertTrue(any('最早预计解锁' in block.value for block in app.caption))
            if free:
                self.assertEqual((app.number_input[0].max, app.number_input[0].value), (3, 3))
                self.assertTrue(any('首批最多 2 件' in block.value for block in app.markdown))
            else:
                self.assertFalse(app.number_input)
                self.assertTrue(any('锁仓风险' in block.value for block in app.markdown))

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

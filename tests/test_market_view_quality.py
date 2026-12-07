import unittest
from copy import deepcopy
from unittest.mock import patch

from streamlit.testing.v1 import AppTest

from market_signals import ACTION_QUOTE_AGE
from market_view import _active_candidates, _inspection_matches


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

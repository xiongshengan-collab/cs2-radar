import unittest

from candle_patterns import additional_patterns
from market_signals import _pattern_adjustment


def bar(close, *, opening=None, high=None, low=None):
    return {'o': close if opening is None else opening, 'c': close,
            'h': close + 1 if high is None else high, 'l': close - 1 if low is None else low}


def mirror(chart):
    return [{'o': 250 - c['o'], 'c': 250 - c['c'], 'h': 250 - c['l'], 'l': 250 - c['h']} for c in chart]


def by_kind(chart):
    return {p['kind']: p for p in additional_patterns(chart, 'day', '日线')}


class CandlePatternTests(unittest.TestCase):
    def test_engulfing_needs_body_and_prior_price_context(self):
        prior = [bar(x) for x in (107, 104, 101, 98)]
        pair = [bar(92, opening=96, high=98, low=90), bar(98, opening=91, high=100, low=90)]
        self.assertEqual(by_kind(prior + pair)['bullish_engulfing']['confidence'], 'formation')
        self.assertEqual(by_kind(prior + pair + [bar(99)])['bullish_engulfing']['confidence'], 'confirmed')
        self.assertIn('bearish_engulfing', by_kind(mirror(prior + pair)))
        self.assertNotIn('bullish_engulfing', by_kind(prior[::-1] + pair))
        self.assertNotIn('bullish_engulfing', by_kind(prior + [pair[0], bar(97, opening=93, high=100, low=89)]))

    def test_inside_bar_waits_for_close_and_distinguishes_failed_breakout(self):
        pair = [bar(100, high=104, low=95), bar(100, high=102, low=97)]
        self.assertEqual(by_kind(pair)['inside_setup']['confidence'], 'pending')
        wick = bar(103, high=108, low=98)
        self.assertEqual(by_kind(pair + [wick])['inside_failed']['confidence'], 'failed')
        breakout = bar(105, high=106, low=99)
        self.assertEqual(by_kind(pair + [breakout])['inside_breakout']['confidence'], 'range_exit')
        self.assertIn('inside_failed', by_kind(pair + [breakout, bar(102)]))
        self.assertIn('inside_breakdown', by_kind(mirror(pair + [breakout])))

    def test_double_turn_requires_confirmed_pivots_and_neckline_close(self):
        closes = (116, 113, 108, 104, 100, 96, 99, 105, 109, 112, 110, 106, 102, 98, 99, 104, 108, 109)
        chart = [bar(x) for x in closes]
        self.assertEqual(by_kind(chart)['double_bottom_setup']['confidence'], 'pending')
        self.assertIn('double_bottom_setup', by_kind(chart + [bar(112, high=115)]))
        broken = chart + [bar(113.8)]
        self.assertEqual(by_kind(broken)['double_bottom']['confidence'], 'neckline')
        self.assertEqual(by_kind(mirror(broken))['double_top']['confidence'], 'neckline')
        self.assertNotIn('double_bottom', by_kind(chart + [bar(111, low=94)]))

    def test_related_patterns_do_not_stack_or_overrule_conflicting_patterns(self):
        morning = {'kind': 'morning_star', 'label': '启明星'}
        engulfing = {'kind': 'bullish_engulfing', 'label': '看涨吞没'}
        contrary = {'kind': 'double_top', 'label': '双顶'}
        self.assertEqual(_pattern_adjustment([morning, engulfing], 'buy')[0], 1)
        self.assertEqual(_pattern_adjustment([morning, engulfing], 'sell')[0], -1)
        self.assertEqual(_pattern_adjustment([morning, engulfing, contrary], 'buy')[0], 0)

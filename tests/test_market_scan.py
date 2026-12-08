import json
import os
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

import httpx
import pandas as pd

import market_alerts as alerts
import market_scan as scan
from market_entry import LOW_ENTRY_STAGE
from market_signals import (
    BUY_SCORE_MIN, EARLY_BUY_MIN, WEIGHTS, assess, behavior_note, candle_wicks, confirm, market_patterns, reclassify_risk,
    trend, with_market_score,
)
from market_volume import volume_check
from radar_core import candles, quotes, save, write_snapshots
from steam_mcp import MCPError
from trade_plan import trade_plan

NOW = pd.Timestamp('2026-12-07 16:00:00', tz='Asia/Shanghai').timestamp()


def quote(platform, ask, supply, demand, bid):
    return {
        'platform': platform, 'sellPrice': ask, 'sellCount': supply,
        'biddingPrice': bid, 'biddingCount': demand, 'updateTime': int(NOW),
    }


def book(ask=95, demand=30, bid=93):
    return [
        quote('YOUPIN', ask, 20, demand, bid),
        quote('BUFF', 100, 20, 18, 97),
        quote('C5', 100, 18, 19, 97),
    ]


def technical_points(days, rising, end):
    return candles({'points': [
        {'timestamp': int((end - pd.Timedelta(days=days * (31 - i))).timestamp()),
         'open': price, 'close': price, 'high': price + 1, 'low': price - 1}
        for i, price in enumerate(100 + (i if rising else -i) for i in range(32))
    ]})


def borderline_early_trial(demand=6):
    result = assess(quotes(book(ask=88, demand=demand, bid=87), now=NOW), 'YOUPIN', pd.DataFrame(), .025)
    end = pd.Timestamp('2026-12-06', tz='Asia/Shanghai')
    day = trend(technical_points(1, True, end), 'day', NOW) | {'strength': 2}
    week = trend(technical_points(7, True, end), 'week', NOW)
    week.update(side='neutral', long=week['long'] | {'position': 25, 'score': 15})
    return confirm(result, {'day': day, 'week': week})


class MarketSignalTests(unittest.TestCase):
    def test_low_score_with_numeric_history_can_be_saved_as_json(self):
        frame = quotes([quote('YOUPIN', 103, 20, 20, 102)], now=NOW)
        prior = pd.DataFrame([{'t': NOW - 3600, 'price': 100., 'supply': 20, 'demand': 20}])
        result = assess(frame, 'YOUPIN', prior, .025)
        self.assertGreater(result['buy'], 0)
        self.assertIs(result['needs_review'], False)
        self.assertIn('"needs_review": false', scan._result_fields(result)[-1])

    def test_batch_business_error_4005_leaves_request_retryable(self):
        def blocked(_request):
            return httpx.Response(200, json={'success': False, 'errorCode': 4005})

        with httpx.Client(base_url='https://open.steamdt.com', transport=httpx.MockTransport(blocked)) as api:
            with self.assertRaises(scan.SteamOpenError) as rejected:
                scan.batch_prices(api, ['AK-47 | A (Factory New)'])
        self.assertTrue(rejected.exception.retryable)

    def test_item_inspection_uses_open_prices_and_daily_weekly_when_mcp_is_limited(self):
        now = int(time.time())
        item = 'Nova | Moon in Libra (Factory New)'
        requested = []

        def respond(request):
            if request.url.path.endswith('/price/single'):
                self.assertEqual(request.url.params.get('marketHashName'), item)
                data = [row | {'updateTime': now} for row in book()]
            else:
                query = json.loads(request.content)
                self.assertEqual((query['marketHashName'], query['platform']), (item, 'YOUPIN'))
                requested.append(query['type'])
                days = {2: 1, 3: 7}[query['type']]
                data = [[now - days * ago * 86400, 98, 101, 110, 95] for ago in range(30, 0, -1)]
            return httpx.Response(200, json={'success': True, 'data': data})

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
            'RADAR_DB': str(Path(tmp) / 'scan.sqlite3'),
        }), patch.object(scan, 'call', side_effect=MCPError('SteamDT 已达到调用配额。', blocked=True)), patch.object(
            scan, 'OPEN_KLINE_INTERVAL', 0,
        ), patch.object(scan, 'client', side_effect=lambda _key: httpx.Client(
            base_url='https://open.steamdt.com', transport=httpx.MockTransport(respond),
        )):
            result = scan.inspect_item('test', item, 'YOUPIN', .025)
        self.assertEqual(requested, [2, 3])
        for observed in result['technical'].values():
            self.assertEqual(observed['source'], 'SteamDT 开放接口')
            self.assertEqual(observed['chart'][-1]['c'], 101)
            self.assertEqual(observed['chart'][-1]['h'], 110)

    def test_buy_needs_daily_and_weekly_confirmation(self):
        reviewed = assess(quotes(book(ask=88, demand=60, bid=87), now=NOW), 'YOUPIN', pd.DataFrame(), .025)
        self.assertEqual(sum(WEIGHTS.values()), 100)
        self.assertEqual((reviewed['signal'], reviewed['buy'], reviewed['coverage']), ('review', 30, 30))
        self.assertEqual(reviewed['metrics']['raw_demand'], 60)

        end = pd.Timestamp('2026-12-06', tz='Asia/Shanghai')
        daily = trend(technical_points(1, True, end), 'day', NOW)
        weekly = trend(technical_points(7, True, end), 'week', NOW)
        self.assertEqual(weekly['chart'][-1]['t'], int((end - pd.Timedelta(days=7)).timestamp()))
        self.assertEqual(confirm(reviewed, {'day': daily, 'week': weekly})['signal'], 'buy')
        self.assertGreaterEqual(reviewed['buy'], BUY_SCORE_MIN)
        self.assertLess(reviewed['buy'], 70)
        self.assertGreater(reviewed['long']['score'], 60)

        opposing = trend(technical_points(7, False, end), 'week', NOW)
        self.assertEqual(confirm(reviewed, {'day': daily, 'week': opposing})['signal'], 'wait')

    def test_discount_reaches_review_below_old_threshold_and_can_cross_only_trial_score(self):
        reviewed = assess(quotes(book(ask=94, demand=26, bid=92), now=NOW), 'YOUPIN', pd.DataFrame(), .025)
        self.assertLess(reviewed['buy'], 18)
        self.assertTrue(reviewed['buy_setup'])
        self.assertTrue(reviewed['needs_review'])
        self.assertEqual(reviewed['signal'], 'review')
        end = pd.Timestamp('2026-12-06', tz='Asia/Shanghai')
        daily = trend(technical_points(1, True, end), 'day', NOW) | {'strength': 12}
        weekly = trend(technical_points(7, True, end), 'week', NOW) | {'strength': 12}
        self.assertIn('近 5 根', daily['structure'])
        self.assertEqual(confirm(reviewed, {'day': daily, 'week': weekly | {'side': 'neutral'}})['signal'], 'wait')
        self.assertEqual(confirm(reviewed, {'day': daily, 'week': weekly})['signal'], 'wait')
        closer = assess(quotes(book(ask=90, demand=45, bid=89), now=NOW), 'YOUPIN', pd.DataFrame(), .025)
        self.assertEqual(confirm(closer, {'day': daily, 'week': weekly})['signal'], 'buy')
        self.assertLess(closer['buy_raw'], BUY_SCORE_MIN)
        self.assertEqual(closer['buy'], BUY_SCORE_MIN)

    def test_far_bid_cannot_use_reported_demand_or_create_a_buy_watch(self):
        distant = assess(quotes(book(ask=94, demand=60, bid=88), now=NOW), 'YOUPIN', pd.DataFrame(), .025)
        self.assertEqual(distant['metrics']['raw_demand'], 60)
        self.assertIsNone(distant['metrics']['demand'])
        self.assertFalse(distant['buy_setup'])
        self.assertEqual(distant['signal'], 'incomplete')
        near = quotes([quote('YOUPIN', 100, 30, 6, 95)], now=NOW).iloc[0]
        self.assertEqual(near.effective_demand, 6)
        self.assertEqual(near.demand_ratio, .2)

    def test_early_trial_accepts_weekly_stabilization_and_limits_exposure(self):
        result = assess(quotes(book(ask=90, demand=26, bid=89), now=NOW), 'YOUPIN', pd.DataFrame(), .025)
        end = pd.Timestamp('2026-12-06', tz='Asia/Shanghai')
        day = trend(technical_points(1, True, end), 'day', NOW) | {'strength': 12}
        week = trend(technical_points(7, True, end), 'week', NOW)
        week.update(side='neutral', long=week['long'] | {'position': 25, 'score': 15})
        confirm(result, {'day': day, 'week': week})
        self.assertEqual((result['signal'], result['buy_stage']), ('buy', 'early'))
        self.assertGreaterEqual(result['buy'], EARLY_BUY_MIN)
        self.assertLess(result['buy'], BUY_SCORE_MIN)
        row = result | {'fee': .025, 'population': 25_000, 'population_at': NOW}
        self.assertEqual(trade_plan(row, NOW, budget=500)['quantity'], 0)
        self.assertEqual(trade_plan(row, NOW, budget=5000)['quantity'], 1)
        self.assertIn('企稳试单', trade_plan(row, NOW)['title'])
        opposing = {'fetched_at': NOW, 'blocked_side': None,
                    'periods': {'day': {'sales': {'direction': 'sell'}}}}
        self.assertFalse(trade_plan(row | {'volume_check': opposing}, NOW)['ready'])
        self.assertTrue(trade_plan(row | {'volume_check': opposing | {'fetched_at': NOW - 7201}}, NOW)['ready'])
        failed = week | {'chart': [*week['chart'][:-1], week['chart'][-1] | {'l': 1}]}
        self.assertEqual(confirm(result, {'day': day, 'week': failed})['signal'], 'wait')

    def test_volume_can_promote_a_borderline_early_trial_and_expires(self):
        result = borderline_early_trial()
        self.assertEqual(result['signal'], 'wait')
        self.assertLess(result['buy'], EARLY_BUY_MIN)
        check = {'fetched_at': NOW, 'blocked_side': None, 'periods': {
            'day': {'kline': 'buy', 'sales': {'direction': 'buy'}},
        }}
        rated = with_market_score(result, check, NOW)
        self.assertEqual((rated['signal'], rated['buy_volume_points']), ('buy', {'day': 2}))
        self.assertAlmostEqual(rated['buy'], result['buy'] + 2)
        self.assertEqual(result['signal'], 'wait')
        expired = with_market_score(rated, None, NOW + 7201)
        self.assertEqual((expired['signal'], expired['buy']), ('wait', result['buy']))
        falling = check | {'periods': {'day': {'kline': 'buy', 'sales': {'direction': 'sell'}}}}
        downgraded = with_market_score(rated, falling, NOW)
        self.assertEqual((downgraded['signal'], downgraded['buy_volume_points']), ('wait', {'day': -2}))

        item = 'AK-47 | Volume Test (Factory New)'
        now = time.time()
        sales = [{'version': None, 'windows': {
            '24h': {'volume': 10, 'median': 110}, '7d': {'volume': 40, 'median': 100},
            '30d': {'volume': 200, 'median': 100},
        }}]
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
            'RADAR_DB': str(Path(tmp) / 'volume.sqlite3'),
        }):
            with closing(scan._connect()) as connection, connection:
                run_id = scan._new_round(connection, 'YOUPIN', .025, 'owner', now)
                connection.execute('INSERT INTO market_population VALUES (?,?,?)', (item, 25_000, now))
                connection.execute('INSERT INTO market_latest VALUES (?,?,?,?,0)', ('YOUPIN', 'volume', run_id, item))
                connection.execute('INSERT INTO market_items VALUES (?,?,?,?,?,?,?,?,?,?)',
                                   (run_id, item, '成交测试') + scan._result_fields(result | {'quote_at': int(now)}))
                connection.execute('INSERT INTO skinport_sales VALUES (?,?,?)', (item, now, json.dumps(sales)))
            picks = scan.standings(run_id, 'buy')
            self.assertEqual([(row['item'], row['buy_volume_points']) for row in picks], [(item, {'day': 2})])
            self.assertEqual(scan.standings(run_id, 'watch'), [])

    def test_low_trial_needs_support_on_separate_days_persistent_orders_and_real_sales(self):
        previous = pd.DataFrame([
            {'t': NOW - hours * 3600, 'price': price, 'supply': supply, 'near_demand': demand}
            for hours, price, supply, demand in ((24, 99.5, 40, 10), (3, 99.5, 25, 22), (1, 99.8, 22, 26))
        ])
        frame = quotes([quote('YOUPIN', 100, 20, 28, 98), quote('BUFF', 102, 20, 18, 100),
                        quote('C5', 102, 18, 19, 100)], now=NOW)
        technical = {
            'day': {'side': 'neutral', 'evidence': '日线方向待确认。',
                    'chart': [{'o': 100, 'l': 98, 'h': 107, 'c': 100}] * 11},
            'week': {'side': 'neutral', 'evidence': '周线方向待确认。',
                     'chart': [{'o': 100, 'l': 95, 'h': 110, 'c': 100}] * 4,
                     'long': {'score': 47, 'position': 27}},
        }
        versions = [{'version': None, 'windows': {
            '24h': {'volume': 12, 'median': 100}, '7d': {'volume': 48, 'median': 100},
            '30d': {'volume': 183, 'median': 100},
        }}]
        check = volume_check(technical, NOW, versions, NOW)
        result = confirm(assess(frame, 'YOUPIN', previous, .025), technical)
        self.assertFalse(result['buy_setup'])
        self.assertTrue(result['book_support']['sustained'])
        self.assertEqual((result['signal'], result['buy_stage']), ('wait', LOW_ENTRY_STAGE))
        ready = with_market_score(result, check, NOW)
        self.assertEqual((ready['signal'], ready['buy_stage']), ('buy', LOW_ENTRY_STAGE))
        self.assertGreaterEqual(ready['buy'], EARLY_BUY_MIN)
        row = ready | {'fee': .025, 'population': 30_000, 'population_at': NOW}
        self.assertEqual(trade_plan(row, NOW, budget=5000)['quantity'], 1)
        self.assertEqual(trade_plan(row, NOW, budget=100)['quantity'], 0)
        self.assertIn('低位试单', trade_plan(row, NOW)['title'])
        self.assertEqual(with_market_score(ready, check | {'fetched_at': NOW - 7201}, NOW)['signal'], 'wait')
        one_print = confirm(assess(frame, 'YOUPIN', previous.iloc[:1], .025), technical)
        self.assertFalse(one_print['book_support']['sustained'])
        self.assertEqual(with_market_score(one_print, check, NOW)['signal'], 'wait')
        fading = previous.copy()
        fading.loc[fading.t == NOW - 3600, 'near_demand'] = 41
        faded = confirm(assess(frame, 'YOUPIN', fading, .025), technical)
        self.assertFalse(faded['book_support']['sustained'])
        self.assertEqual(with_market_score(faded, check, NOW)['signal'], 'wait')
        broken = technical | {'week': technical['week'] | {'side': 'sell'}}
        self.assertEqual(confirm(result.copy(), broken, now=NOW)['signal'], 'wait')

    def test_buy_heat_reopens_watch_after_a_pullback_and_blocks_an_old_plan(self):
        result = borderline_early_trial()
        technical = result['technical']
        heated = confirm(result | {'flow': {'24': {'price_pct': 5.5, 'elapsed_hours': 24.2}}}, technical)
        self.assertEqual(heated['signal'], 'wait')
        self.assertIn('5.5%', heated['buy_heat'])
        low_again = confirm(heated | {'flow': {'24': {'price_pct': 1.1, 'elapsed_hours': 24.2}}}, technical)
        self.assertIsNone(low_again['buy_heat'])
        row = low_again | {'signal': 'buy', 'flow': heated['flow'], 'buy': 45, 'fee': .025,
                           'population': 20_000, 'population_at': NOW}
        self.assertFalse(trade_plan(row, NOW)['ready'])
        self.assertIn('暂缓追涨', trade_plan(row, NOW)['summary'])

    def test_case_leadership_changes_the_buy_decision_and_requires_live_confirmation(self):
        now = int(time.time())
        platform = 'YOUPIN'
        case = 'Kilowatt Case'
        item = 'Dual Berettas | Hideout (Factory New)'
        result = borderline_early_trial(demand=8) | {'quote_at': now}
        self.assertEqual(result['signal'], 'wait')
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
            'RADAR_DB': str(Path(tmp) / 'rotation.sqlite3'), 'SERVERCHAN_SENDKEY': 'SCTRotationTest000',
        }):
            with closing(scan._connect()) as connection, connection:
                run = scan._new_round(connection, platform, .025, 'rotation-test', now)
                connection.execute('INSERT INTO market_catalog VALUES (?,?,?)', (case, '千瓦武器箱', now))
                connection.execute('INSERT INTO market_case_quotes VALUES (?,?,?,?)', (platform, case, now, now))
                connection.execute('INSERT INTO market_population VALUES (?,?,?)', (item, 25_000, now))
                connection.execute('INSERT INTO market_latest VALUES (?,?,?,?,0)', (platform, item, run, item))
                connection.execute('INSERT INTO market_items VALUES (?,?,?,?,?,?,?,?,?,?)',
                                   (run, item, '测试饰品') + scan._result_fields(result))
                write_snapshots(connection, [
                    (case, platform, now - 86400, 100, 100, 10, 10),
                    (case, platform, now - 3600, 105, 90, 16, 16),
                    (case, platform, now, 108, 80, 18, 18),
                    (item, platform, now - 604800, 86, 30, 5, 5),
                    (item, platform, now - 86400, 87, 30, 5, 5),
                    (item, platform, now - 3600, 87.5, 25, 6, 6),
                    (item, platform, now, 88, 20, 8, 8),
                ])
            self.assertEqual(scan.standings(run, 'buy'), [])
            scan._refresh_rotation(run, platform, now)
            pick, = scan.standings(run, 'buy')
            self.assertAlmostEqual(pick['buy'], result['buy'] + 2)
            self.assertEqual((pick['item'], pick['buy_rotation_points'], pick['buy_volume_effect']), (item, 2, 0))
            self.assertTrue(trade_plan(pick, now)['ready'])
            self.assertEqual(scan.standings(run, 'watch'), [])
            alert, = alerts.latest_alerts()
            self.assertEqual((alert['current_score'], alert['trigger_score']), (pick['buy'], pick['buy']))
            self.assertIn('千瓦武器箱', alert['reason'])
            self.assertIn('综合买入分 +2.0', alert['reason'])

            for entry in (pick['rotation'] | {'book_confirmed': False}, pick['rotation'] | {'week': None},
                          pick['rotation'] | {'observed_at': now - scan.REPORT_MAX_AGE - 1}):
                self.assertEqual(with_market_score(pick | {'rotation': entry}, None, now)['signal'], 'wait')
            overheated = pick['rotation'] | {'extended': True, 'day': 4, 'week': 12}
            volume = {'fetched_at': now, 'blocked_side': None, 'periods': {'day': {'kline': 'buy', 'sales': {'direction': 'buy'}}}}
            adjusted = with_market_score(pick | {'rotation': overheated}, volume, now)
            self.assertEqual((adjusted['signal'], adjusted['buy_volume_effect'], adjusted['buy_rotation_points']), ('wait', 2, -2))

            def invalidated(_):
                with closing(scan._connect()) as connection, connection:
                    connection.execute('UPDATE market_case_quotes SET quote_at=NULL WHERE item=?', (case,))
                return True

            provider = Mock()
            alerts.deliver_next(now, api=provider, recheck=invalidated)
            provider.post.assert_not_called()
            self.assertEqual(scan.standings(run, 'buy'), [])
            historic, = alerts.signal_history(side='buy')
            self.assertEqual((historic['state'], historic['current_score'], historic['trigger_score']), ('changed', None, pick['buy']))

    def test_sell_still_needs_both_periods_and_insufficient_data_can_block_it(self):
        reviewed = assess(quotes(book(ask=111, demand=5, bid=109), now=NOW), 'YOUPIN', pd.DataFrame(), .025)
        self.assertEqual(reviewed['candidate'], 'sell')
        end = pd.Timestamp('2026-12-06', tz='Asia/Shanghai')
        daily = trend(technical_points(1, False, end), 'day', NOW)
        weekly_frame = technical_points(7, False, end)
        short_weekly = trend(weekly_frame.tail(10), 'week', NOW)
        self.assertEqual(confirm(reviewed, {'day': daily, 'week': short_weekly})['signal'], 'wait')
        weekly = trend(weekly_frame, 'week', NOW)
        self.assertEqual(confirm(reviewed, {'day': daily, 'week': weekly})['signal'], 'sell')
        self.assertIn('已持有', reviewed['reason'])

    def test_confirmed_trap_scores_the_sell_side_and_explains_the_buy_block(self):
        end = pd.Timestamp('2026-12-06', tz='Asia/Shanghai')
        def direction(rising):
            return {label: trend(technical_points(span, rising, end), label, NOW)
                    for label, span in (('day', 1), ('week', 7))}

        trap = {'kind': 'bull_trap', 'label': '疑似诱多形态', 'period': 'day',
                'confidence': 'confirmed', 'evidence': '后一根收盘继续跌破实体下沿。'}
        waiting = {'kind': 'inside_setup', 'label': '内包整理', 'period': 'week', 'confidence': 'pending'}
        with patch('market_signals.market_patterns', return_value=({'score': 65}, [trap, waiting])):
            sell = assess(quotes(book(ask=111, demand=5, bid=109), now=NOW), 'YOUPIN', pd.DataFrame(), .025)
            confirm(sell, direction(False))
            self.assertEqual(sell['signal'], 'sell')
            self.assertIn('+1.0 分', behavior_note(sell, 'sell'))
            self.assertIn('观察线索 周线内包整理', behavior_note(sell, 'sell'))
            buy = assess(quotes(book(ask=88, demand=60, bid=87), now=NOW), 'YOUPIN', pd.DataFrame(), .025)
            confirm(buy, direction(True))
            self.assertEqual(buy['signal'], 'wait')
            self.assertIn('-1.0 分', behavior_note(buy, 'buy'))
            self.assertIn('暂缓原因 疑似诱多形态', behavior_note(buy, 'buy'))

    def test_breakout_grade_limits_bonus_when_price_is_extended(self):
        end = pd.Timestamp('2026-12-06', tz='Asia/Shanghai')
        history = candles({'points': [
            {'timestamp': int((end - pd.Timedelta(days=43 - i)).timestamp()),
             'open': price, 'close': price, 'high': price + 1, 'low': price - 1}
            for i, price in enumerate([100 + i * .2 for i in range(43)] + [127])
        ]})
        result = trend(history, 'day', NOW)
        grade = result['grade']
        self.assertEqual((result['side'], grade['trend'], grade['swing']), ('buy', 14, 3))
        self.assertGreater(grade['extension'], 2)
        self.assertGreater(grade['brake'], 0)
        self.assertEqual(grade['points'], 17)

    def test_risk_does_not_discard_reported_counts_or_trigger_a_buy(self):
        risk = assess(quotes(book(ask=95, demand=30, bid=99), now=NOW), 'YOUPIN', pd.DataFrame(), .025)
        self.assertEqual(risk['signal'], 'risk')
        self.assertEqual(risk['metrics']['raw_demand'], 30)
        self.assertIsNone(risk['metrics']['bid'])
        unknown = assess(quotes([quote('YOUPIN', 0, 0, None, 0)], now=NOW), 'YOUPIN', pd.DataFrame(), .025)
        self.assertEqual(unknown['signal'], 'unpriced')
        self.assertEqual(unknown['metrics']['raw_supply'], 0)
        self.assertIsNone(unknown['metrics']['raw_demand'])
        self.assertIsNone(unknown['buy'])

    def test_price_jump_is_reviewed_separately_from_bad_quotes(self):
        prior = pd.DataFrame([{'t': NOW - 3600, 'price': 100., 'supply': 20, 'near_demand': 17}])
        jump = assess(quotes(book(ask=108, demand=30, bid=105), now=NOW), 'YOUPIN', prior, .025)
        self.assertEqual((jump['signal'], jump['review_types']), ('volatile', ['price_move']))
        self.assertTrue(jump['needs_review'])
        self.assertFalse(jump['buy_setup'])
        self.assertIsNone(jump['candidate'])
        self.assertIsNone(trade_plan(jump, NOW))
        inverted = assess(quotes(book(ask=108, demand=30, bid=110), now=NOW), 'YOUPIN', prior, .025)
        self.assertEqual((inverted['signal'], inverted['review_types']), ('risk', ['bid_cross', 'price_move']))
        self.assertFalse(inverted['needs_review'])
        steady = prior.assign(price=107.)
        self.assertNotIn(assess(quotes(book(ask=108, demand=30, bid=105), now=NOW), 'YOUPIN', steady, .025)['signal'],
                         ('volatile', 'risk'))

    def test_saved_recent_price_jump_can_reenter_the_review_queue(self):
        now = time.time()
        item = 'AK-47 | Price Move (Factory New)'
        prior = pd.DataFrame([{'t': NOW - 3600, 'price': 100., 'supply': 20, 'near_demand': 17}])
        result = assess(quotes(book(ask=108, demand=30, bid=105), now=NOW), 'YOUPIN', prior, .025)
        result.pop('review_types')
        result.update(signal='risk', quote_at=int(now), needs_review=False)
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
            'RADAR_DB': str(Path(tmp) / 'risk.sqlite3'),
        }):
            with closing(scan._connect()) as c, c:
                run_id = scan._new_round(c, 'YOUPIN', .025, 'owner', now)
                c.execute('INSERT INTO market_population VALUES (?,?,?)', (item, 20_000, now))
                c.execute('INSERT INTO market_latest VALUES (?,?,?,?,0)', ('YOUPIN', 'test', run_id, item))
                c.execute('INSERT INTO market_items VALUES (?,?,?,?,?,?,?,?,?,?)',
                          (run_id, item, item) + scan._result_fields(result))
                c.execute('INSERT INTO market_wear_queue VALUES (?,?,?,?,0,1,0)', (run_id, 'test', item, '[]'))
            scan.update_risk_labels(run_id)
            self.assertEqual([row['item'] for row in scan.standings(run_id, 'volatile')], [item])
            self.assertEqual(scan.standings(run_id, 'risk'), [])
            self.assertEqual([row['item'] for row in scan._pending_reviews(run_id, 5)], [item])

    def test_pattern_needs_both_order_sides_and_price_context(self):
        history = {'24': {'supply_pct': -22, 'demand_pct': 24, 'price_pct': 1,
                          'supply': -10, 'demand': 10, 'elapsed_hours': 24.1}}
        day = {'side': 'neutral', 'chart': [{'o': 100, 'l': 98, 'h': 103, 'c': 101}] * 11}
        week = {'long': {'score': 53, 'position': 22}}
        _, patterns = market_patterns({'flow': history}, {'day': day, 'week': week})
        self.assertEqual([pattern['kind'] for pattern in patterns], ['accumulation_watch'])
        _, repeated = market_patterns({'flow': history, 'book_support': {'sustained': True}}, {'day': day, 'week': week})
        self.assertEqual([pattern['kind'] for pattern in repeated], ['accumulation'])
        history['24'].pop('demand_pct')
        self.assertEqual(market_patterns({'flow': history}, {'day': day, 'week': week})[1], [])
        day['chart'][-1] = {'o': 100, 'l': 92, 'h': 105, 'c': 101}
        week['long']['score'] = 60
        self.assertEqual(market_patterns({'flow': history}, {'day': day, 'week': week})[1][0]['kind'], 'shakeout')

    def test_wick_traps_have_distinct_shape_and_follow_through_evidence(self):
        recent = [{'o': 99, 'l': 95, 'h': 105, 'c': 100}] * 10
        upper = {'o': 100, 'l': 99, 'h': 116, 'c': 101}
        lower = {'o': 100, 'l': 85, 'h': 102, 'c': 101}
        more_down = {'o': 100, 'l': 97, 'h': 103, 'c': 98}
        more_up = {'o': 101, 'l': 100, 'h': 104, 'c': 103}
        self.assertAlmostEqual(candle_wicks(upper)['upper'], 15 / 17)
        self.assertIsNone(candle_wicks({'o': 100, 'l': 100, 'h': 100, 'c': 100}))
        technical = {'day': {'side': 'neutral', 'chart': recent + [upper]},
                     'week': {'side': 'neutral', 'chart': recent + [lower, more_up]}}
        _, patterns = market_patterns({}, technical)
        self.assertEqual([(p['kind'], p['period'], p['confidence']) for p in patterns],
                         [('bull_trap', 'day', 'shape'), ('bear_trap', 'week', 'confirmed')])
        technical['day']['chart'].append(more_down)
        _, patterns = market_patterns({}, technical)
        self.assertEqual(patterns[0]['confidence'], 'confirmed')
        self.assertIn('后一根已收盘', patterns[0]['evidence'])
        technical['day']['side'] = 'missing'
        self.assertEqual([p['kind'] for p in market_patterns({}, technical)[1]], ['bear_trap'])
        small_range = [{'o': 5.95, 'l': 5.94, 'h': 5.97, 'c': 5.95}] * 10
        tiny_wick = {'o': 5.95, 'l': 5.95, 'h': 5.96, 'c': 5.95}
        self.assertEqual(market_patterns({}, {'day': {'side': 'neutral', 'chart': small_range + [tiny_wick]}})[1], [])

    def test_star_requires_support_context_and_third_closed_candle(self):
        decline = [{'o': p + .5, 'c': p, 'h': p + 1, 'l': p - 1} for p in (115, 113, 111, 109, 107)]
        first = {'o': 107, 'c': 97, 'h': 108, 'l': 95}
        pause = {'o': 97, 'c': 97.2, 'h': 100, 'l': 94}
        third = {'o': 97.2, 'c': 104, 'h': 105, 'l': 96}
        shape = decline + [first, pause, third]
        mirror = [{'o': 220 - x['o'], 'c': 220 - x['c'], 'l': 220 - x['h'], 'h': 220 - x['l']}
                  for x in shape]
        technical = {'day': {'side': 'neutral', 'chart': shape},
                     'week': {'side': 'neutral', 'chart': mirror}}
        stars = [p for p in market_patterns({}, technical)[1] if p['kind'].endswith('_star')]
        self.assertEqual([(p['kind'], p['label'], p['confidence']) for p in stars], [
            ('morning_star', '十字启明星', 'formation'), ('evening_star', '十字黄昏星', 'formation'),
        ])
        shape.append({'o': 104, 'c': 106, 'h': 107, 'l': 103})
        stars = [p for p in market_patterns({}, technical)[1] if p['kind'] == 'morning_star']
        self.assertEqual(stars[0]['confidence'], 'confirmed')
        self.assertIn('下一根', stars[0]['evidence'])
        assessed = assess(quotes(book(ask=90, demand=26, bid=89), now=NOW), 'YOUPIN', pd.DataFrame(), .025)
        technical['day'].update(side='buy', evidence='日线确认', grade={
            'trend': 14, 'momentum': 2, 'swing': 1, 'brake': 0, 'points': 17, 'risk': [], 'swing_notes': [],
        })
        technical['week']['evidence'] = '周线震荡'
        confirm(assessed, technical)
        day_rule = next(rule for rule in assessed['rules'] if rule['name'] == '日线')
        self.assertEqual(day_rule['points'], 18)
        confirm(assessed, technical)
        self.assertEqual(day_rule['points'], 18)
        technical['day']['chart'] = shape[:7]
        self.assertFalse(any(p['kind'] == 'morning_star' for p in market_patterns({}, technical)[1]))

    def test_liquidity_and_reference_noise_do_not_become_anomalies(self):
        illiquid = assess(quotes(book(ask=100, demand=2, bid=80), now=NOW), 'YOUPIN', pd.DataFrame(), .025)
        self.assertEqual(illiquid['signal'], 'liquidity')
        self.assertFalse(illiquid['flags'])
        self.assertGreaterEqual(len(illiquid['notes']), 2)
        disagreement = [quote('YOUPIN', 100, 20, 24, 98),
                        quote('BUFF', 111, 20, 18, 104), quote('C5', 93, 18, 19, 90)]
        result = assess(quotes(disagreement, now=NOW), 'YOUPIN', pd.DataFrame(), .025)
        self.assertEqual(result['signal'], 'wait')
        self.assertIn('分歧', result['notes'][0] if result['notes'] else '')
        self.assertIsNone(result['metrics']['reference'])
        prior = {'signal': 'risk', 'flags': ['买卖价差 20.0%，退出成本较高。']}
        self.assertTrue(reclassify_risk(prior))
        self.assertEqual(prior['signal'], 'liquidity')
        self.assertFalse(reclassify_risk(prior))


class MarketQueueTests(unittest.TestCase):
    def test_supply_events_persist_by_window_and_prioritize_verified_review(self):
        now = int(time.time())
        watch, shifting = (f'AK-47 | {name} (Factory New)' for name in ('A', 'B'))
        items = {watch: '折价测试', shifting: '异动测试'}
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
            'RADAR_DB': str(Path(tmp) / 'scan.sqlite3'),
        }), patch.object(scan, 'catalog', return_value=items):
            run_id, owner = scan._claim_run('YOUPIN', .025)
            scan._queue(None, run_id, owner)
            scan.cache_population({item: 25_000 for item in items})
            for hours, supply in ((1, 40), (24, 45)):
                then = now - 3600 * hours
                prior = quote('YOUPIN', 99, supply, 8, 97) | {'updateTime': then}
                save(shifting, quotes([prior], now=then))
            run, names, _ = scan._reserve_batch(run_id, owner)
            records = {
                watch: [row | {'updateTime': now} for row in book(ask=94, demand=6, bid=92)],
                shifting: [quote('YOUPIN', 100, 20, 15, 99) | {'updateTime': now}],
            }
            results, snapshots = scan._evaluate_batch(run, names, records, now)
            scan._commit_batch(run_id, owner, results, snapshots)
            self.assertEqual([row['item'] for row in scan.standings(run_id, 'watch')], [watch])
            self.assertEqual([row['item'] for row in scan._pending_reviews(run_id, 2)], [shifting, watch])
            for hours, old in ((1, 40), (24, 45)):
                rows = scan.supply_observations('YOUPIN', hours, now - 1)
                self.assertEqual(len(rows), 1)
                self.assertEqual((rows[0]['kind'], rows[0]['old_supply'], rows[0]['supply'], rows[0]['demand_delta']),
                                 ('support', old, 20, 7))
            self.assertEqual(scan.supply_observations('BUFF', 1, now - 1), [])

    def test_best_wear_resumes_mid_fallback_and_keeps_rate_limit(self):
        first = 'AK-47 | A (Factory New)'
        lower = 'AK-47 | A (Minimal Wear)'
        second = 'AK-47 | B (Field-Tested)'
        second_lower = 'AK-47 | B (Battle-Scarred)'
        third = 'Souvenir AK-47 | A (Minimal Wear)'
        items = {lower: '甲略磨', first: '甲崭新', second: '乙久经', second_lower: '乙战痕', third: '纪念品甲', 'Case': '箱子'}
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
            'RADAR_DB': str(Path(tmp) / 'scan.sqlite3'),
        }), patch.object(scan, 'BATCH_SIZE', 2), patch.object(
            scan, 'catalog', return_value=items,
        ) as fetch:
            self.assertEqual(list(scan.wear_groups(items.items())), ['AK-47 | A', 'AK-47 | B', 'Souvenir AK-47 | A'])
            run_id, owner = scan._claim_run('YOUPIN', .025)
            scan._queue(None, run_id, owner)
            scan.cache_population({item: 25_000 for item in items})
            run, names, _ = scan._reserve_batch(run_id, owner)
            self.assertEqual(names, [first, second])
            # FN exists on BUFF, but only the selected platform controls fallback.
            results, snapshots = scan._evaluate_batch(run, names, {first: book()[1:], second: book()}, NOW)
            scan._commit_batch(run_id, owner, results, snapshots)
            self.assertEqual(scan.progress('YOUPIN')['processed'], 1)
            self.assertEqual(scan.progress('YOUPIN')['checked'], 2)
            self.assertGreater(scan._reserve_batch(run_id, owner)[2], 0)
            scan.pause_scan(run_id)
            scan._reserve_batch(run_id, owner)
            self.assertEqual(scan.progress('YOUPIN')['state'], 'paused')
            resumed, next_owner = scan._claim_run('YOUPIN', .05)
            self.assertEqual(resumed, run_id)
            scan._queue(None, resumed, next_owner)
            fetch.assert_called_once()
            with closing(scan._connect()) as connection, connection:
                connection.execute("UPDATE market_timing SET ready_at=? WHERE name='batch'", (time.time() - 1,))
                self.assertEqual(connection.execute(
                    'SELECT platform,supply,demand FROM snapshots WHERE item=?', (second,)
                ).fetchone()[:], ('YOUPIN', 20, 30))
            run, names, _ = scan._reserve_batch(resumed, next_owner)
            self.assertEqual(run['fee'], .025)
            self.assertEqual(names, [lower, third])
            results, snapshots = scan._evaluate_batch(run, names, {lower: book(bid=99)}, NOW)
            scan._commit_batch(run_id, next_owner, results, snapshots)
            self.assertEqual(scan.progress('YOUPIN')['processed'], 3)
            self.assertEqual(scan.standings(run_id, 'unpriced')[0]['item'], third)
            risk = scan.standings(run_id, 'risk', include_old=True)[0]
            self.assertEqual((risk['item'], risk['first_wear'], risk['wear_attempts']), (lower, '崭新出厂', 2))

    def test_population_filters_before_quote_and_checks_best_qualifying_wear(self):
        first = 'AK-47 | A (Factory New)'
        lower = 'AK-47 | A (Minimal Wear)'
        upper = 'AK-47 | B (Factory New)'
        outside = 'AK-47 | C (Factory New)'
        unknown = 'AK-47 | D (Factory New)'
        pending = 'AK-47 | E (Factory New)'
        items = {name: name for name in (first, lower, upper, outside, unknown, pending)}
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
            'RADAR_DB': str(Path(tmp) / 'scan.sqlite3'),
        }), patch.object(scan, 'BATCH_SIZE', 2), patch.object(scan, 'catalog', return_value=items):
            run_id, owner = scan._claim_run('YOUPIN', .025)
            scan._queue(None, run_id, owner)
            self.assertEqual(scan._reserve_batch(run_id, owner)[1], [])
            scan.cache_population({first: 9_999, lower: 10_000, upper: 100_000, outside: 100_001, unknown: None})
            run, names, _ = scan._reserve_batch(run_id, owner)
            self.assertEqual(names, [lower, upper])
            results, snapshots = scan._evaluate_batch(run, names, {name: book() for name in names}, time.time())
            scan._commit_batch(run_id, owner, results, snapshots)
            progress = scan.progress('YOUPIN')
            self.assertEqual((progress['processed'], progress['skipped'], progress['unknown']), (4, 1, 1))
            self.assertEqual(scan._pending_population(run_id), pending)
            self.assertEqual({row['population'] for row in scan.standings(run_id, 'all', include_old=True)}, {10_000, 100_000})

    def test_continuous_scan_advances_to_next_round_until_paused(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
            'RADAR_DB': str(Path(tmp) / 'scan.sqlite3'),
        }):
            run_id, owner = scan._claim_run('YOUPIN', .025)
            calls = []

            def run_round(key, current_id, current_owner):
                calls.append(current_id)
                if len(calls) == 1:
                    scan._finish(current_id, current_owner, 'done')
                else:
                    scan.pause_scan(current_id)
                    scan._reserve_batch(current_id, current_owner)

            with patch.object(scan, '_run', side_effect=run_round):
                scan._watch('test', run_id, owner)
            self.assertEqual(calls, [run_id, run_id + 1])
            self.assertEqual(scan.progress('YOUPIN')['state'], 'paused')

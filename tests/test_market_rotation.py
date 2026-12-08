import json
import os
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from market_item_graph import item_graph, item_structure
from market_rotation import (
    CASE_INTERVAL, analyze_rotation, case_observations, due_case_names, rotation_status, update_rotation,
)
from market_scan import _commit_batch, _connect, _new_round, standings
from radar_core import write_snapshots

NOW = int(time.time())
CASE = 'Kilowatt Case'
HIDEOUT = 'Dual Berettas | Hideout (Factory New)'
RED = 'AK-47 | Inheritance (Factory New)'
KNIFE = '★ Kukri Knife | Fade (Factory New)'


def sample(item, *, price=101, hour_price=100, supply=80, demand=18, week_price=100, case=False):
    return {
        'item': item, 'label': item, 'quote_at': NOW, 'copies': None if case else 30000,
        'price': price, 'supply': supply, 'demand': demand, 'base_price': 100, 'base_supply': 100,
        'base_demand': 10, 'hour_price': hour_price, 'week_price': week_price,
        'daily': None, 'weekly': None, 'day_recent': None, 'day_prior': None, 'close_recent': None, 'close_prior': None,
    }


class RotationTests(unittest.TestCase):
    def test_verified_case_followers_exclude_unrelated_and_already_extended_skins(self):
        leader = sample(CASE, price=108, hour_price=105, case=True)
        rows = [
            leader, sample(HIDEOUT), sample('M4A1-S | Printstream (Factory New)'),
            sample(RED, price=104), sample(KNIFE, week_price=90),
        ]
        report = analyze_rotation(rows, item_graph())
        self.assertEqual([row['item'] for row in report['leaders']], [CASE])
        self.assertEqual([row['item'] for row in report['targets']], [HIDEOUT])
        self.assertTrue(report['targets'][0]['book_confirmed'])
        self.assertEqual(report['targets'][0]['kind'], 'case')

    def test_price_gap_is_only_prewatch_without_confirmed_orders_and_requires_lead_timing(self):
        follower = sample(HIDEOUT, supply=100, demand=10, week_price=None)
        report = analyze_rotation([sample(CASE, price=108, hour_price=105, case=True), follower], item_graph())
        self.assertEqual(rotation_status(report['targets'][0]), '低涨幅预观察 · 等盘口承接')
        self.assertIsNone(report['targets'][0]['week'])
        late = analyze_rotation([sample(CASE, price=108, hour_price=100, case=True), follower], item_graph())
        self.assertEqual(late['targets'], [])

    def test_extended_case_follower_requires_evidence_that_the_case_moved_first(self):
        leader = sample(CASE, price=108, hour_price=105, case=True)
        extended = sample(HIDEOUT, price=106, hour_price=101, week_price=90)
        unrelated = sample('M4A1-S | Printstream (Factory New)', price=106, hour_price=101, week_price=90)
        report = analyze_rotation([leader, extended, unrelated], item_graph())
        self.assertEqual([(row['item'], row['extended']) for row in report['risks']], [(HIDEOUT, True)])
        report = analyze_rotation([leader, extended | {'hour_price': 105}], item_graph())
        self.assertEqual(report['risks'], [])

    def test_trade_up_tracks_only_adjacent_same_collection_and_actual_rare_pool(self):
        graph = item_graph()
        group, rank = graph['member_collections']['AK-47 | Inheritance'][0]
        lower = graph['collections'][group][1][str(rank - 1)][0] + ' (Factory New)'
        report = analyze_rotation([sample(RED, price=109, hour_price=106), sample(lower), sample(HIDEOUT)], graph)
        self.assertEqual([(row['item'], row['kind']) for row in report['targets']],
                         [(lower, 'trade_up'), (HIDEOUT, 'collection')])
        report = analyze_rotation([sample(KNIFE, price=109, hour_price=106), sample(RED)], graph)
        self.assertEqual([(row['item'], row['kind']) for row in report['targets']], [(RED, 'gold')])
        self.assertCountEqual(item_structure('★ Kukri Knife | Fade (Factory New)')['cases'], ('Gallery Case', 'Kilowatt Case'))

    def test_case_sampling_reuses_market_snapshots_and_expired_matches_drop_from_report(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {'RADAR_DB': str(Path(tmp) / 'radar.sqlite3')}):
            with closing(_connect()) as connection, connection:
                run = _new_round(connection, 'YOUPIN', .025, 'rotation-test', NOW)
                connection.execute('INSERT INTO market_catalog VALUES (?,?,?)', (CASE, CASE, NOW))
                self.assertEqual(due_case_names(connection, 'YOUPIN', NOW), [CASE])
                connection.execute('INSERT INTO market_population VALUES (?,?,?)', (HIDEOUT, 30000, NOW))
                connection.execute('INSERT INTO market_latest VALUES (?,?,?,?,0)', ('YOUPIN', HIDEOUT, run, HIDEOUT))
                connection.execute(
                    'INSERT INTO market_items VALUES (?,?,?,?,?,?,?,?,?,?)',
                    (run, HIDEOUT, HIDEOUT, 'wait', NOW, 15, 0, 70, 0, json.dumps({'signal': 'wait', 'quote_at': NOW})),
                )
                write_snapshots(connection, [
                    (item, 'YOUPIN', at, price, supply, demand, demand)
                    for item, points in (
                        (CASE, [(NOW - 86400, 100, 100, 10), (NOW - 3600, 105, 90, 16)]),
                        (HIDEOUT, [(NOW - 86400, 100, 100, 10), (NOW - 3600, 100, 90, 15), (NOW, 101, 80, 18)]),
                    )
                    for at, price, supply, demand in points
                ])
            quotes = {CASE: [{'platform': 'YOUPIN', 'sellPrice': 108, 'sellCount': 80,
                              'biddingPrice': 106, 'biddingCount': 18, 'updateTime': NOW}]}
            observations, snapshots = case_observations('YOUPIN', [CASE], quotes, NOW)
            self.assertTrue(_commit_batch(run, 'rotation-test', [], snapshots, observations))
            with closing(_connect()) as connection:
                self.assertEqual(due_case_names(connection, 'YOUPIN', NOW + CASE_INTERVAL - 1), [])
                self.assertEqual(due_case_names(connection, 'YOUPIN', NOW + CASE_INTERVAL), [CASE])
                update_rotation(connection, 'YOUPIN', NOW)
                entries = standings(run, 'watch')
                self.assertEqual([row['item'] for row in entries], [HIDEOUT])
                self.assertEqual(entries[0]['rotation']['leader'], CASE)
                with connection:
                    connection.execute('UPDATE market_case_quotes SET quote_at=NULL WHERE item=?', (CASE,))
                self.assertEqual(standings(run, 'watch'), [])

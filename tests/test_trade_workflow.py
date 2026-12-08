import json
import os
import tempfile
import time
import unittest
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import httpx

import market_alerts
import market_scan
from market_population import PopulationError, parse_counts
from public_inventory import InventoryError, read_inventory
from trade_plan import trade_plan

NOW = int(time.time())
ITEM = 'AK-47 | Test Wear (Factory New)'
STEAM_ID = '76561197973795785'


def candidate(side, score):
    technical = {period: {'side': side, 'chart': [{'l': 78, 'h': 105, 'c': 96}] * 11}
                 for period in ('day', 'week')}
    return dict(
        signal=side, buy=score if side == 'buy' else 15., sell=score if side == 'sell' else 15.,
        coverage=85, quote_at=NOW - 5, fee=.025, technical=technical, long={'score': 67},
        metrics={'bid': 96, 'ask': 99.21, 'supply': 23, 'demand': 41, 'buy_ceiling': 100, 'net_gap': 5.66},
        population=25_000, population_at=NOW - 15, reason='日周线复核', item=ITEM, label='测试饰品', platform='YOUPIN',
    )


class TradePlanTests(unittest.TestCase):
    def test_buy_size_caps_fee_and_freshness(self):
        row = candidate('buy', 75)
        plan = trade_plan(row, NOW, budget=1000)
        self.assertEqual((plan['quantity'], plan['price'], plan['target']), (3, Decimal('99.21'), Decimal('103.79')))
        self.assertIn('再买 2 件', plan['steps'][1])
        self.assertEqual(trade_plan(row, NOW)['quantity'], 1)
        self.assertEqual(trade_plan(row, NOW, budget=200)['quantity'], 0)
        self.assertFalse(trade_plan(row, NOW + 1800)['ready'])
        row['population'] = 100_001
        self.assertFalse(trade_plan(row, NOW)['ready'])

    def test_buy_rejects_near_miss_and_technical_break(self):
        row = candidate('buy', 59.9)
        self.assertFalse(trade_plan(row, NOW)['ready'])
        row['buy'] = 60.0
        self.assertTrue(trade_plan(row, NOW)['ready'])
        row['technical']['week']['side'] = 'sell'
        self.assertFalse(trade_plan(row, NOW)['ready'])
        row['technical']['week']['side'] = 'buy'
        row['technical']['day']['chart'][-1] = {'l': 75, 'h': 100, 'c': 76}
        self.assertFalse(trade_plan(row, NOW)['ready'])

    def test_sell_size_respects_deliverable_units_and_estimates_rebuy(self):
        row = candidate('sell', 70)
        plan = trade_plan(row, NOW, holding=8, sellable=4, average_cost=100)
        self.assertEqual((plan['title'], plan['quantity'], plan['rebuy']), ('风险减仓', 3, Decimal('91.76')))
        self.assertEqual(trade_plan(row, NOW, holding=8, sellable=0)['quantity'], 0)
        self.assertEqual(trade_plan(row, NOW, holding=8, sellable=9, average_cost=90)['title'], '分批止盈')

    def test_alerts_are_deduplicated_and_only_fresh_strong_signal_can_push(self):
        row = candidate('buy', 76)
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
            'RADAR_DB': str(Path(tmp) / 'test.sqlite3'), 'SERVERCHAN_SENDKEY': 'SCTTestingOnly000',
        }):
            with closing(market_scan._connect()) as connection, connection:
                run = market_scan._new_round(connection, 'YOUPIN', .025, 'test', NOW)
                connection.execute(
                    'INSERT INTO market_items VALUES (?,?,?,?,?,?,?,?,?,?)',
                    (run, ITEM, row['label'], 'buy', row['quote_at'], 76, 15, 85, 0, '{}'),
                )
                connection.execute('INSERT INTO market_latest VALUES (?,?,?,?,?)', ('YOUPIN', ITEM, run, ITEM, 0))
                connection.execute('INSERT INTO market_population VALUES (?,?,?)', (ITEM, 25_000, NOW))
                self.assertTrue(market_alerts.record_buy_alert(connection, row, NOW))
                self.assertFalse(market_alerts.record_buy_alert(connection, row, NOW + 20))
            requests = []

            def handled(request):
                requests.append(request)
                return httpx.Response(200, json={'code': 0})

            with httpx.Client(transport=httpx.MockTransport(handled)) as api:
                market_alerts.deliver_next(NOW, api=api, recheck=lambda _: False)
                self.assertEqual(market_alerts.latest_alerts()[0]['state'], 'changed')
                self.assertFalse(requests)
                with closing(market_scan._connect()) as connection, connection:
                    connection.execute("UPDATE market_alerts SET state='pending'")
                market_alerts.deliver_next(NOW, api=api, recheck=lambda _: True)
                market_alerts.deliver_next(NOW, api=api, recheck=lambda _: True)
            self.assertEqual(len(requests), 1)
            self.assertEqual(requests[0].url.host, 'sctapi.ftqq.com')
            self.assertEqual(market_alerts.latest_alerts()[0]['state'], 'sent')


class SourceTests(unittest.TestCase):
    def test_population_requires_exact_primary_and_parses_digits(self):
        other = 'AK-47 | Test Wear (Battle-Scarred)'
        nodes = [ITEM, '31931', '29085', other, 0,
                 {'marketHashName': 0, 'surviveNum': 1, 'holdersNum': 2},
                 {'marketHashName': 3, 'surviveNum': 4}]
        page = '<script type="application/json" id="__NUXT_DATA__">' + json.dumps(nodes) + '</script>'
        self.assertEqual(parse_counts(page, ITEM), ({ITEM: 31931, other: None}, 29085))
        with self.assertRaises(PopulationError):
            parse_counts(page, other)

    def test_public_inventory_matches_exact_wear_and_deduplicates_pages(self):
        def asset(asset_id, class_id, amount):
            return {'assetid': str(asset_id), 'classid': str(class_id), 'instanceid': '0', 'amount': str(amount)}

        def handler(request):
            self.assertEqual(request.url.path, f'/inventory/{STEAM_ID}/730/2')
            if request.url.params.get('start_assetid') == '2':
                rows, descriptions = [asset(2, 1, 1), asset(3, 2, 1)], [
                    {'classid': '2', 'instanceid': '0', 'market_hash_name': 'AK-47 | Test Wear (Minimal Wear)'},
                ]
                more = {}
            else:
                rows, descriptions = [asset(1, 1, 2), asset(2, 1, 1)], [
                    {'classid': '1', 'instanceid': '0', 'market_hash_name': ITEM},
                ]
                more = {'more_items': 1, 'last_assetid': '2'}
            return httpx.Response(200, json={'success': 1, 'total_inventory_count': 3,
                                            'assets': rows, 'descriptions': descriptions, **more})

        with httpx.Client(base_url='https://steamcommunity.com', transport=httpx.MockTransport(handler)) as api, \
                patch('public_inventory.time.sleep'):
            seen = read_inventory(STEAM_ID, api=api)
        self.assertTrue(seen['complete'])
        self.assertEqual(list(seen['counts'].values()), [3, 1])

    def test_public_inventory_refuses_private_and_rate_limited(self):
        for status in (403, 429):
            with self.subTest(status=status), httpx.Client(
                base_url='https://steamcommunity.com', transport=httpx.MockTransport(lambda _: httpx.Response(status)),
            ) as api:
                with self.assertRaises(InventoryError):
                    read_inventory(STEAM_ID, api=api)

    def test_terminal_public_snapshot_comparison_preserves_incomplete_total(self):
        body = {'success': 1, 'total_inventory_count': 20,
                'assets': [{'assetid': str(i), 'classid': '1', 'amount': '1'} for i in range(1, 20)],
                'descriptions': [{'classid': '1', 'market_hash_name': ITEM}]}
        with httpx.Client(base_url='https://steamcommunity.com', transport=httpx.MockTransport(
            lambda _: httpx.Response(200, json=body),
        )) as api:
            snapshot = read_inventory(STEAM_ID, api=api, include_assets=True)
            self.assertFalse(snapshot['complete'])
            self.assertTrue(snapshot['assets_comparable'])
            self.assertEqual(snapshot['counts'][ITEM], 19)
            body['assets'].pop()
            self.assertFalse(read_inventory(STEAM_ID, api=api, include_assets=True)['assets_comparable'])

    def test_public_inventory_distinguishes_transfer_listing_and_absolute_unlock(self):
        unlock_at = NOW + 86400
        absolute = datetime.fromtimestamp(unlock_at, timezone.utc).strftime('%b %d, %Y (%H:%M:%S) GMT')
        assets = [{'assetid': str(i), 'classid': str(i), 'amount': str(i)} for i in (1, 2, 3)]
        descriptions = [
            {'classid': '1', 'market_hash_name': ITEM, 'tradable': 0, 'marketable': 1,
             'owner_descriptions': [{'value': f'Tradable After {absolute}'}]},
            {'classid': '2', 'market_hash_name': ITEM, 'tradable': 1, 'marketable': 0,
             'owner_descriptions': [{'value': 'Marketable After 28 Jun @ 12:00am'}]},
            {'classid': '3', 'market_hash_name': ITEM, 'market_tradable_restriction': 7},
        ]
        body = {'success': 1, 'total_inventory_count': 3, 'assets': assets, 'descriptions': descriptions}
        with httpx.Client(base_url='https://steamcommunity.com', transport=httpx.MockTransport(
            lambda _: httpx.Response(200, json=body),
        )) as api:
            result = read_inventory(STEAM_ID, api=api)
        self.assertEqual(result['counts'][ITEM], 6)
        self.assertEqual(result['delivery'][ITEM], {
            'trade_blocked': 1, 'trade_unlock_at': unlock_at, 'market_ready': 1,
            'trade_ready': 2, 'market_blocked': 2,
        })

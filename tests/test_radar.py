import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import pandas as pd
from mcp.types import CallToolResult, TextContent

import collector
from names_zh import DEFAULT_ITEM, extract, resolve, search_candidates, zh
from radar_core import broad_index, candles, flow_changes, history, indicators, quotes, save, score
from steam_mcp import MCPError, _decode, search_arguments

NOW = 1_780_000_000
ITEM = 'StatTrak™ USP-S | Printstream (Minimal Wear)'


def platform_quote(platform='BUFF', timestamp=NOW, **overrides):
    return {
        'platform': platform, 'updateTime': timestamp, 'sellPrice': '100',
        'sellCount': '10', 'biddingPrice': '96', 'biddingCount': '8', **overrides,
    }


class SearchTests(unittest.TestCase):
    def test_point_disarray_exact_name_from_screenshot(self):
        name = 'AK-47 | Point Disarray (Factory New)'
        lookup = Mock(side_effect=AssertionError('exact name should resolve locally'))
        for text in ('AK-47 | 混沌点阵 （崭新出厂）', 'AK-47｜混沌点阵(崭新出厂)'):
            self.assertEqual(search_candidates(text, lookup), {name: zh(name)})
            self.assertEqual(resolve(text, lookup), name)
        self.assertEqual(resolve('AK-47｜混沌点阵（略有磨损）'), name.replace('Factory New', 'Minimal Wear'))

    def test_partial_name_and_special_versions_require_confirmation(self):
        empty = lambda _: {}
        self.assertEqual(len(search_candidates('混沌点阵', empty)), 5)
        for text in ('混沌点阵', '暗金 AK-47｜混沌点阵（崭新出厂）', '纪念品 AK-47｜混沌点阵（崭新出厂）'):
            with self.assertRaises(ValueError):
                resolve(text, empty)

    def test_search_by_finish_then_match_original_full_name(self):
        item = 'USP-S | Printstream (Minimal Wear)'
        search = Mock(side_effect=[{}, {item: zh(item), ITEM: zh(ITEM)}])
        self.assertEqual(resolve('USP 消音版｜印花集（略有磨损）', search), item)
        self.assertEqual(search.call_args.args, ('印花集',))
        with self.assertRaises(ValueError):
            resolve('USP 消音版｜印花集（久经沙场）', lambda _: {item: zh(item)})

    def test_chinese_resolution_preserves_variants(self):
        result = extract({'items': [
            {'marketHashName': ITEM, 'marketName': '暗金 USP 消音版｜印花集（略有磨损）'},
            {'marketHashName': ITEM.removeprefix('StatTrak™ ')},
        ]})
        self.assertEqual(resolve('StatTrak™（暗金） USP 消音版 | 印花集 (略有磨损)', lambda _: result), ITEM)
        self.assertEqual(resolve(zh(DEFAULT_ITEM)), DEFAULT_ITEM)
        with self.assertRaises(ValueError):
            resolve('印花集', lambda _: result)
        with self.assertRaises(ValueError):
            resolve('AK-47｜巨龙传说（久经沙场）', lambda _: {})

    def test_ambiguous_label_requires_selection(self):
        with self.assertRaises(ValueError):
            resolve('收藏版', lambda _: {'Package A': '收藏版', 'Package B': '收藏版'})


class ProtocolTests(unittest.TestCase):
    def test_schema_query_and_payload_wrappers(self):
        schema = {'properties': {'keyword': {}, 'query': {'type': 'string'}}, 'required': ['query']}
        self.assertEqual(search_arguments(schema, '表面淬火'), {'query': '表面淬火'})
        live_schema = {'properties': {'content': {'type': 'string', 'minLength': 1}}, 'required': ['content']}
        self.assertEqual(search_arguments(live_schema, '混沌点阵'), {'content': '混沌点阵'})
        payload = {'platforms': [platform_quote()]}
        encoded = json.dumps({'success': True, 'data': payload})
        content = [TextContent(type='text', text=encoded)]
        self.assertEqual(_decode(CallToolResult(content=content)), payload)
        self.assertEqual(_decode(CallToolResult(content=[], structuredContent={'result': payload})), payload)
        self.assertIn('points', _decode(CallToolResult(content=[], structuredContent={'points': []})))

    def test_rejected_tool_does_not_echo_response(self):
        result = CallToolResult(content=[TextContent(type='text', text='API Key 隐私测试串')], isError=True)
        with self.assertRaises(MCPError) as ctx:
            _decode(result)
        self.assertTrue(ctx.exception.blocked)
        self.assertNotIn('隐私测试串', str(ctx.exception))


class MarketTests(unittest.TestCase):
    def test_quotes_filter_independently_and_deduplicate(self):
        frame = quotes({'platforms': [
            platform_quote(timestamp=NOW - 1),
            platform_quote(timestamp=str(NOW * 1000), biddingPrice=120),
            platform_quote('YOUPIN', timestamp=NOW - 3601),
            platform_quote('C5', biddingPrice=0, biddingCount=0),
            platform_quote('STEAM', sellPrice=0),
            platform_quote('HALOSKINS', biddingPrice=None),
        ]}, now=NOW).set_index('platform')
        self.assertEqual(len(frame), 5)
        self.assertTrue(frame.loc['BUFF', 'valid'])
        self.assertFalse(frame.loc['BUFF', 'bid_valid'])
        self.assertEqual(frame.loc['BUFF', 'updateTime'], NOW)
        self.assertFalse(frame.loc['YOUPIN', 'valid'])
        self.assertTrue(frame.loc['C5', 'bid_valid'])
        self.assertTrue(pd.isna(frame.loc['C5', 'spread']))
        self.assertFalse(frame.loc['STEAM', 'valid'])
        self.assertFalse(frame.loc['HALOSKINS', 'bid_valid'])
        self.assertTrue(quotes({'platforms': []}).empty)

    def test_platform_history_and_windows(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
            'RADAR_DB': str(Path(tmp) / 'snapshots.sqlite3')
        }):
            for hour, supply in ((24, 8), (1, 10), (0, 15)):
                t = NOW - hour * 3600
                rows = quotes({'platforms': [
                    platform_quote(timestamp=t, sellCount=supply),
                    platform_quote('C5', t, sellCount=900),
                ]}, now=t)
                self.assertEqual(save(DEFAULT_ITEM, rows), 2)
                self.assertEqual(save(DEFAULT_ITEM, rows), 0)
            h = history(DEFAULT_ITEM, 'BUFF')
            self.assertEqual(list(h.supply), [8, 10, 15])
            changes = flow_changes(h, rows.iloc[0])
            self.assertEqual(changes[1]['supply'], 5)
            self.assertEqual(changes[24]['supply'], 7)
            self.assertIn('在售量激增', changes[1]['alerts'])
            self.assertEqual(flow_changes(h.iloc[-1:], rows.iloc[0]), {})

    def test_indicators_score_and_missing_items(self):
        points = [
            {'timestamp': (NOW - i * 3600) * 1000, 'open': '100',
             'close': 100, 'high': 101, 'low': 99}
            for i in range(65)
        ]
        frame = indicators(candles({'points': points + [
            points[0], {'timestamp': NOW + 1, 'open': 0},
        ]}))
        self.assertEqual(frame.attrs['discarded'], 2)
        self.assertTrue(frame.t.is_monotonic_increasing)
        self.assertEqual(frame.RSI.iloc[-1], 50)
        self.assertEqual(frame.MA60.iloc[-1], 100)
        self.assertEqual(frame.K.iloc[8], 50)
        self.assertEqual(frame.SUPPORT.iloc[-1], 99)
        self.assertTrue(pd.isna(frame.HIST.iloc[31]))
        _, _, coverage, rules = score(frame, {1: {'supply': -3, 'demand': 2}}, 4, 1)
        self.assertEqual(sum(row[1] for row in rules), 100)
        self.assertEqual(coverage, 100)
        self.assertEqual(score(frame, {})[2], 60)
        self.assertEqual(score(indicators(candles({'points': []})), {})[:3], (None, None, 0))

    def test_broad_index_needs_current_timestamp(self):
        data = {'broadMarketIndex': '1010', 'diffYesterday': '-4', 'updateTime': NOW}
        self.assertTrue(broad_index(data, now=NOW)['fresh'])
        self.assertFalse(broad_index(data, now=NOW + 86401)['fresh'])
        self.assertEqual(broad_index(data, now=NOW)['delta'], -4)

    def test_collector_continues_after_one_bad_item(self):
        recorded = []

        def fake_request(key, name=None, args=None, **kwargs):
            if name is None:
                return {}
            if args['marketHashName'] == 'Bad name':
                raise MCPError('饰品不存在。')
            return {'platforms': [platform_quote()]}

        with (
            patch.object(collector, 'request', side_effect=fake_request),
            patch.object(collector, 'quotes', side_effect=lambda data: quotes(data, now=NOW)),
            patch.object(collector, 'save', side_effect=lambda name, frame: recorded.append(name) or 1),
            patch.object(collector.time, 'sleep'),
            self.assertLogs(collector.logger, 'INFO'),
        ):
            collector.collect('local-test-key', ['Bad name', DEFAULT_ITEM], {})
        self.assertEqual(recorded, [DEFAULT_ITEM])

"""Static CS2 relationships extracted from the game-file catalog, independent of prices."""

import argparse
import json
import re
from collections import defaultdict
from functools import lru_cache
from pathlib import Path

import httpx

from names_zh import WEARS

DATA = Path(__file__).with_name('data')
GRAPH_FILE = DATA / 'cs2_item_graph.json'
CATALOG_SOURCE = 'https://github.com/ByMykel/CSGO-API'
RARITIES = ('common', 'uncommon', 'rare', 'mythical', 'legendary', 'ancient')
RARITY_LABELS = ('消费级', '工业级', '军规级', '受限', '保密', '隐秘')
LIMITED_GROUP = 'collection-set-xpshop-wpn-01'
WEEKLY_ROTATION = 'https://store.steampowered.com/news/posts/?appids=730&enddate=1747959153&feed=steam_community_announcements'
ARMORY_2025 = 'https://store.steampowered.com/news/posts/?appids=730&enddate=1759448144'
ARMORY_2026 = 'https://store.steampowered.com/news/posts/?appids=730&enddate=1784245193&feed=steam_community_announcements'
SUPPLY_HISTORY = {
    **{group: ('2025-03-31，该收藏品从每周补给掉落名单移除', WEEKLY_ROTATION)
       for group in ('collection-set-bank', 'collection-set-italy', 'collection-set-lake', 'collection-set-train')},
    'Gallery Case': ('2025-10-01，画廊武器箱从军械库移除', ARMORY_2025),
    'collection-set-graphic-design': ('2025-10-01，平面设计收藏品从军械库移除', ARMORY_2025),
    **{group: ('2026-07-08，该收藏品从军械库移除', ARMORY_2026)
       for group in ('collection-set-train-2025', 'collection-set-realism-camo')},
}
WEAPON_SECTORS = {
    '步枪': {'AK-47', 'AUG', 'FAMAS', 'Galil AR', 'M4A1-S', 'M4A4', 'SG 553'},
    '狙击枪': {'AWP', 'G3SG1', 'SCAR-20', 'SSG 08'},
    '手枪': {'CZ75-Auto', 'Desert Eagle', 'Dual Berettas', 'Five-SeveN', 'Glock-18', 'P2000',
           'P250', 'R8 Revolver', 'Tec-9', 'USP-S'},
    '冲锋枪': {'MAC-10', 'MP5-SD', 'MP7', 'MP9', 'P90', 'PP-Bizon', 'UMP-45'},
    '重武器': {'M249', 'MAG-7', 'Negev', 'Nova', 'Sawed-Off', 'XM1014'},
}
SECTORS = {weapon: sector for sector, weapons in WEAPON_SECTORS.items() for weapon in weapons}


def sector_for(item):
    weapon, separator, _ = item.partition(' | ')
    if not separator:
        return None
    if weapon.startswith('★ '):
        return '手套' if weapon.endswith(('Gloves', 'Wraps')) else '刀具'
    return SECTORS.get(weapon.removeprefix('Souvenir '))


def skin_family(item):
    family, _, wear = item.rpartition(' (')
    return family if wear.removesuffix(')') in WEARS and wear.endswith(')') else item


def _weapon_grade(item):
    key = item.get('rarity', {}).get('id', '')
    return next((n for n, tier in enumerate(RARITIES) if key == f'rarity_{tier}_weapon'), None)


def build_graph(revision, collections, chinese, crates):
    localized = {row['id']: row['name'] for row in chinese if row.get('name')}
    groups, cases = {}, {}
    for row in collections:
        tiers = defaultdict(list)
        for skin in row['contains']:
            grade = _weapon_grade(skin)
            if grade is not None and ' | ' in skin['name'] and not skin['name'].startswith('★ '):
                tiers[str(grade)].append(skin['name'])
        if tiers:
            groups[row['id']] = [localized.get(row['id'], row['name']), {grade: sorted(set(items)) for grade, items in tiers.items()}]
    for row in crates:
        if row.get('type') != 'Case' or not row.get('market_hash_name'):
            continue
        items = [item for item in row['contains'] if _weapon_grade(item) is not None]
        special = [item['name'] for item in row.get('contains_rare', []) if item['name'].startswith('★ ')]
        if items:
            cases[row['market_hash_name']] = {
                'skins': sorted({item['name'] for item in items}),
                'covert': sorted({item['name'] for item in items if _weapon_grade(item) == 5}),
                'special': sorted(set(special)),
            }
    if len(groups) < 50 or len(cases) < 30:
        raise ValueError('收藏品或武器箱数量异常，保留原有目录。')
    return {'revision': revision, 'collections': groups, 'cases': cases}


@lru_cache(maxsize=1)
def item_graph():
    raw = json.loads(GRAPH_FILE.read_text(encoding='utf-8'))
    collections, sources = defaultdict(list), defaultdict(list)
    for group, (_, tiers) in raw['collections'].items():
        for grade, items in tiers.items():
            for item in items:
                collections[item].append((group, int(grade)))
    for case, contents in raw['cases'].items():
        for item in (*contents['skins'], *contents['special']):
            sources[item].append(case)
    return raw | {'member_collections': dict(collections), 'member_cases': dict(sources)}


def item_structure(item, graph=None):
    graph = item_graph() if graph is None else graph
    family = skin_family(item)
    members = graph['member_collections'].get(family.removeprefix('Souvenir '), ())
    cases = graph['member_cases'].get(family, ())
    collections = tuple(graph['collections'][group][0] for group, _ in members)
    grades = tuple(dict.fromkeys(RARITY_LABELS[grade] for _, grade in members))
    if not grades and family.startswith('★ ') and cases:
        grades = ('稀有特殊物品',)
    events = tuple(dict.fromkeys(SUPPLY_HISTORY[key] for key in (*cases, *(group for group, _ in members))
                                 if key in SUPPLY_HISTORY))
    return {'collections': collections, 'cases': tuple(cases), 'rarities': grades, 'supply_history': events}


def main():
    parser = argparse.ArgumentParser(description='从指定的 CSGO-API 版本更新 CS2 收藏品与武器箱关系目录')
    parser.add_argument('revision', help='上游 Git 提交的完整 40 位 SHA')
    revision = parser.parse_args().revision.lower()
    if not re.fullmatch('[0-9a-f]{40}', revision):
        parser.error('请输入完整的上游 Git 提交 SHA。')
    root = f'https://raw.githubusercontent.com/ByMykel/CSGO-API/{revision}'
    with httpx.Client(base_url=root, timeout=30) as client:
        responses = [client.get(path) for path in (
            'public/api/en/collections.json', 'public/api/zh-CN/collections.json', 'public/api/en/crates.json', 'LICENSE',
        )]
        for response in responses:
            response.raise_for_status()
    graph = build_graph(revision, *(response.json() for response in responses[:3]))
    DATA.mkdir(exist_ok=True)
    GRAPH_FILE.write_text(json.dumps(graph, ensure_ascii=False, separators=(',', ':')) + '\n', encoding='utf-8')
    (DATA / 'CSGO-API-LICENSE').write_text(responses[3].text, encoding='utf-8')
    print(f'已保存 {len(graph["collections"])} 个武器收藏品、{len(graph["cases"])} 个武器箱的结构目录。')


if __name__ == '__main__':
    main()

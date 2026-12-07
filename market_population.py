import json
import re
from urllib.parse import quote
from urllib.robotparser import RobotFileParser

import httpx

SITE = 'https://www.steamdt.com'
USER_AGENT = 'CS2Radar/3.1'
POPULATION_MIN = 10_000
POPULATION_MAX = 100_000
POPULATION_TTL = 86400
PAGE_INTERVAL = 1.25
_NUXT_DATA = re.compile(r'<script\b[^>]*\bid="__NUXT_DATA__"[^>]*>(.*?)</script>', re.DOTALL)


class PopulationError(Exception):
    def __init__(self, message, *, delay=0):
        super().__init__(message)
        self.delay = delay


def page_client():
    return httpx.Client(
        base_url=SITE, timeout=httpx.Timeout(12, connect=5), follow_redirects=False,
        headers={'User-Agent': USER_AGENT, 'Accept': 'text/html'},
    )


def _item_path(item):
    return '/cs2/' + quote(item, safe='')


def item_url(item):
    return SITE + _item_path(item)


def _get(api, path):
    try:
        response = api.get(path)
    except httpx.RequestError:
        raise PopulationError('SteamDT 存世量页面暂时连不上。', delay=60) from None
    if response.status_code == 429:
        retry = response.headers.get('Retry-After', '')
        delay = max(120, int(retry)) if retry.isascii() and retry.isdigit() and len(retry) <= 8 else 120
        raise PopulationError('SteamDT 存世量页面达到访问频率限制。', delay=delay)
    if response.status_code in (401, 403):
        raise PopulationError('SteamDT 详情页拒绝此次访问。')
    if response.status_code >= 500 or response.status_code == 408:
        raise PopulationError('SteamDT 存世量页面暂时不可用。', delay=120)
    return response


def read_robots(api):
    response = _get(api, '/robots.txt')
    rules = RobotFileParser()
    if response.status_code == 404:
        rules.parse([])
    elif response.status_code == 200 and 'text/plain' in response.headers.get('content-type', ''):
        rules.parse(response.text.splitlines())
    else:
        raise PopulationError('SteamDT 页面访问规则暂时无法读取。', delay=120)
    return rules


def parse_counts(page, expected):
    """Read the item numbers published in the public detail page's SSR data."""
    match = _NUXT_DATA.search(page)
    try:
        nodes = json.loads(match[1]) if match else None
    except ValueError:
        nodes = None
    if not isinstance(nodes, list):
        raise PopulationError('SteamDT 详情页存世量格式发生变化。', delay=300)

    def value(index):
        return nodes[index] if type(index) is int and 0 <= index < len(nodes) else None

    def number(index):
        count = value(index)
        if isinstance(count, str) and re.fullmatch(r'[0-9]{1,19}', count):
            count = int(count)
        return count if type(count) is int and 0 < count <= 2**63 - 1 else None

    counts = {}
    primary = set()
    holders = set()
    for node in nodes:
        if not isinstance(node, dict) or 'marketHashName' not in node or 'surviveNum' not in node:
            continue
        item = value(node['marketHashName'])
        count = number(node['surviveNum'])
        if not isinstance(item, str):
            continue
        if count is not None:
            counts.setdefault(item, set()).add(count)
        else:
            counts.setdefault(item, set())
        if item == expected and 'holdersNum' in node:
            primary.add(count)
            holders.add(number(node['holdersNum']))
    if not primary:
        raise PopulationError('SteamDT 详情页与请求饰品不一致，未采信存世量。', delay=120)
    counts[expected] = primary
    counts = {item: values.pop() if len(values) == 1 else None for item, values in counts.items()}
    people = holders.pop() if len(holders) == 1 else None
    return counts, people


def fetch_counts(api, rules, item):
    if not rules.can_fetch(USER_AGENT, item_url(item)):
        raise PopulationError('SteamDT 的页面访问规则限制了这个地址。')
    response = _get(api, _item_path(item))
    if response.status_code in (404, 410):
        return {item: None}, None
    if response.status_code != 200:
        raise PopulationError(f'SteamDT 存世量页面返回 HTTP {response.status_code}。', delay=120)
    return parse_counts(response.text, item)

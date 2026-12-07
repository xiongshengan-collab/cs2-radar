import re
import time
from collections import Counter
from urllib.parse import urlparse

import httpx

STEAM = 'https://steamcommunity.com'
STEAM_ID_MIN = 76561197960265728
MAX_PAGES = 4


class InventoryError(Exception):
    pass


def _steam_id(number):
    return (re.fullmatch(r'[0-9]{17}', number)
            and STEAM_ID_MIN <= int(number) < STEAM_ID_MIN + 2**32)


def _profile(value):
    value = value.strip()
    if _steam_id(value):
        return 'profiles', value
    try:
        url = urlparse(value)
        ending = re.fullmatch(r'/(profiles|id)/([A-Za-z0-9_-]{1,100})(?:/inventory)?/?', url.path)
        if url.scheme == 'https' and url.netloc.casefold() == 'steamcommunity.com' and ending:
            kind, name = ending.groups()
            if kind == 'id' or _steam_id(name):
                return kind, name
    except ValueError:
        pass
    raise InventoryError('请输入 SteamID64 数字或 Steam 社区的个人资料链接。')


def _get(api, path, **kwargs):
    try:
        response = api.get(path, **kwargs)
    except httpx.RequestError:
        raise InventoryError('Steam 社区暂时连不上，请稍后再查。') from None
    status = response.status_code
    if status in (401, 403):
        raise InventoryError('Steam 当前未公开此库存，或该账号不允许匿名查看。')
    if status == 429:
        raise InventoryError('Steam 正在限制库存查询频率，请稍后再试。')
    if status != 200:
        raise InventoryError(f'Steam 未返回可读的库存（HTTP {status}）。')
    return response


def _resolve(api, kind, name):
    if kind == 'profiles':
        return name
    page = _get(api, '/id/' + name).text
    for match in re.finditer(r'"steamid"\s*:\s*"([0-9]{17})"', page):
        if _steam_id(match[1]):
            return match[1]
    raise InventoryError('这个链接未读到 SteamID64。可改用数字 ID 或含数字 ID 的资料链接。')


def _read_page(api, steam_id, cursor):
    params = {'l': 'english', 'count': 2000}
    if cursor:
        params['start_assetid'] = cursor
    response = _get(api, f'/inventory/{steam_id}/730/2', params=params)
    try:
        data = response.json()
    except ValueError:
        raise InventoryError('Steam 返回了无法解析的库存。') from None
    if not isinstance(data, dict) or data.get('success') not in (1, True):
        raise InventoryError('Steam 没有返回可匿名读取的库存。')
    total = data.get('total_inventory_count')
    assets, descriptions = data.get('assets'), data.get('descriptions')
    if total == 0 and not assets and not data.get('more_items'):
        return [], [], total, ''
    if not isinstance(assets, list) or not isinstance(descriptions, list):
        raise InventoryError('Steam 库存格式有变化，无法核对完整数量。')
    if not data.get('more_items'):
        return assets, descriptions, total, ''
    following = str(data.get('last_assetid', ''))
    if not re.fullmatch(r'[0-9]{1,20}', following) or following == cursor:
        raise InventoryError('Steam 未提供有效的下一页位置。')
    return assets, descriptions, total, following


def _descriptor(row):
    return str(row.get('classid', '')), str(row.get('instanceid', '0'))


def read_inventory(reference, *, api=None):
    kind, name = _profile(reference)
    if api is None:
        with httpx.Client(base_url=STEAM, timeout=httpx.Timeout(12, connect=5), follow_redirects=False) as client:
            return _read_inventory(client, kind, name)
    return _read_inventory(api, kind, name)


def _read_inventory(api, kind, name):
    steam_id = _resolve(api, kind, name)
    counts, labels, assets_seen, cursors = Counter(), {}, set(), set()
    cursor = ''
    unreadable = 0
    warning = ''
    for page in range(MAX_PAGES):
        if page:
            time.sleep(1.1)
        try:
            assets, descriptions, total, following = _read_page(api, steam_id, cursor)
        except InventoryError as exc:
            if not page:
                raise
            warning = str(exc)
            break
        labels.update((_descriptor(row), row['market_hash_name']) for row in descriptions
                      if isinstance(row, dict) and isinstance(row.get('market_hash_name'), str)
                      and row['market_hash_name'])
        for asset in assets:
            if not isinstance(asset, dict):
                unreadable += 1
                continue
            asset_id = str(asset.get('assetid', ''))
            if asset_id in assets_seen:
                continue
            if not asset_id:
                unreadable += 1
                continue
            assets_seen.add(asset_id)
            label = labels.get(_descriptor(asset))
            amount = str(asset.get('amount', ''))
            if label and re.fullmatch(r'[1-9][0-9]{0,11}', amount):
                counts[label] += int(amount)
            else:
                unreadable += 1
        if not following:
            cursor = ''
            break
        if following in cursors:
            warning = 'Steam 重复返回了同一个翻页位置。'
            break
        cursors.add(following)
        cursor = following
    complete = not cursor and not warning and not unreadable and (
        type(total) is not int or len(assets_seen) >= total
    )
    return {
        'steam_id': steam_id, 'counts': dict(counts.most_common()), 'total': len(assets_seen),
        'complete': complete, 'warning': warning, 'read_at': int(time.time()),
    }

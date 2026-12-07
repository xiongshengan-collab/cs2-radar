import httpx

from names_zh import zh

OPEN_URL = 'https://open.steamdt.com'
BATCH_SIZE = 100
BATCH_INTERVAL = 62
CATALOG_INTERVAL = 86400


class SteamOpenError(Exception):
    def __init__(self, message, *, retryable=False, rate_limited=False):
        super().__init__(message)
        self.retryable = retryable
        self.rate_limited = rate_limited


def client(key):
    return httpx.Client(
        base_url=OPEN_URL, headers={'Authorization': 'Bearer ' + key.strip()},
        timeout=httpx.Timeout(40, connect=12), follow_redirects=False,
    )


def _request(api, method, path, **kwargs):
    try:
        reply = api.request(method, path, **kwargs)
    except httpx.RequestError:
        raise SteamOpenError('连接 SteamDT 开放平台失败，请检查本机网络。', retryable=True) from None
    status = reply.status_code
    if status == 429:
        raise SteamOpenError('SteamDT 接口达到调用限额。', rate_limited=True)
    if status in (401, 403):
        raise SteamOpenError(f'SteamDT 拒绝 API Key 或接口权限（HTTP {status}）。')
    if status != 200:
        raise SteamOpenError(f'SteamDT 开放平台返回 HTTP {status}。', retryable=status >= 500)
    try:
        body = reply.json()
    except ValueError:
        raise SteamOpenError('SteamDT 开放平台返回了无法读取的响应。') from None
    if not isinstance(body, dict):
        raise SteamOpenError('SteamDT 开放平台响应格式发生变化。')
    if body.get('success') is not True:
        message = str(body.get('errorMsg', '')).casefold()
        code = str(body.get('errorCode', ''))
        if code == '429' or any(word in message for word in (
            '限流', '频繁', '频率', '次数', '配额', 'rate limit', 'too many requests',
        )):
            raise SteamOpenError('SteamDT 接口达到调用限额。', rate_limited=True)
        if code == '4001' or any(word in message for word in ('app-key', 'api key', '权限')):
            raise SteamOpenError('SteamDT 拒绝 API Key 或接口权限。')
        if code == '4005' and path == '/open/cs2/v1/price/batch':
            # This response can clear on a later request with the same items.
            raise SteamOpenError('SteamDT 暂未返回批量报价（4005）。', retryable=True)
        code = code if code.isascii() and code.isdigit() and len(code) <= 6 else '未知'
        raise SteamOpenError(f'SteamDT 开放平台返回业务错误（代码 {code}）。')
    items = body.get('data')
    if not isinstance(items, list):
        raise SteamOpenError('SteamDT 开放平台没有返回预期的饰品列表。')
    return items


def catalog(api):
    items = {}
    for row in _request(api, 'GET', '/open/cs2/v1/base'):
        if not isinstance(row, dict):
            continue
        item = row.get('marketHashName')
        if isinstance(item, str) and item.strip():
            label = row.get('name')
            items[item] = label if isinstance(label, str) and label.strip() else zh(item)
    if not items:
        raise SteamOpenError('SteamDT 返回的饰品目录为空。')
    return items


def item_prices(api, name):
    return _request(api, 'GET', '/open/cs2/v1/price/single', params={'marketHashName': name})


def item_klines(api, name, platform, period):
    rows = _request(api, 'POST', '/open/cs2/item/v1/kline', json={
        'marketHashName': name, 'platform': platform, 'type': {'day': 2, 'week': 3}[period],
    })
    points = []
    for row in rows:
        if isinstance(row, list) and len(row) >= 5:
            timestamp, opening, close, high, low = row[:5]
            points.append(dict(timestamp=timestamp, open=opening, close=close, high=high, low=low))
    if rows and not points:
        raise ValueError('SteamDT 开放接口的日周线格式不符。')
    return {'points': points}


def batch_prices(api, names):
    if not 1 <= len(names) <= BATCH_SIZE:
        raise ValueError('批量报价请求需要 1 至 100 个饰品。')
    wanted = set(names)
    prices = {}
    for row in _request(
        api, 'POST', '/open/cs2/v1/price/batch', json={'marketHashNames': names},
    ):
        if not isinstance(row, dict):
            raise SteamOpenError('SteamDT 批量报价包含格式异常的饰品记录。')
        item = row.get('marketHashName')
        if isinstance(item, str) and item in wanted:
            quotes = row.get('dataList')
            if not isinstance(quotes, list):
                raise SteamOpenError('SteamDT 批量报价缺少平台列表，当前批次未计入进度。')
            prices.setdefault(item, []).extend(quotes)
    return prices

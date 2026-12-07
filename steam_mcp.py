import asyncio
import ipaddress
import json
import os
import subprocess
import time
from contextlib import asynccontextmanager
from functools import lru_cache

import httpx

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

MCP_URL = 'https://mcp.steamdt.com/mcp'
TOOLS = (
    'search_items', 'get_item_prices', 'get_item_average_price_7d',
    'get_item_kline', 'get_broad_index', 'get_broad_kline',
)


class MCPError(Exception):
    def __init__(self, message, *, retryable=False, blocked=False):
        super().__init__(message)
        self.retryable = retryable
        self.blocked = blocked


@lru_cache(maxsize=2)
def _windows_route(interface, minute):
    # Resolve via the selected interface's DNS to avoid virtual tunnel addresses.
    command = """
    $ErrorActionPreference = 'Stop'
    $nic = Get-NetIPConfiguration -InterfaceAlias $env:RADAR_ROUTE_INTERFACE
    $source = $nic.IPv4Address | Where-Object { -not $_.SkipAsSource } | Select-Object -First 1
    $dns = (Get-DnsClientServerAddress -InterfaceIndex $nic.InterfaceIndex -AddressFamily IPv4).ServerAddresses
    $remote = Resolve-DnsName -Name mcp.steamdt.com -Type A -DnsOnly -Server $dns |
        Where-Object { $_.Type -eq 'A' } | Select-Object -First 1
    ConvertTo-Json -Compress @($source.IPAddress, $remote.IPAddress)
    """
    try:
        result = subprocess.run(
            ['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', command],
            env={**os.environ, 'RADAR_ROUTE_INTERFACE': interface},
            capture_output=True, timeout=12, check=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        local, remote = (ipaddress.IPv4Address(ip) for ip in json.loads(result.stdout))
        if not remote.is_global:
            raise ValueError('virtual or private DNS answer')
    except (OSError, UnicodeError, ValueError, TypeError, subprocess.SubprocessError):
        raise MCPError('无法通过指定网卡解析 SteamDT 公网地址，请检查无线网络与 DNS。') from None
    return str(local), str(remote)


def _direct_client(local, remote, **kwargs):
    async def route_request(request):
        endpoint = httpx.URL(MCP_URL)
        if (request.url.scheme, request.url.host, request.url.port) != (
            endpoint.scheme, endpoint.host, endpoint.port
        ):
            raise MCPError('此直连配置仅允许访问 SteamDT 官方服务。')
        request.headers['Host'] = endpoint.host
        request.extensions['sni_hostname'] = endpoint.host
        request.url = request.url.copy_with(host=remote)

    return httpx.AsyncClient(
        **kwargs, trust_env=False, follow_redirects=False,
        transport=httpx.AsyncHTTPTransport(local_address=local, trust_env=False),
        event_hooks={'request': [route_request]},
    )


async def _list_tools(session):
    schemas = {}
    seen_cursors = set()
    cursor = None
    while True:
        page = await session.list_tools(cursor=cursor) if cursor else await session.list_tools()
        for tool in page.tools:
            if tool.name in schemas:
                raise MCPError('SteamDT MCP 返回了重复的工具名称。')
            schemas[tool.name] = tool.inputSchema
        cursor = page.nextCursor
        if not cursor:
            return schemas
        if cursor in seen_cursors:
            raise MCPError('SteamDT MCP 工具列表分页异常。')
        seen_cursors.add(cursor)


def search_arguments(schema, query):
    props = schema.get('properties', {})
    fields = [
        name for name in ('content', 'keyword', 'query', 'searchKeyword', 'searchText', 'search',
                          'itemName', 'name', 'marketHashName', 'q')
        if name in props and props[name].get('type', 'string') == 'string'
    ]
    required = schema.get('required', [])
    field = next((name for name in fields if name in required), fields[0] if fields else None)
    if field is None:
        raise MCPError('SteamDT 搜索参数发生变化，请查看 MCP 工具定义。')
    return {field: query}


def _service_error(data):
    summary = str(data).casefold()
    if any(word in summary for word in (
        '凭证', 'api key', 'api_key', 'app-key', 'unauthorized', 'forbidden',
    )):
        return MCPError('SteamDT 拒绝了凭证，请检查 API Key 和接口权限。', blocked=True)
    if any(word in summary for word in ('配额', '限流', 'rate limit', 'too many requests')):
        return MCPError('SteamDT 已达到调用配额，请等待配额恢复。', blocked=True)
    return MCPError('SteamDT 工具调用失败，请检查工具参数和接口权限。')


def _unwrap(data):
    while isinstance(data, dict):
        if data.get('success') is False or data.get('isError') is True:
            raise _service_error(data)
        market_fields = {
            'points', 'platforms', 'items', 'results', 'marketHashName', 'broadMarketIndex', 'avgPrice',
        }
        if 'data' in data and not market_fields.intersection(data) and (
            len(data) == 1 or 'success' in data or 'errorCode' in data
        ):
            data = data['data']
        elif set(data) == {'result'}:
            data = data['result']
        else:
            break
    return data


def _decode(result):
    data = getattr(result, 'structuredContent', None)
    texts = [block.text for block in result.content if block.type == 'text']
    if result.isError:
        raise _service_error((data, texts))
    if data is None:
        decoded = []
        for raw in texts:
            try:
                decoded.append(_unwrap(json.loads(raw)))
            except json.JSONDecodeError:
                decoded.append(raw)
        if not decoded:
            raise MCPError('SteamDT MCP 返回了空响应。')
        data = decoded[0] if len(decoded) == 1 else decoded
    return _unwrap(data)


def _request_error(exc):
    if isinstance(exc, MCPError):
        return exc
    children = getattr(exc, 'exceptions', ())
    if children:
        errors = [_request_error(child) for child in children]
        return next((error for error in errors if error.blocked),
                    next((error for error in errors if error.retryable), errors[0]))
    status = getattr(getattr(exc, 'response', None), 'status_code', None)
    if status in (401, 403):
        return MCPError(f'SteamDT 拒绝了凭证或权限（HTTP {status}）。', blocked=True)
    if status == 429:
        return MCPError('SteamDT 已达到调用配额（HTTP 429）。', blocked=True)
    if isinstance(exc, TimeoutError):
        return MCPError('SteamDT MCP 连接超时。', retryable=True)
    if status is not None:
        return MCPError(f'SteamDT MCP 请求失败（HTTP {status}）。',
                        retryable=status == 408 or 500 <= status < 600)
    error_type = type(exc).__name__
    return MCPError(f'SteamDT MCP 连接失败（{error_type}）。',
                    retryable=isinstance(exc, OSError) or error_type in {
                        'ConnectError', 'ConnectTimeout', 'ReadError', 'ReadTimeout',
                        'RemoteProtocolError', 'ClosedResourceError',
                    })


@asynccontextmanager
async def _session(key):
    options = {}
    interface = os.getenv('STEAMDT_WINDOWS_INTERFACE')
    if interface and os.name == 'nt':
        local, remote = await asyncio.to_thread(_windows_route, interface, int(time.monotonic() // 60))
        options['httpx_client_factory'] = lambda **kwargs: _direct_client(local, remote, **kwargs)
    async with streamablehttp_client(MCP_URL, headers={'Authorization': 'Bearer ' + key}, **options) as (
        read, write, *_,
    ):
        async with ClientSession(read, write) as session:
            await session.initialize()
            yield session


async def _call_tool(session, name, args, schemas, query=None):
    if name not in schemas:
        raise MCPError(f'SteamDT MCP 暂未提供 {name}。')
    schema = schemas[name]
    arguments = search_arguments(schema, query) if query is not None else args
    if not isinstance(arguments, dict):
        raise MCPError('工具参数必须是 JSON 对象。')
    props = schema.get('properties', {})
    required = set(schema.get('required', []))
    if not required.issubset(arguments) or (
        schema.get('additionalProperties') is not True and not set(arguments).issubset(props)
    ):
        raise MCPError('参数与 SteamDT 工具定义不符，请查看工具定义。')
    for field, value in arguments.items():
        choices = props.get(field, {}).get('enum')
        if choices is not None and value not in choices:
            raise MCPError(f'SteamDT 暂不支持所选的 {field}。')
    return _decode(await session.call_tool(name, arguments))


async def _run(key, name, args, schemas, query):
    async with _session(key) as session:
        if schemas is None:
            schemas = await _list_tools(session)
        if name is None:
            return schemas
        return await _call_tool(session, name, args, schemas, query)


def call(key, name=None, args=None, *, schemas=None, query=None):
    if not key or not key.strip():
        raise MCPError('请配置 SteamDT API Key。', blocked=True)
    if name is not None and name not in TOOLS:
        raise MCPError('未知的 SteamDT 工具。')
    try:
        return asyncio.run(asyncio.wait_for(
            _run(key.strip(), name, {} if args is None else args, schemas, query), timeout=40,
        ))
    except Exception as exc:
        raise _request_error(exc) from None


async def _run_klines(key, arguments, schemas):
    async with _session(key) as session:
        if schemas is None:
            schemas = await _list_tools(session)
        parallel = asyncio.Semaphore(4)
        rate = asyncio.Lock()

        async def request(args):
            async with parallel:
                async with rate:
                    await asyncio.sleep(.8)
                try:
                    return await asyncio.wait_for(
                        _call_tool(session, 'get_item_kline', args, schemas), timeout=18,
                    )
                except Exception as exc:
                    return _request_error(exc)

        return await asyncio.gather(*(request(args) for args in arguments))


def call_klines(key, arguments, schemas=None):
    if not key or not key.strip():
        raise MCPError('请配置 SteamDT API Key。', blocked=True)
    if not 1 <= len(arguments) <= 12:
        raise ValueError('每组日周线查询需要 1 至 12 项。')
    try:
        return asyncio.run(asyncio.wait_for(_run_klines(key.strip(), arguments, schemas), timeout=80))
    except Exception as exc:
        raise _request_error(exc) from None


def redact(data, key):
    if isinstance(data, dict):
        return {redact(field, key): redact(value, key) for field, value in data.items()}
    if isinstance(data, list):
        return [redact(value, key) for value in data]
    if isinstance(data, str) and key:
        return data.replace(key, '[已隐藏]')
    return data

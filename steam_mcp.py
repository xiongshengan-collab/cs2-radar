import asyncio,json,re
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client
EXPECTED={'get_item_prices','get_item_average_price_7d','get_item_kline','get_broad_index','get_broad_kline'}
class MCPError(Exception): pass
async def _run(key, name=None, args=None):
    if not key: raise MCPError('请在本机输入 API Key')
    try:
        async with streamablehttp_client('https://mcp.steamdt.com/mcp',headers={'Authorization':'Bearer '+key}) as (read,write,*_):
            async with ClientSession(read,write) as session:
                await session.initialize()
                tools=[]; cursor=None
                while True:
                    page=await session.list_tools(cursor=cursor) if cursor else await session.list_tools()
                    tools.extend(page.tools);cursor=page.nextCursor
                    if not cursor: break
                schemas={t.name:t.inputSchema for t in tools}
                if not EXPECTED.issubset(schemas): raise MCPError('缺少必要工具：'+', '.join(sorted(EXPECTED-set(schemas))))
                if len(schemas)!=len(tools): raise MCPError('服务端返回重复工具名称')
                if name is None:return schemas
                if name not in schemas or name not in EXPECTED | {'search_items'}:raise MCPError('未知或未授权工具')
                schema=schemas[name];props=schema.get('properties',{});args=args or {}
                # Do not guess required arguments or enum values.
                if any(k not in props for k in args) or any(k not in args for k in schema.get('required',[])):
                    raise MCPError('参数与服务端定义不符，请查看工具定义：'+json.dumps(schema,ensure_ascii=False))
                result=await session.call_tool(name,args)
                data=getattr(result,'structuredContent',None)
                if data is None:
                    texts=[c.text for c in result.content if c.type=='text']; raw='\n'.join(texts)
                    try:data=json.loads(raw)
                    except ValueError:data=raw
                if result.isError or (isinstance(data,dict) and data.get('success') is False):raise MCPError(str(data).replace(key,'[已隐藏]'))
                return data
    except MCPError:raise
    except Exception as e:
        def details(exc):
            children=getattr(exc,'exceptions',None)
            if children:
                return ' | '.join(details(c) for c in children)
            response=getattr(exc,'response',None)
            if response is not None:
                return type(exc).__name__+' HTTP '+str(response.status_code)
            msg=str(exc).replace(key,'[已隐藏]')
            msg=re.sub(r'(?i)Bearer\s+[^\s,;]+','Bearer [已隐藏]',msg)
            return type(exc).__name__+': '+msg[:500]
        raise MCPError('MCP 请求失败：'+details(e)) from None

def call(key,name=None,args=None):return asyncio.run(asyncio.wait_for(_run(key,name,args),60))

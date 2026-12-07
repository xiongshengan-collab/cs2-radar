import hmac
import json
import os
import sqlite3
import time
from pathlib import Path

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from dashboard_view import show_alert_status, show_alerts, show_brand, show_navigation, show_public_inventory, show_style
from inventory_view import purchase_form, show_inventory
from market_overview_view import show_market_overview
from market_signals import trend
from market_view import show_market_scan
from market_volume_view import show_volume
from names_zh import DEFAULT_ITEM, extract, resolve, search_candidates, zh
from radar_core import broad_index, candles, flow_changes, history, indicators, quotes, save, score
from steam_mcp import TOOLS, MCPError, call, redact

PLATFORMS = {
    'BUFF': 'BUFF', 'YOUPIN': '悠悠有品', 'C5': 'C5', 'HALOSKINS': 'Halo 饰品',
    'STEAM': 'Steam 市场', 'ALL': '全平台综合 K 线',
}
TOOL_LABELS = dict(zip(TOOLS, ('搜索饰品', '平台报价', '七日均价', '饰品 K 线', '大盘指数', '大盘 K 线')))
TZ = 'Asia/Shanghai'


def setting(name):
    try:
        value = st.secrets.get(name, '')
    except Exception:
        value = ''
    return str(value or os.getenv(name, ''))


def desktop_auto_login():
    if (os.name != 'nt' or os.getenv('CS2_RADAR_DESKTOP_LOGIN') != '1'
            or st.get_option('server.address') != '127.0.0.1'
            or st.get_option('server.port') != 8501):
        return False
    headers = st.context.headers
    host = headers.get('Host')
    return host in ('127.0.0.1:8501', 'localhost:8501') and headers.get('Origin') == f'http://{host}'


def search_items(key, query, schemas=None):
    return extract(call(key, 'search_items', schemas=schemas, query=query))


def item_candles(key, name, platform, period, schemas):
    return indicators(candles(call(key, 'get_item_kline', {
        'marketHashName': name, 'granularity': period, 'platform': platform, 'recentPoints': 100,
    }, schemas=schemas)))


def show_diagnostics(key):
    with st.expander('MCP 工具诊断'):
        if st.button('获取工具定义'):
            try:
                st.session_state.schemas = call(key)
            except MCPError as exc:
                st.error(str(exc))
        if 'schemas' in st.session_state:
            st.json(redact(st.session_state.schemas, key))
        tool = st.selectbox('工具', TOOLS, format_func=TOOL_LABELS.get)
        raw = st.text_area('参数（JSON）', '{}')
        if st.button('调用工具'):
            try:
                st.json(redact(call(key, tool, json.loads(raw)), key))
            except json.JSONDecodeError:
                st.error('请输入有效的 JSON 参数。')
            except MCPError as exc:
                st.error(str(exc))


def scan_items(key, names, found, platform, period='day'):
    schemas = call(key)
    details = {}
    errors = []
    blocked = False

    for entered in names:
        matches = found

        def lookup(text):
            nonlocal matches
            matches = search_items(key, text, schemas)
            return matches

        try:
            name = entered if entered in found else resolve(entered, search=lookup)
        except (ValueError, MCPError) as exc:
            errors.append(f'{entered} · {exc}')
            if isinstance(exc, MCPError) and exc.blocked:
                blocked = True
                break
            continue
        if name in details:
            continue

        detail = {'label': matches.get(name, zh(name)), 'quotes': None, 'candles': None,
                  'quote': None, 'history': pd.DataFrame(), 'changes': {}}
        details[name] = detail
        try:
            prices = quotes(call(key, 'get_item_prices', {'marketHashName': name}, schemas=schemas))
            detail['quotes'] = prices
            row = prices.loc[prices.platform == platform]
            detail['quote'] = row.iloc[-1] if not row.empty else None
            try:
                save(name, prices)
                if platform != 'ALL':
                    history_frame = history(name, platform)
                    detail['history'] = history_frame
                    detail['changes'] = flow_changes(history_frame, detail['quote'])
            except sqlite3.Error:
                errors.append(f'{detail["label"]} · SQLite 写入或读取失败，请检查数据库目录。')
        except (ValueError, MCPError) as exc:
            errors.append(f'{detail["label"]} · 报价查询失败（{exc}）')
            if isinstance(exc, MCPError) and exc.blocked:
                detail['weekly_blocked'] = True
                blocked = True
                break

        try:
            detail['candles'] = item_candles(key, name, platform, period, schemas)
        except (ValueError, MCPError) as exc:
            errors.append(f'{detail["label"]} · 日线查询失败（{exc}）')
            if isinstance(exc, MCPError) and exc.blocked:
                detail['weekly_blocked'] = True
                blocked = True
                break

    market = None
    if details and not blocked:
        try:
            market = broad_index(call(key, 'get_broad_index', schemas=schemas))
        except (ValueError, MCPError) as exc:
            errors.append(f'大盘趋势缺失（{exc}）')
    broad_delta = market['delta'] if market and market['fresh'] else None

    results = []
    for detail in details.values():
        frame = detail['candles']
        quote = detail['quote']
        # Wait for item data before attaching the market's directional score.
        has_candles = frame is not None and not frame.empty
        has_quote = quote is not None and quote.valid
        trend = broad_delta if has_candles or has_quote else None
        up, down, coverage, rules = score(
            frame if has_candles else pd.DataFrame(), detail['changes'],
            spread=quote.spread if has_quote else None, broad_delta=trend,
        )
        detail['rules'] = rules
        results.append({
            '饰品': detail['label'], '上涨观察分': up, '下跌观察分': down,
            '覆盖分（满分100）': coverage, '收盘价': frame.c.iloc[-1] if has_candles else None,
        })
    return platform, period, results, details, market, errors


def chart_candles(frame, key):
    chart_time = frame.t.dt.tz_convert(TZ).dt.tz_localize(None)
    fig = go.Figure(go.Candlestick(x=chart_time, open=frame.o, high=frame.h, low=frame.l,
                                   close=frame.c, name='K 线'))
    overlays = {
        'MA5': 'MA5', 'MA10': 'MA10', 'MA20': 'MA20 / 布林中轨', 'MA60': 'MA60',
        'UPPER': '布林上轨', 'LOWER': '布林下轨', 'SUPPORT': '支撑位', 'RESIST': '压力位',
    }
    for field, label in overlays.items():
        if frame[field].notna().any():
            fig.add_scatter(x=chart_time, y=frame[field], name=label, mode='lines')
    for signal, label, symbol, color in (
        ('MACD_UP', 'MACD 金叉', 'triangle-up', '#d14343'),
        ('MACD_DOWN', 'MACD 死叉', 'triangle-down', '#16806c'),
    ):
        hits = frame[signal]
        if hits.any():
            fig.add_scatter(x=chart_time[hits], y=frame.c[hits], name=label, mode='markers',
                            marker={'symbol': symbol, 'color': color, 'size': 11})
    fig.update_layout(xaxis_rangeslider_visible=False, xaxis_title='北京时间')
    st.plotly_chart(fig, use_container_width=True, key=key)


def show_quotes(frame, quote, changes):
    if frame is None or frame.empty:
        st.info('暂无平台报价。')
        return
    rows = frame.copy()
    rows['platform'] = rows['platform'].map(lambda code: PLATFORMS.get(code, code))
    rows['updateTime'] = pd.to_datetime(rows['updateTime'], unit='s', utc=True).dt.tz_convert(TZ)
    rows.loc[~rows['valid'], ['sellPrice', 'sellCount']] = None
    rows.loc[~rows['bid_valid'], 'biddingCount'] = None
    rows.loc[~rows['bid_valid'] | (rows['biddingCount'] == 0), 'biddingPrice'] = None
    fields = {
        'platform': '平台', 'sellPrice': '在售价', 'sellCount': '在售量', 'biddingPrice': '求购价',
        'biddingCount': '接口求购量', 'effective_demand': '近价求购参考量',
        'updateTime': '更新时间（北京时间）', 'spread': '价差 %',
        'demand_ratio': '近价求购 ÷ 在售量', 'status': '报价状态',
    }
    st.dataframe(rows[list(fields)].rename(columns=fields), hide_index=True)
    st.caption('求购价低于最低在售价的幅度在 5% 以内时，才采用接口求购数量。平台分档数量需在挂单页核对。')
    if quote is None or not quote.valid:
        return
    if not changes:
        st.info('当前平台尚无可比较的 1 小时或 24 小时历史快照。')
        return

    table = []
    for hours in (1, 24):
        change = changes.get(hours, {})
        alerts = change.get('alerts')
        table.append({
            '比较窗口': f'{hours} 小时', '实际间隔（小时）': change.get('elapsed_hours'),
            '在售变化（件）': change.get('supply'), '近价求购变化（件）': change.get('demand'),
            '在售变化 %': change.get('supply_pct'), '近价求购变化 %': change.get('demand_pct'),
            '在售价变化 %': change.get('price_pct'),
            '供需预警': '、'.join(alerts) if alerts else ('无' if change else '历史不足'),
        })
    st.dataframe(pd.DataFrame(table), hide_index=True)


def show_market(market):
    if market is None:
        return
    change = market['delta']
    timestamp = market['timestamp']
    latest = pd.to_datetime(timestamp, unit='s', utc=True).tz_convert(TZ) if timestamp else None
    difference = f'{change:+,.2f} 点' if change is not None else '暂无变化值'
    st.metric('CS2 大盘指数', f'{market["index"]:,.2f}', difference)
    st.caption(f'较昨日变化 · 更新于 {latest:%Y-%m-%d %H:%M}（北京时间）'
               if latest else '较昨日变化 · 更新时间缺失')
    if not market['fresh']:
        st.info('大盘数据的更新时间无效或过期，大盘项暂无评分。')


def show_scan(scan, fee, key):
    platform, _, results, details, market, errors = scan
    st.caption(f'查询结果 · {PLATFORMS[platform]} · 最新 K 线可能仍在形成')
    for error in errors:
        st.warning(error)
    if not results:
        return
    show_market(market)
    table = pd.DataFrame(results).sort_values('上涨观察分', ascending=False, kind='stable')
    st.dataframe(table, hide_index=True)
    st.download_button('导出结果', table.to_csv(index=False).encode('utf-8-sig'), 'scan.csv')

    name = st.selectbox('查看详情', list(details), format_func=lambda item: details[item]['label'])
    detail = details[name]
    st.caption(f'Steam 市场名 · {name}')
    purchase_form(name, detail['label'], platform if platform != 'ALL' else '未指定', 'single')
    show_quotes(detail['quotes'], detail['quote'], detail['changes'])
    frame = detail['candles']
    st.subheader('日线')
    if frame is None or frame.empty:
        st.info('暂无可用日线。')
    else:
        discarded = frame.attrs.get('discarded', 0)
        if discarded:
            st.caption(f'已跳过 {discarded} 条无效或重复的 K 线记录。')
        chart_candles(frame, 'item_candles')
    weekly = show_weekly(key, name, platform) if not detail.get('weekly_blocked') else None
    observed = time.time()
    technical = {p: trend(series, p, observed) for p, series in (('day', frame), ('week', weekly))
                 if series is not None and not series.empty}
    show_volume(name, 'single', technical)
    if frame is not None and not frame.empty:
        for fields in (['MACD', 'DEA', 'HIST'], ['RSI'], ['K', 'D', 'J']):
            if frame[fields].notna().any().any():
                st.line_chart(frame.set_index('t')[fields])
        st.write('手续费后保本卖价（以 K 线收盘价为成本）', round(frame.c.iloc[-1] / (1 - fee), 2))

    rules = pd.DataFrame(detail['rules'], columns=['指标', '权重', '上涨条件', '下跌条件'])
    for field in ('上涨条件', '下跌条件'):
        rules[field] = rules[field].map({True: '满足', False: '未满足'}).fillna('数据不足')
    st.dataframe(rules, hide_index=True)
    history_frame = detail['history']
    if not history_frame.empty:
        history_frame = history_frame.assign(
            t=pd.to_datetime(history_frame.t, unit='s', utc=True).dt.tz_convert(TZ)
        )
        st.line_chart(history_frame.set_index('t')[['supply', 'demand']].rename(
            columns={'supply': '在售量', 'demand': '求购量'}
        ))


def show_weekly(key, name, platform):
    st.subheader('周线')
    weekly = st.session_state.setdefault('weekly_charts', {})
    identity = (name, platform)
    retry = identity in weekly and isinstance(weekly[identity], str) and st.button('重试周线')
    if identity not in weekly or retry:
        try:
            with st.spinner('正在查询周线…'):
                weekly[identity] = item_candles(key, name, platform, 'week', None)
        except (ValueError, MCPError) as exc:
            weekly[identity] = str(exc)
    frame = weekly[identity]
    if isinstance(frame, str):
        st.warning(frame)
    elif frame.empty:
        st.info('暂无可用周线。')
    else:
        chart_candles(frame, 'item_weekly')
        return frame


st.set_page_config(page_title='CS2 短线雷达', page_icon=str(Path(__file__).with_name('radar.ico')), layout='wide')
show_style()
show_brand()

password = setting('APP_PASSWORD')
key = setting('STEAMDT_API_KEY').strip()
if not password:
    st.warning('请在 Streamlit Secrets 配置 APP_PASSWORD 和 STEAMDT_API_KEY。')
    st.stop()
if not st.session_state.get('authenticated') and not desktop_auto_login():
    with st.form('login'):
        entered = st.text_input('私人访问密码', type='password')
        if st.form_submit_button('登录'):
            if hmac.compare_digest(entered.encode(), password.encode()):
                st.session_state.authenticated = True
                st.rerun()
            st.error('密码错误')
    st.stop()
if not key:
    st.warning('请在 Streamlit Secrets 配置 STEAMDT_API_KEY。')
    st.stop()

page = show_navigation()
view = st.query_params.get('view', 'market')
scan_platforms = {'YOUPIN': PLATFORMS['YOUPIN'], **{k: v for k, v in PLATFORMS.items() if k != 'ALL'}}
if page == '买卖提醒':
    show_alerts(scan_platforms)
    st.stop()
show_alert_status()
if page == '市场局势':
    show_market_overview(key, scan_platforms)
    st.stop()
if page == '公开库存核对':
    show_public_inventory()
    st.stop()
if page == '我的库存':
    show_inventory(key, scan_platforms)
    st.stop()
if page == '全盘扫描':
    show_market_scan(key, scan_platforms, mobile=view == 'mobile')
    st.caption('买入和出手分为规则观察分，尚未回测。报价与挂单量随市场变化。')
    st.stop()

show_diagnostics(key)
platform = st.sidebar.selectbox('平台', list(PLATFORMS), format_func=PLATFORMS.get)
fee = st.sidebar.number_input('卖出手续费 %', 0., 30., 2.5) / 100
keyword = st.text_input('中文饰品搜索（也支持英文）')
if st.button('搜索饰品'):
    st.session_state.found = {}
    st.session_state.pop('selected_items', None)
    if not keyword.strip():
        st.info('请输入饰品名称或关键词。')
    else:
        try:
            st.session_state.found = search_candidates(keyword, lambda text: search_items(key, text))
            if not st.session_state.found:
                st.info('未找到匹配饰品，请尝试缩短关键词。')
        except MCPError as exc:
            st.error(str(exc))

found = st.session_state.get('found', {})
selected = st.multiselect(
    '选择搜索结果（最多 10 件）', list(found),
    format_func=lambda name: f'{found[name]} · {name}' if found[name] != name else name,
    max_selections=10, key='selected_items',
) if found else []
raw_names = st.text_area('监控饰品（每行一个完整中文或英文名称）', zh(DEFAULT_ITEM))
names = selected or list(dict.fromkeys(line.strip() for line in raw_names.splitlines() if line.strip()))
if st.button('查询 / 扫描'):
    st.session_state.pop('scan', None)
    st.session_state.pop('weekly_charts', None)
    if not names:
        st.info('请选择搜索结果，或输入至少一件完整名称。')
    elif len(names) > 10:
        st.warning('一次最多查询 10 件饰品。')
    else:
        try:
            with st.spinner('正在查询 SteamDT 行情…'):
                st.session_state.scan = scan_items(key, names, found, platform)
        except MCPError as exc:
            st.error(str(exc))

if 'scan' in st.session_state and st.session_state.scan[1] == 'day':
    show_scan(st.session_state.scan, fee, key)
if st.button('查询大盘原始数据'):
    try:
        st.json(redact(call(key, 'get_broad_index'), key))
    except MCPError as exc:
        st.error(str(exc))
st.caption('评分规则尚未回测。Streamlit 云端本地磁盘的快照可能丢失。')

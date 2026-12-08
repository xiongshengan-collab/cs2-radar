import sqlite3
import time
from datetime import datetime
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import streamlit as st

from market_overview import entry_view, index_trend, market_sample
from market_scan import progress
from market_signals import TIMEFRAMES
from radar_core import broad_index, candles
from steam_mcp import MCPError, call


def _number(value, suffix='%'):
    return '—' if value is None else f'{value:+.2f}{suffix}'


@st.cache_data(ttl=900, max_entries=8, show_spinner=False)
def _definitions(key):
    try:
        return call(key), ''
    except MCPError as exc:
        return {}, str(exc)


@st.cache_data(ttl=600, max_entries=4, show_spinner=False)
def _index(key):
    schemas, error = _definitions(key)
    if error:
        return None, error
    try:
        index = broad_index(call(key, 'get_broad_index', schemas=schemas))
    except (MCPError, ValueError) as exc:
        return None, str(exc)
    delta = index['delta']
    previous = index['index'] - delta if delta is not None else None
    index['change_pct'] = 100 * delta / previous if previous is not None and previous > 0 else None
    return index, ''


@st.cache_data(ttl=1800, max_entries=8, show_spinner=False)
def _index_history(key, period):
    label, _ = TIMEFRAMES[period]
    schemas, error = _definitions(key)
    if error:
        return {'side': 'missing', 'evidence': f'{label}暂不可用。{error}'}
    try:
        data = call(key, 'get_broad_kline', {'granularity': period}, schemas=schemas)
        return index_trend(candles(data), period, time.time())
    except (MCPError, ValueError) as exc:
        return {'side': 'missing', 'evidence': f'{label}暂不可用。{exc}'}


def _show_trend(trends):
    with st.expander('大盘日周线'):
        period = st.radio('查看周期', list(TIMEFRAMES), format_func=lambda key: TIMEFRAMES[key][0], horizontal=True)
        trend = trends[period]
        st.write(trend['evidence'])
        chart = trend.get('chart')
        if chart is not None and not chart.empty:
            chart = chart.assign(t=chart.t.dt.tz_convert('Asia/Shanghai').dt.tz_localize(None))
            st.line_chart(chart.rename(columns={'c': '指数收盘'}), x='t', y=['指数收盘', 'MA5', 'MA10'],
                          x_label='北京时间', y_label='指数')


def _show_sectors(sectors, sample, platform, hours):
    st.markdown('#### 板块异动')
    st.caption(f'{hours} 小时可比样本 {sample["n"]:,} 款 · 当前有效报价 {sample["total"]:,} 款 · 覆盖 {sample["coverage"]:.0%}')
    if not sample['n']:
        st.info('这个时间窗口暂无能配对的报价。' + ('可以切到 1 小时查看盘中样本。' if hours == 24 else '等下一批报价入库。'))
        return
    if not any(data['labels'] for data in sectors.values()):
        st.info('当前样本没有确认的板块异动。')
    sorted_sectors = sorted(
        sectors, key=lambda sector: (bool(sectors[sector]['labels']), sectors[sector]['enough'],
                                     abs(sectors[sector]['relative'] or 0), sectors[sector]['n']),
        reverse=True,
    )
    rows = []
    for sector in sorted_sectors:
        data = sectors[sector]
        label = ' · '.join(data['labels']) or ('暂未确认异动' if data['enough'] else '样本不足')
        rows.append({
            '板块': sector, '状态': label, '可比 / 有效': f'{data["n"]} / {data["total"]}',
            '上涨占比': '—' if data['up'] is None else f'{data["up"]:.0%}',
            '在售价中位变化': _number(data['median']), '相对同平台样本': _number(data['relative'], ' 个百分点'),
            '承接 / 抛压 / 可比盘口': f'{data["support"]} / {data["pressure"]} / {data["order_n"]}',
        })
    st.dataframe(rows, hide_index=True)
    available = [sector for sector in sorted_sectors if sectors[sector]['moves']]
    sector = st.selectbox('查看板块里的具体饰品', available)
    data = sectors[sector]
    kind = st.radio('查看依据', ['全部样本', '承接迹象', '抛压迹象'], horizontal=True, key='overview_evidence')
    matched = [row for row in data['moves'] if kind == '全部样本' or row['kind'] == kind]
    if not matched:
        st.info('所选板块暂无这种挂单迹象。')
    else:
        shown = sorted(matched, key=lambda row: (bool(row['kind']), abs(row['price_pct'])), reverse=True)[:12]
        st.dataframe([{
            '饰品': row['label'], '在售价变化': _number(row['price_pct']), '在售变化': f'{row["supply_delta"]:+d}',
            '近价求购变化': '—' if row['demand_delta'] is None else f'{row["demand_delta"]:+d}',
            '观察': row['kind'] or '报价变化',
        } for row in shown], hide_index=True)
        by_item = {row['item']: row['label'] for row in shown}
        item = st.selectbox('复核单品详情', list(by_item), index=None, format_func=by_item.get)
        if item:
            st.link_button('去全盘雷达看这件饰品', '?' + urlencode({'view': 'market', 'platform': platform, 'item': item}))
    st.caption('挂单变化可能来自新增或撤单。样本按同平台、同外观比较，涨跌以 ±0.5% 为界。')


@st.fragment(run_every=60)
def show_market_overview(key, platforms):
    st.subheader('市场局势')
    platform = st.selectbox('板块样本平台', list(platforms), format_func=platforms.get, key='overview_platform')
    st.link_button('查看龙头与未拉升观察', '?' + urlencode({'view': 'market', 'platform': platform, 'board': 'rotation'}))
    try:
        scan = progress(platform)
    except sqlite3.Error:
        st.error('暂时无法读取扫描进度。')
        return
    if scan is None or scan['state'] == 'paused':
        st.warning(scan['note'] if scan and scan['note'] else '所选平台的扫描当前未运行。')
        st.link_button('打开全盘扫描', '?' + urlencode({'view': 'market', 'platform': platform}))
    if st.button('更新大盘', key='refresh_market_overview'):
        _index.clear(key)
        _index_history.clear(key, 'day')
        _index_history.clear(key, 'week')
        _definitions.clear(key)
    with st.spinner('正在核对 SteamDT 大盘数据…'):
        index, error = _index(key)
        trends = {period: _index_history(key, period) for period in TIMEFRAMES}
    now = time.time()
    try:
        daily, day_sectors = market_sample(platform, 24, now)
        hourly, hour_sectors = market_sample(platform, 1, now)
    except sqlite3.Error:
        st.error('暂时无法读取本地板块样本。')
        return
    action, why = entry_view(index, trends, daily, now)
    with st.container(border=True):
        st.markdown(f'#### {action}')
        st.write(why)
        if error:
            st.caption(error)
        if index:
            quoted = datetime.fromtimestamp(index['timestamp'], ZoneInfo('Asia/Shanghai')).strftime('%m-%d %H:%M') if index['timestamp'] else '时间缺失'
            st.caption(f'SteamDT 大盘 {index["index"]:,.2f} 点 · 较昨日 {_number(index["change_pct"])} · 北京时间 {quoted}')
        state = {'buy': '偏强', 'sell': '偏弱', 'neutral': '震荡', 'missing': '待确认'}
        st.caption(f'日线 {state[trends["day"]["side"]]} · 周线 {state[trends["week"]["side"]]} · 同平台 24 小时可比 {daily["n"]:,} 款')
    _show_trend(trends)
    hours = st.radio('板块对比周期', [1, 24], index=int(daily['enough']), format_func=lambda value: f'{value} 小时',
                     horizontal=True, key=f'overview_window_{platform}')
    _show_sectors(day_sectors if hours == 24 else hour_sectors, daily if hours == 24 else hourly, platform, hours)
    with st.expander('板块口径'):
        st.write('按当前有效的非暗金最佳外观汇总刀具、手套和枪械。板块及相对强弱均按所选平台报价样本计算。')
        st.write('板块须至少有 8 款可比饰品，覆盖同板块当前有效报价的 20%。承接要求价格平稳、在售减少且近价求购增加。')
        st.write('承接或抛压集中还要求至少 6 款有可比盘口，其中至少 3 款且占四分之一出现同向迹象。')

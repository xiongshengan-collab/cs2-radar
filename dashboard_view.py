import sqlite3
import time
from base64 import b64encode
from datetime import datetime
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo

import streamlit as st
from PIL import Image

from market_alerts import latest_alerts, latest_exit_alerts, push_key, send_wechat
from market_scan import position_results, population_info
from market_signals import ACTION_QUOTE_AGE
from names_zh import zh
from public_inventory import InventoryError, read_inventory
from steam_watch import monitored_positions
from trade_plan import BUY_STRONG, trade_plan

STYLE = """
<style>
.stApp [data-testid="stMainBlockContainer"] { max-width: 1180px; padding: 3.4rem 2rem 3rem; }
.radar-brand { display:flex; align-items:center; gap:.68rem; }
.radar-brand img { width:2.7rem; height:2.7rem; }
.stApp .radar-brand h1 {font-size:clamp(1.46rem,2.3vw,1.92rem); line-height:1.3; letter-spacing:-.04em; margin:0; padding:0; }
.stApp h2, .stApp h3 { letter-spacing: -.035em; }
.st-key-scan_board [role="radiogroup"] {
    gap: .3rem; border-bottom: 1px solid color-mix(in srgb,currentColor 14%,transparent);
    padding: 0 0 .44rem;
}
.st-key-scan_board [role="radiogroup"] label {
    margin: 0; padding: .32rem .54rem; border-radius: 7px;
}
.st-key-scan_board [role="radiogroup"] label:has(input:checked) {
    background: color-mix(in srgb,currentColor 10%,transparent);
}
.st-key-radar_nav [role="radiogroup"] { display:flex; gap:.25rem; padding:.28rem; width:fit-content;
    max-width:100%; border-radius:12px; border:1px solid color-mix(in srgb,currentColor 14%,transparent);
    background:color-mix(in srgb,currentColor 3%,transparent); }
.st-key-radar_nav [role="radiogroup"] label { position:relative; margin:0; border-radius:8px; padding:.41rem .9rem;
    min-height:2.35rem; display:flex; align-items:center; justify-content:center; cursor:pointer; }
.st-key-radar_nav [role="radiogroup"] label>div:first-child:not([data-testid]) { position:absolute; opacity:0; width:1px; height:1px; }
.st-key-radar_nav [role="radiogroup"] label:has(input:checked) { background:var(--st-secondary-background-color,#223342);
    box-shadow:inset 0 -2px #45bfa4; font-weight:600; }
.st-key-radar_nav [role="radiogroup"] label:focus-within { outline:2px solid #45bfa4; outline-offset:1px; }
.st-key-radar_nav [role="radiogroup"] label p { margin:0; }
.radar-cards { display: grid; grid-template-columns: repeat(auto-fit,minmax(min(100%,290px),1fr)); gap: .8rem; }
.radar-card {
    padding: 1rem 1.15rem; border: 1px solid color-mix(in srgb,currentColor 17%,transparent);
    background: color-mix(in srgb,currentColor 3%,transparent);
    border-radius: 14px; min-width: 0;
}
.radar-card-top { display: flex; align-items: flex-start; justify-content: space-between; gap: 1rem; }
.radar-card-top strong { overflow-wrap: anywhere; line-height: 1.45; }
.radar-card-top span { flex: 0 0 auto; font-variant-numeric: tabular-nums; font-size: .82rem;
    padding: .18rem .5rem; border: 1px solid currentColor; border-radius: 6px; }
.radar-buy span { color: #007456; }
.radar-sell span { color: #a05012; }
@media (prefers-color-scheme: dark) {
    .radar-buy span { color: #78ddbc; }
    .radar-sell span { color: #f9bb81; }
}
.radar-card p { margin: .62rem 0 .24rem; font-size: .9rem; }
.radar-card small { opacity: .8; }
.st-key-scan_metrics [data-testid="stMetric"] {
    padding: .65rem .85rem; border: 1px solid color-mix(in srgb,currentColor 15%,transparent);
    border-radius: 12px;
}
.st-key-scan_metrics [data-testid="stMetricValue"] { font-variant-numeric: tabular-nums; }
@media (max-width: 640px) {
    .stApp [data-testid="stMainBlockContainer"] { padding: 3.15rem .88rem 2rem; }
    .radar-brand img { width:2rem; height:2rem; }
    .st-key-radar_nav [role="radiogroup"] { width:100%; display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:.08rem; }
    .st-key-radar_nav [role="radiogroup"] label { padding:.35rem .04rem; min-width:0; min-height:2.5rem; }
    .st-key-radar_nav [role="radiogroup"] label p { font-size:.82rem; text-align:center; }
    .stApp [role="radiogroup"] { flex-wrap: wrap; }
    .stApp input, .stApp textarea { font-size: 16px; }
    .st-key-scan_controls [data-testid="stHorizontalBlock"] {
        display: grid; grid-template-columns: minmax(0,1fr) minmax(7rem,auto); align-items: end; gap: .45rem;
    }
    .st-key-scan_controls [data-testid="stColumn"] { width: auto !important; min-width: 0 !important; }
    .st-key-scan_metrics [data-testid="stHorizontalBlock"] { display: grid; grid-template-columns: repeat(3,minmax(0,1fr)); gap: .35rem; }
    .st-key-scan_metrics [data-testid="stColumn"] { width: auto !important; min-width: 0 !important; }
    .st-key-scan_metrics [data-testid="stMetric"] { padding: .42rem; }
    .st-key-scan_metrics [data-testid="stMetricValue"] { font-size: 1.25rem; }
    .st-key-scan_metrics [data-testid="stMetricLabel"] p { font-size: .7rem; white-space: normal; }
}
</style>
"""


def show_style():
    st.markdown(STYLE, unsafe_allow_html=True)


@lru_cache(maxsize=1)
def _brand_icon():
    with Image.open(Path(__file__).with_name('radar.ico')) as icon:
        icon.thumbnail((88, 88))
        buffer = BytesIO()
        icon.save(buffer, format='PNG')
    return b64encode(buffer.getvalue()).decode('ascii')


def show_brand():
    st.markdown(
        f'<div class="radar-brand"><img src="data:image/png;base64,{_brand_icon()}" alt="">'
        '<h1>CS2 短线雷达</h1></div>', unsafe_allow_html=True,
    )


ROUTES = {'market': '全盘扫描', 'overview': '市场局势', 'item': '饰品查询', 'alerts': '买卖提醒',
          'inventory': '我的库存', 'public': '公开库存核对'}


def show_navigation():
    route = st.query_params.get('view', 'market')
    page = ROUTES.get('market' if route == 'mobile' else route, ROUTES['market'])
    if st.session_state.get('navigation_route') != route or 'radar_page' not in st.session_state:
        st.session_state.radar_page = page
        st.session_state.navigation_route = route
    if route == 'mobile':
        st.session_state.mobile_layout = True

    def change_page():
        target = next(key for key, label in ROUTES.items() if label == st.session_state.radar_page)
        if target == 'market' and st.session_state.get('mobile_layout'):
            target = 'mobile'
        st.query_params.from_dict({'view': target})
        st.session_state.navigation_route = target

    short = {'全盘扫描': '全盘', '市场局势': '局势', '饰品查询': '查询', '买卖提醒': '提醒',
             '我的库存': '持仓', '公开库存核对': '查库存'}
    with st.container(key='radar_nav'):
        return st.radio('雷达功能', list(ROUTES.values()), format_func=short.get,
                        key='radar_page', on_change=change_page, horizontal=True, label_visibility='collapsed')


def _time(timestamp):
    return datetime.fromtimestamp(timestamp, ZoneInfo('Asia/Shanghai')).strftime('%m-%d %H:%M')


@st.fragment(run_every=12)
def show_alert_status():
    try:
        rows = latest_alerts()
    except sqlite3.Error:
        return
    if not rows:
        return
    newest = rows[0]
    seen = st.session_state.get('last_seen_buy_alert', 0)
    unread = [row for row in rows if row['id'] > seen and row.get('is_current')]
    if unread:
        st.caption(f'{len(unread)} 条有效买入提醒未读 · {unread[0]["label"]} {unread[0]["score"]:.1f} 分')
    observed = st.session_state.get('observed_buy_alert')
    if observed is not None and unread and unread[0]['id'] > observed:
        st.toast(f'新买入提醒 · {unread[0]["label"]} {unread[0]["score"]:.1f} 分')
    st.session_state.observed_buy_alert = newest['id']


@st.fragment(run_every=12)
def show_alerts(platforms):
    st.subheader('买卖提醒')
    configured = bool(push_key())
    with st.expander('连接微信', expanded=not configured):
        st.link_button('打开 Server酱 Turbo 获取 SendKey', 'https://sct.ftqq.com/docs/getting-started/sendkey/')
        st.caption('用微信扫码登录并绑定微信接收通道，再把 SendKey 填进运行雷达的 Secrets。')
        st.code('SERVERCHAN_SENDKEY = "你的 SendKey"', language='toml')
        st.caption(f'达标的持仓卖出提醒与 {BUY_STRONG} 分起的强买入提醒共用每天最多 5 次自动推送。')
        if configured and st.button('发送一条微信测试', key='test_wechat'):
            state = send_wechat('CS2 雷达连接测试', '雷达已连接微信提醒。')
            if state == 'sent':
                st.success('Server酱已接收测试，请查看绑定的微信。')
            else:
                st.warning('测试没有收到发送成功回执。请核对微信通道、SendKey 和额度。')
    direction = st.radio('提醒类型', ('持仓出手', '买入候选'), horizontal=True)
    if direction == '持仓出手':
        _show_exit_alerts(platforms)
        return
    try:
        rows = latest_alerts()
    except sqlite3.Error:
        st.error('暂时无法读取买入提醒。')
        return
    if not rows:
        st.info('暂无新买入提醒。扫描确认达标后的记录会显示在这里。')
        return
    st.session_state.last_seen_buy_alert = rows[0]['id']
    history = st.toggle('显示历史提醒', value=False)
    if not history:
        rows = [row for row in rows if row.get('is_current')]
        if not rows:
            st.info('当前没有仍然有效的买入提醒。可以查看历史触发记录。')
            return
    status = {
        'pending': '等待推送' if configured else '站内提醒', 'sent': '推送服务已接收', 'sending': '已提交发送',
        'expired': '推送窗口已过', 'failed': '推送失败', 'uncertain': '推送结果待确认', 'app': '站内提醒',
        'changed': '最新盘口未通过复核',
    }
    for row in rows:
        current = bool(row.get('is_current'))
        live_score = row.get('current_score')
        score = live_score if current and live_score is not None else row['score']
        with st.container(border=True):
            st.write(f'**{row["label"]} · {score:.1f} 分**')
            st.caption(f'{platforms.get(row["platform"], row["platform"])} · 北京时间 {_time(row["created_at"])} · {status[row["state"]]}')
            if current:
                st.write(f'观察入场价不超过 ¥{row["max_price"]}。扣费后留出 2% 的目标挂牌价 ¥{row["target"]}。')
                st.markdown(f'[打开这件饰品的扫描结果](?view=market&platform={row["platform"]}&item={quote(row["item"], safe="")})')
            else:
                st.caption('历史信号 · 当时的报价、得分或存世量条件已失效，请重新查询。')
            with st.expander('查看触发依据'):
                st.write(row['reason'])
                st.caption(row['item'])


def _show_exit_alerts(platforms):
    try:
        rows = latest_exit_alerts()
        now = time.time()
        positions = monitored_positions(now) if rows else {}
        reviews = position_results({row['item'] for row in rows if row['item'] in positions})
    except sqlite3.Error:
        st.error('暂时无法读取持仓出手提醒。')
        return
    if not rows:
        st.info('暂无持仓出手提醒。关联 Steam 库存或登记持仓后，后台会单独复核你持有的外观。')
        return
    history = st.toggle('显示历史出手提醒', value=False)
    active = []
    for row in rows:
        result = reviews.get((row['item'], row['platform']))
        current = bool(result and result['signal'] == 'sell'
                       and -300 <= now - row['quote_at'] <= ACTION_QUOTE_AGE
                       and trade_plan(result, now)['steps'])
        if history or current:
            active.append((row, current))
    if not active:
        st.info('当前没有有效的持仓出手提醒。')
        return
    active.sort(key=lambda entry: (
        not entry[1], not positions.get(entry[0]['item'], {}).get('registered_quantity'), -entry[0]['id'],
    ))
    for row, current in active:
        with st.container(border=True):
            st.write(f'**{row["label"]} · 出手 {row["score"]:.1f} 分**')
            st.caption(f'{platforms.get(row["platform"], row["platform"])} · {_time(row["created_at"])} · 当时核实持有 {row["quantity"]} 件')
            if current:
                if positions[row['item']]['registered_quantity']:
                    st.caption('登记买入 · 重点跟踪')
                st.write(f'触发时参考求购 ¥{row["price"]}，扣费后约 ¥{row["net"]} / 件。')
            else:
                st.caption('历史触发记录')
            if row['state'] == 'sent':
                st.caption('Server酱已接收推送')
            with st.expander('核对触发依据'):
                st.write(row['reason'])
                st.caption(row['item'])


def show_public_inventory():
    st.subheader('公开库存核对')
    st.caption('输入一个已知的 Steam 账号，查看其公开 CS2 库存中同一外观、版本的实际件数。')
    st.caption('SteamDT 也提供公开库存的手动查询。 [打开 SteamDT 库存查询](https://www.steamdt.com/inventory)')
    with st.form('public_inventory_search'):
        reference = st.text_input('SteamID64 或 Steam 社区个人资料链接', placeholder='https://steamcommunity.com/profiles/…')
        submitted = st.form_submit_button('读取公开库存', type='primary')
    if submitted:
        st.session_state.pop('public_inventory_result', None)
        try:
            with st.spinner('正在从 Steam 读取这个账号的公开库存…'):
                st.session_state.public_inventory_result = read_inventory(reference)
        except InventoryError as exc:
            st.error(str(exc))
    result = st.session_state.get('public_inventory_result')
    if result is None:
        return
    st.caption(f'核验时间 {_time(result["read_at"])} · 已读取 {result["total"]:,} 条库存记录')
    if st.button('清除本次结果'):
        st.session_state.pop('public_inventory_result', None)
        st.rerun()
    if not result['complete']:
        st.warning('只核对了部分库存。以下件数是已读取到的下限。' + result['warning'])
    text = st.text_input('在此库存里找饰品', placeholder='中文关键词或 Steam 市场名').strip().casefold()
    minimum = st.number_input('重复持有的件数门槛', min_value=1, value=3, step=1) if not text else 1
    matches = {item: amount for item, amount in result['counts'].items()
               if amount >= minimum and (text in item.casefold() or text in zh(item).casefold())}
    if not matches:
        st.info('已读取的库存中暂无符合条件的饰品。')
        return
    st.dataframe([{'饰品': zh(item), '件数': amount, 'Steam 市场名': item}
                  for item, amount in list(matches.items())[:100]], hide_index=True)
    item = st.selectbox('核对某一外观占存世量的比例', list(matches)[:100], index=None, format_func=zh)
    if item:
        saved = population_info(item)
        if saved.get('population') and matches[item] <= saved['population']:
            source = saved['population']
            st.write(f'此账号已见 {matches[item]:,} 件，占 SteamDT 样本存世量 {source:,} 件的 {matches[item] / source:.2%}。')
        else:
            st.caption('暂无可配对的 SteamDT 存世量。')
    st.caption('同款持有量只说明库存集中在该账号的程度。操作意图需要独立证据。')

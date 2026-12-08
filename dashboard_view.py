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

from market_alerts import PUSH_DAILY_LIMIT, latest_alerts, push_key, send_wechat, signal_history, signal_time
from market_scan import position_results, population_info
from market_signals import ACTION_QUOTE_AGE
from names_zh import zh
from public_inventory import InventoryError, read_inventory
from steam_watch import monitored_positions
from trade_availability import EXIT_LABELS, delivery_status, exit_state
from trade_plan import trade_plan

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
    observed = st.session_state.get('observed_buy_alert')
    if unread:
        latest = unread[0]
        score = latest.get('current_score')
        label = f'{latest["label"]} {(latest["score"] if score is None else score):.1f} 分'
        st.caption(f'{len(unread)} 条有效买入提醒未读 · {label}')
        if observed is not None and latest['id'] > observed:
            st.toast(f'新买入提醒 · {label}')
    st.session_state.observed_buy_alert = newest['id']


@st.fragment(run_every=12)
def show_alerts(platforms):
    st.subheader('买卖信号记录')
    configured = bool(push_key())
    with st.expander('连接微信'):
        st.link_button('打开 Server酱 Turbo 获取 SendKey', 'https://sct.ftqq.com/docs/getting-started/sendkey/')
        st.caption('用微信扫码登录并绑定微信接收通道，再把 SendKey 填进运行雷达的 Secrets。')
        st.code('SERVERCHAN_SENDKEY = "你的 SendKey"', language='toml')
        st.caption(f'通过复核的买入和持仓出手信号均可推送。每日共用最多 {PUSH_DAILY_LIMIT} 条微信自动提醒。')
        if configured and st.button('发送一条微信测试', key='test_wechat'):
            state = send_wechat('CS2 雷达连接测试', '雷达已连接微信提醒。')
            if state == 'sent':
                st.success('Server酱已接收测试，请查看绑定的微信。')
            else:
                st.warning('测试没有收到发送成功回执。请核对微信通道、SendKey 和额度。')
    directions = {'全部信号': 'all', '买入': 'buy', '持仓出手': 'sell'}
    direction = st.radio('信号类型', list(directions), horizontal=True, key='signal_direction')
    periods = {'近 24 小时': 86400, '近 7 天': 7 * 86400, '全部时间': 0}
    period = st.selectbox('记录范围', list(periods), key='signal_period')
    count_key = f'signal_history_limit_{directions[direction]}_{periods[period]}'
    limit = st.session_state.get(count_key, 20)
    now = time.time()
    since = now - periods[period] if periods[period] else 0
    try:
        rows = signal_history(side=directions[direction], since=since, limit=limit + 1, now=now)
        visible = rows[:limit]
        recent_exit_items = {row['item'] for row in visible if row['side'] == 'sell'
                             and -300 <= now - row['quote_at'] <= ACTION_QUOTE_AGE}
        positions = monitored_positions(now) if recent_exit_items else {}
        reviews = position_results(recent_exit_items.intersection(positions))
    except sqlite3.Error:
        st.error('暂时无法读取买卖信号记录。')
        return
    if not visible:
        st.info('此范围暂无信号记录。后台确认达标后会自动记在这里。')
        return
    seen = st.session_state.get('last_seen_buy_alert', 0)
    st.session_state.last_seen_buy_alert = max(seen, max((row['id'] for row in visible if row['side'] == 'buy'), default=0))
    st.caption('按记录时间从新到旧排列，时间均为北京时间。')
    status = {
        'pending': '等待推送' if configured else '已记录', 'sent': '微信推送服务已接收', 'sending': '已提交发送',
        'expired': '推送窗口已过', 'failed': '推送失败', 'uncertain': '推送结果待确认', 'app': '已记录',
        'changed': '最新盘口未通过复核', 'locked': '当时锁定或受限',
        'verify': '当时待核验交付状态', 'refresh': '当时待刷新解锁后报价',
    }
    for row in visible:
        buy = row['side'] == 'buy'
        item, platform_code = row['item'], row['platform']
        result = reviews.get((item, platform_code))
        blocked = row['state'] in ('locked', 'verify', 'refresh')
        current = bool(row.get('is_current')) if buy else bool(
            not blocked and result and result['signal'] == 'sell' and result['quote_at'] == row['quote_at']
            and positions[item].get('exit_tracking', True)
            and exit_state(delivery_status(positions[item], platform_code, now), result['quote_at']) == 'ready'
            and result['sell'] == row['score'] and trade_plan(result, now)['steps'])
        live_score = row.get('current_score')
        if live_score is not None:
            score = f'{live_score:.1f} 分'
        elif buy and row.get('trigger_score') is not None:
            score = f'触发时 {row["trigger_score"]:.1f} 分'
        else:
            score = f'{row["score"]:.1f} {"基础分" if buy else "分"}'
        signal = '买入' if buy else EXIT_LABELS[row['state']] if blocked else '持仓出手'
        validity = '当前有效' if current else '行情风险记录' if blocked else '历史信号 · 下单前重新复核'
        with st.container(border=True):
            st.write(f'**{signal} · {row["label"]} · {score}**')
            platform = platforms.get(row['platform'], row['platform'])
            st.caption(f'记录时间 {signal_time(row["created_at"])} · {platform} · {validity} · {status.get(row["state"], "已记录")}')
            st.caption(f'报价时间 {signal_time(row["quote_at"])}')
            if buy:
                st.write(f'触发时参考买入限价 ¥{row["price"]}，目标挂牌价 ¥{row["target"]}。')
            else:
                st.write(f'触发时持有 {row["quantity"]} 件，参考求购 ¥{row["price"]}，扣费后约 ¥{row["net"]}／件。')
            if current:
                st.markdown(f'[打开最新综合判断](?view=market&platform={row["platform"]}&item={quote(row["item"], safe="")})')
            with st.expander('查看触发依据'):
                st.write(row['reason'])
                st.caption(row['item'])
    if len(rows) > limit:
        st.button('再看 20 条', key=f'{count_key}_more', on_click=st.session_state.update, args=({count_key: limit + 20},))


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
    stamp = datetime.fromtimestamp(result['read_at'], ZoneInfo('Asia/Shanghai')).strftime('%m-%d %H:%M')
    st.caption(f'核验时间 {stamp} · 已读取 {result["total"]:,} 条库存记录')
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

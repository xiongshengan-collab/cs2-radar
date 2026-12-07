import sqlite3
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import streamlit as st

from inventory import held_quantity, holdings, record_exit, record_purchase
from market_scan import inspect_item, latest_result, population_info, position_results, save_position_review
from market_signals import ACTION_QUOTE_AGE, SIGNALS, with_volume_score
from market_volume_view import show_volume
from names_zh import is_stattrak, zh
from public_inventory import InventoryError
from steam_mcp import MCPError
from steam_watch import configure_profile, steam_inventory_is_current, steam_snapshot, sync_steam
from trade_plan import trade_plan
from trade_plan_view import position_average, show_trade_plan


def purchase_form(item, label, platform, namespace):
    key = f'{namespace}_{platform}_{item}'
    try:
        held = held_quantity(item)
        with st.expander('登记已买入的饰品'):
            with st.form(f'purchase_{key}', clear_on_submit=True):
                quantity = st.number_input('实际买入件数', min_value=1, max_value=100000, step=1, value=1)
                cost = st.text_input('每件实际成本（选填）', placeholder='例如 268.50')
                submit = st.form_submit_button('记入库存', type='primary')
            if submit:
                try:
                    held = record_purchase(item, label, platform, quantity, cost.strip() or None)
                    st.success(f'已记录买入 {quantity} 件，当前库存 {held} 件。')
                    return True
                except ValueError as exc:
                    st.error(str(exc))
            st.caption(f'当前库存 {held} 件 · 按此 Steam 市场名记录')
    except sqlite3.Error:
        st.error('库存数据库暂时无法写入，件数未保存。')
    return False


def _position_quote(key, item, platform, position, namespace='inventory'):
    identity = (namespace, item, platform)
    average = position_average(position)
    result = latest_result(platform, item)
    base_quote = result.get('quote_at') if result else None
    if st.button('复核持仓的最新盘口与日周线', key=f'{namespace}_recheck'):
        try:
            fee = result['fee'] if result else .025
            with st.spinner('正在查询这一外观的报价和两周期趋势…'):
                inspected = inspect_item(key, item, platform, fee)
            save_position_review(platform, item, fee, inspected)
            st.session_state.inventory_inspection = (identity, base_quote, dict(inspected, fee=fee, **population_info(item)))
            st.rerun()
        except (ValueError, MCPError, sqlite3.Error) as exc:
            st.error(str(exc) if not isinstance(exc, sqlite3.Error) else '本地行情历史暂不可用。')
    cached = st.session_state.get('inventory_inspection')
    if cached and len(cached) == 3 and cached[:2] == (identity, base_quote):
        inspected_at = cached[2].get('quote_at')
        if base_quote is None or inspected_at is None or inspected_at >= base_quote:
            result = cached[2]
    if result is None:
        st.info('所选平台暂无这件持仓的扫描结果，可点击上方复核。')
        return
    quote_at = result['quote_at']
    if not _current_review(result, time.time()):
        st.info('当前有效卖出参照不足，点击上方获取新的报价。')
        return
    observed = datetime.fromtimestamp(quote_at, tz=ZoneInfo('Asia/Shanghai')).strftime('%m-%d %H:%M')
    check = show_volume(item, namespace, result.get('technical'))
    result = with_volume_score(result, check, time.time())
    st.write(f'**{SIGNALS[result["signal"]]}** · {result["reason"]}')
    show_trade_plan(result, position, f'{namespace}_plan_{platform}_{item}')
    net = result['metrics'].get('net_bid')
    st.caption(f'北京时间 {observed} · 估算卖出费率 {result["fee"]:.1%}')
    if net is not None:
        st.metric('每件净收入估算', f'{net:,.2f}', f'{net - average:+,.2f} 每件盈亏' if average is not None else None)
    long = result.get('long')
    if long:
        st.write(f'{long["trend"]} · {long["score"]:.1f}/100 · {long["evidence"]}')
    for pattern in result.get('patterns', []):
        st.info(f'{pattern["label"]} · {pattern["evidence"]}')


def _current_review(result, now):
    quote_at = result.get('quote_at')
    return quote_at is not None and -300 <= now - quote_at <= ACTION_QUOTE_AGE


def _sell_signals(results, now):
    signals = {}
    for (item, platform), result in results.items():
        if result['signal'] != 'sell' or not _current_review(result, now):
            continue
        plan = trade_plan(result, now)
        if plan['steps']:
            prior = signals.get(item)
            if prior is None or (result['sell'], result['quote_at']) > (prior[1]['sell'], prior[1]['quote_at']):
                signals[item] = (platform, result)
    return signals


def _position_status(item, signals, current_quotes, platforms, *, inventory_current=True):
    if is_stattrak(item):
        return '暗金已跳过'
    if not inventory_current:
        return '库存待核对'
    if item in signals:
        platform, result = signals[item]
        return f'⚠ 出手信号 · {result["sell"]:.1f} 分 · {platforms[platform]}'
    return '未达出手条件' if item in current_quotes else '等待有效报价'


def _show_sell_signals(positions, signals, platforms):
    if not positions:
        return
    rows = []
    for item, (platform, result) in sorted(signals.items(), key=lambda pair: -pair[1][1]['sell']):
        if item not in positions:
            continue
        label, quantity = positions[item]
        quoted = datetime.fromtimestamp(result['quote_at'], ZoneInfo('Asia/Shanghai')).strftime('%H:%M')
        net = result['metrics'].get('net_bid')
        rows.append({
            '持仓饰品': label, '持有件数': quantity, '出手分': result['sell'], '报价平台': platforms[platform],
            '预计到手 / 件': f'¥{net:,.2f}' if net is not None else '待复核', '报价时间（北京）': quoted,
        })
    if rows:
        st.warning(f'{len(rows)} 款持仓有有效出手信号。请先核对可交易件数和平台挂单。')
        st.dataframe(rows, hide_index=True)
    else:
        st.info('目前没有已确认的持仓出手信号。')


def _steam_holdings(key, platforms, snapshot, signals, current_quotes, inventory_current):
    st.link_button('在 Steam 官方查看我的库存', 'https://steamcommunity.com/my/inventory/')
    with st.expander('关联 Steam 库存', expanded=snapshot is None):
        st.caption('填写登录 Steam 后的个人资料链接或 SteamID64。自动核对需要 Steam 库存对公众可见。')
        with st.form('link_steam_inventory'):
            profile = st.text_input(
                'Steam 个人资料链接或 SteamID64', value=snapshot['profile'] if snapshot else '',
            )
            submitted = st.form_submit_button('保存并核对')
        if submitted:
            try:
                configure_profile(profile)
                with st.spinner('正在读取 Steam 库存…'):
                    sync_steam(force=True)
                st.rerun()
            except InventoryError as exc:
                st.error(str(exc))
        if snapshot and st.button('刷新 Steam 库存', key='refresh_steam_owned'):
            with st.spinner('正在读取 Steam 库存…'):
                sync_steam(force=True)
            st.rerun()
    if snapshot is None:
        return
    if snapshot['note']:
        st.warning(snapshot['note'])
    if not snapshot['read_at']:
        st.info('正在等待首次 Steam 库存核对。')
        return
    stamp = datetime.fromtimestamp(snapshot['read_at'], ZoneInfo('Asia/Shanghai')).strftime('%m-%d %H:%M')
    st.caption(f'Steam 库存核对时间 {stamp}（北京时间）')
    if not inventory_current:
        st.caption('Steam 持仓需要重新核对。上次读取的件数暂供回看。')
    if not snapshot['complete']:
        st.caption('只读取到部分库存，显示的是已核实的件数下限。')
    if not snapshot['counts']:
        st.info('当前没有可识别的 CS2 饰品。')
        return
    st.dataframe([
        {'饰品': zh(item),
         '出手状态': _position_status(item, signals, current_quotes, platforms, inventory_current=inventory_current),
         'Steam 已核实件数': quantity, 'Steam 市场名': item}
        for item, quantity in sorted(snapshot['counts'].items(), key=lambda row: inventory_current and row[0] in signals, reverse=True)
    ], hide_index=True)
    exact = st.selectbox(
        '复核 Steam 持仓的盘口', list(snapshot['counts']), index=None,
        format_func=lambda item: f'⚠ {zh(item)}' if inventory_current and item in signals else zh(item),
        key='steam_owned_item',
    )
    if exact:
        choices = list(platforms)
        signal_platform = signals.get(exact, (choices[0],))[0]
        platform = st.selectbox('Steam 持仓的报价平台', list(platforms), format_func=platforms.get,
                                index=choices.index(signal_platform), key=f'steam_owned_platform_{exact}')
        _position_quote(key, exact, platform, {'quantity': snapshot['counts'][exact], 'quantity_costed': 0},
                        namespace='steam_owned')


@st.fragment(run_every=15)
def show_inventory(key, platforms):
    st.subheader('我的库存')
    try:
        positions = holdings()
        snapshot = steam_snapshot()
        steam_counts = snapshot['counts'] if snapshot else {}
        now = time.time()
        inventory_current = steam_inventory_is_current(snapshot, now)
        results = position_results(set(steam_counts) | {row['item'] for row in positions})
        results = {pair: result for pair, result in results.items() if pair[1] in platforms}
        signals = _sell_signals(results, now)
        current_quotes = {item for (item, _), result in results.items() if _current_review(result, now)}
        verified = {row['item']: (row['label'], row['quantity']) for row in positions}
        if inventory_current:
            verified.update((item, (zh(item), quantity)) for item, quantity in steam_counts.items())
        _show_sell_signals(verified, signals, platforms)
        _steam_holdings(key, platforms, snapshot, signals, current_quotes, inventory_current)
        st.markdown('#### 手动登记')
        if not positions:
            st.info('从「买入候选」或单品查询的详情登记实际买入件数，库存会显示在这里。')
            return
        st.metric('持有总件数', sum(row['quantity'] for row in positions))
        averages = {row['item']: position_average(row) for row in positions}
        st.dataframe([{
            '持仓饰品': row['label'], '出手状态': _position_status(row['item'], signals, current_quotes, platforms),
            '库存件数': row['quantity'],
            '已填写成本件数': row['quantity_costed'], '平均每件成本': averages[row['item']],
            '登记平台': '、'.join(platforms.get(p, p) for p in row['platforms'].split(',')),
        } for row in sorted(positions, key=lambda row: row['item'] in signals, reverse=True)], hide_index=True)
        by_name = {row['item']: row for row in positions}
        item = st.selectbox('查看持仓', list(by_name), format_func=lambda name: (
            f'⚠ {by_name[name]["label"]}' if name in signals else by_name[name]['label']
        ))
        row = by_name[item]
        st.caption(f'Steam 市场名 · {item}')
        choices = list(platforms)
        signal_platform = signals.get(item, (choices[0],))[0]
        platform = st.selectbox('查询出手的平台', choices, format_func=platforms.get,
                                index=choices.index(signal_platform), key=f'inventory_platform_{item}')
        _position_quote(key, item, platform, row)
        if purchase_form(item, row['label'], platform, 'inventory'):
            st.rerun()
        with st.expander('登记已出手的件数'):
            with st.form(f'inventory_exit_{item}', clear_on_submit=True):
                quantity = st.number_input('实际出手件数', min_value=1, max_value=row['quantity'], step=1, value=1)
                if st.form_submit_button('从库存扣减'):
                    try:
                        record_exit(item, quantity)
                        st.toast(f'已扣减 {quantity} 件。')
                        st.rerun()
                    except ValueError as exc:
                        st.error(str(exc))
    except sqlite3.Error:
        st.error('无法读取库存数据库，请检查项目目录权限。')

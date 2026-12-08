import sqlite3
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import streamlit as st

from inventory import held_quantity, holdings, purchase_lots, record_exit, record_purchase, update_lot_delivery
from market_scan import (
    current_sell_signals, inspect_item, latest_result, population_info, position_results, save_position_review,
)
from market_signals import ACTION_QUOTE_AGE, with_market_score
from market_volume_view import show_volume
from names_zh import is_stattrak, zh
from public_inventory import InventoryError
from steam_mcp import MCPError
from steam_watch import (
    configure_profile, monitored_positions, recent_position_at, recent_position_text, set_exit_tracking,
    steam_inventory_is_current, steam_snapshot, sync_steam,
)
from trade_availability import (
    BEIJING, DELIVERY_MODES, EXIT_LABELS, TRADE_PROTECTION_SECONDS, beijing_time, delivery_status, delivery_text,
    exit_state,
)
from trade_plan_view import position_average, show_trade_plan


def _delivery_fields(default='estimate', entry='', *, key):
    modes = list(DELIVERY_MODES)
    mode = st.selectbox('批次交易状态', modes, index=modes.index(default), format_func=DELIVERY_MODES.get, key=f'{key}_mode')
    text = st.text_input(
        '到账时间或 Steam 显示的可交易时间（北京时间）', value=entry,
        placeholder='例如 2026-12-08 14:30', key=f'{key}_time',
        help='按 7 天估算时填写实际到账时间，刚到账可留空。选择 Steam 时间时填写库存显示的时间。',
    )
    return mode, text.strip()


def _delivery_timestamp(mode, text):
    if not text or mode not in ('estimate', 'steam'):
        return None
    try:
        entered = datetime.strptime(text, '%Y-%m-%d %H:%M:%S' if text.count(':') == 2 else '%Y-%m-%d %H:%M')
    except ValueError:
        raise ValueError('请按「年-月-日 时:分」填写北京时间。') from None
    return int(entered.replace(tzinfo=BEIJING).timestamp())


def purchase_form(item, label, platform, namespace):
    key = f'{namespace}_{platform}_{item}'
    try:
        held = held_quantity(item)
        with st.expander('登记已买入的饰品'):
            with st.form(f'purchase_{key}', clear_on_submit=True):
                quantity = st.number_input('实际买入件数', min_value=1, max_value=100000, step=1, value=1)
                cost = st.text_input('每件实际成本（选填）', placeholder='例如 268.50')
                mode, text = _delivery_fields(key=f'purchase_{key}')
                submit = st.form_submit_button('记入库存', type='primary')
            if submit:
                try:
                    held = record_purchase(item, label, platform, quantity, cost.strip() or None,
                                           delivery_mode=mode, delivery_at=_delivery_timestamp(mode, text))
                    st.success(f'已登记买入 {quantity} 件。已登记持有 {held} 件。')
                    return True
                except ValueError as exc:
                    st.error(str(exc))
            st.caption(f'已登记持有 {held} 件 · 按当前外观跟踪')
    except sqlite3.Error:
        st.error('库存数据库暂时无法写入，件数未保存。')
    return False


def _edit_batch_delivery(item):
    lots = {lot['id']: lot for lot in purchase_lots(item)}
    if not lots:
        return
    with st.expander('查看或更新各批次交易时间'):
        selected = st.selectbox(
            '选择批次', list(lots), key=f'lot_{item}',
            format_func=lambda i: f'{beijing_time(lots[i]["purchased_at"])} 登记 · 余 {lots[i]["remaining"]} 件 · #{i}',
        )
        lot = lots[selected]
        at = lot['unlock_at']
        if at is not None and lot['mode'] == 'estimate':
            st.caption(f'按到账估算 {beijing_time(at)} 到时，届时核对 Steam 的可交付状态。')
            at -= TRADE_PROTECTION_SECONDS
        elif at is not None and lot['mode'] == 'steam':
            st.caption(f'已填写 Steam 的可交易时间 {beijing_time(at)}（北京时间）。')
        entry = beijing_time(at, seconds=True) if at is not None and lot['mode'] in ('estimate', 'steam') else ''
        with st.form(f'lot_update_{selected}'):
            mode, text = _delivery_fields(default=lot['mode'], entry=entry, key=f'lot_update_{selected}')
            if st.form_submit_button('保存批次状态'):
                try:
                    update_lot_delivery(selected, mode, _delivery_timestamp(mode, text))
                    st.toast('该批次的交易状态已更新。')
                    st.rerun()
                except ValueError as exc:
                    st.error(str(exc))


def exit_tracking_button(item, position, namespace):
    if not position or is_stattrak(item):
        return
    active = position.get('exit_tracking', True)
    if not active:
        st.caption('自用 · 出手追踪已取消')
    if st.button('取消出手追踪（自用）' if active else '恢复出手追踪', key=f'{namespace}_exit_tracking_{item}'):
        try:
            set_exit_tracking(item, not active)
        except sqlite3.Error:
            st.error('暂时无法更新出手追踪。')
        else:
            st.toast('出手追踪已取消。' if active else '已恢复出手追踪。')
            st.rerun()


def _position_quote(key, item, platform, position, namespace='inventory'):
    exit_tracking_button(item, position, namespace)
    identity = (namespace, item, platform)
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
        st.info('当前有效报价不足，点击上方获取新的报价。')
        return
    observed = datetime.fromtimestamp(quote_at, tz=ZoneInfo('Asia/Shanghai')).strftime('%m-%d %H:%M')
    summary = st.container()
    with st.expander('核对成交与盘面记录'):
        check = show_volume(item, namespace, result.get('technical'), embedded=True)
        result = with_market_score(result, check, time.time())
        for pattern in result.get('patterns', []):
            st.markdown(f'**{pattern["label"]}** · {pattern["evidence"]}')
            if pattern.get('invalidation'):
                st.caption(pattern['invalidation'])
    with summary:
        st.caption(f'报价于北京时间 {observed} · 估算卖出费率 {result["fee"]:.1%}')
        show_trade_plan(result, position, f'{namespace}_plan_{platform}_{item}', platform=platform)


def _current_review(result, now):
    quote_at = result.get('quote_at')
    return quote_at is not None and -300 <= now - quote_at <= ACTION_QUOTE_AGE


def _position_status(item, signals, current_quotes, platforms, position, now, *, inventory_current=True):
    if is_stattrak(item):
        return '暗金已跳过'
    if not inventory_current:
        return '库存待核对'
    if position and not position.get('exit_tracking', True):
        return '自用 · 出手追踪已取消'
    if item in signals:
        platform, result = signals[item]
        state = exit_state(delivery_status(position, platform, now), result['quote_at'])
        return f'⚠ {EXIT_LABELS[state]} · {result["sell"]:.1f} 分 · {platforms[platform]}'
    return '未达出手条件' if item in current_quotes else '等待有效报价'


def _show_sell_signals(positions, signals, platforms, now):
    if not positions:
        return
    rows = []
    ready = 0
    for item in sorted(signals, key=lambda name: (-recent_position_at(positions[name]),
                                                   not positions[name]['registered_quantity'], -signals[name][1]['sell'])):
        platform, result = signals[item]
        position = positions[item]
        delivery = delivery_status(position, platform, now)
        state = exit_state(delivery, result['quote_at'])
        ready += state == 'ready'
        quoted = datetime.fromtimestamp(result['quote_at'], ZoneInfo('Asia/Shanghai')).strftime('%H:%M')
        net = result['metrics'].get('net_bid')
        rows.append({
            '持仓饰品': position['label'], '持有件数': position['quantity'],
            '重点跟踪': recent_position_text(position) or ('登记买入' if position['registered_quantity'] else 'Steam 库存'),
            '出手状态': EXIT_LABELS[state], '交易状态 / CD': delivery_text(delivery, now),
            '出手分': result['sell'], '报价平台': platforms[platform],
            '预计到手 / 件': f'¥{net:,.2f}' if net is not None else '待复核', '报价时间（北京）': quoted,
        })
    if ready:
        st.warning(f'{ready} 款持仓有有效出手信号。请先核对可交付件数和平台挂单。')
    if len(rows) > ready:
        st.info(f'{len(rows) - ready} 款持仓有出手方向的行情风险，正在等待解锁、核验或新报价。')
    if rows:
        st.dataframe(rows, hide_index=True)
    else:
        st.info('目前没有已确认的持仓出手信号。')


def _steam_holdings(key, platforms, snapshot, verified, signals, current_quotes, inventory_current, now):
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
    st.caption(f'Steam 库存核对时间 {stamp}（北京时间）。后台约每 5 分钟更新库存，页面自动刷新倒计时。')
    if not inventory_current:
        st.caption('Steam 持仓需要重新核对。上次读取的件数暂供回看。')
    if not snapshot['complete']:
        st.caption('只读取到部分库存，显示的是已核实的件数下限。')
    if not snapshot['counts']:
        st.info('当前没有可识别的 CS2 饰品。')
        return
    ordered = sorted(snapshot['counts'], key=lambda item: (
        not (inventory_current and item in signals), -recent_position_at(verified.get(item, {})), -snapshot['counts'][item], item,
    ))
    rows = []
    for item in ordered:
        quantity = snapshot['counts'][item]
        observed = {'quantity': quantity, 'steam_delivery': snapshot.get('delivery', {}).get(item) if inventory_current else {}}
        rows.append({
            '饰品': zh(item),
            '出手状态': _position_status(item, signals, current_quotes, platforms, verified.get(item), now,
                                      inventory_current=inventory_current),
            'Steam 已核实件数': quantity,
            '近 7 日持仓记录（北京时间）': recent_position_text(verified.get(item, {})) or '—',
            'Steam 转手状态 / CD': delivery_text(delivery_status(observed, 'YOUPIN', now), now),
            'Steam 市场可挂牌': delivery_status(observed, 'STEAM', now)['available'] if inventory_current else None,
            'Steam 市场名': item,
        })
    st.dataframe(rows, hide_index=True)
    exact = st.selectbox(
        '选择 Steam 持仓', ordered, index=None,
        format_func=lambda item: (f'⚠ {zh(item)}' if inventory_current and item in signals else
                                  f'{zh(item)} · 近期' if recent_position_at(verified.get(item, {})) else zh(item)),
        key='steam_owned_item',
    )
    if exact:
        choices = list(platforms)
        signal_platform = signals.get(exact, (choices[0],))[0]
        platform = st.selectbox('Steam 持仓的报价平台', list(platforms), format_func=platforms.get,
                                index=choices.index(signal_platform), key=f'steam_owned_platform_{exact}')
        _position_quote(key, exact, platform, verified.get(exact), namespace='steam_owned')


@st.fragment(run_every=15)
def show_inventory(key, platforms):
    st.subheader('我的库存')
    try:
        now = time.time()
        positions = holdings(now)
        snapshot = steam_snapshot(now)
        inventory_current = steam_inventory_is_current(snapshot, now)
        verified = monitored_positions(now, records=positions, snapshot=snapshot)
        results = position_results(verified)
        results = {pair: result for pair, result in results.items() if pair[1] in platforms}
        signals = current_sell_signals(results, now, positions=verified)
        current_quotes = {item for (item, _), result in results.items() if _current_review(result, now)}
        recent = [position for position in verified.values() if recent_position_at(position) and position['exit_tracking']]
        if recent:
            st.caption(f'近 7 日有 {len(recent)} 款持仓重点复核。Steam 近期入库以快照或解锁时间为依据，购买以登记为准。')
        _show_sell_signals(verified, signals, platforms, now)
        _steam_holdings(key, platforms, snapshot, verified, signals, current_quotes, inventory_current, now)
        st.markdown('#### 手动登记')
        if not positions:
            st.info('从「买入候选」或单品查询的详情登记实际买入件数，库存会显示在这里。')
            return
        st.metric('持有总件数', sum(row['quantity'] for row in positions))
        st.caption('近期登记买入或 Steam 入库的外观优先复核。选中持仓后可取消出手追踪。')
        st.caption('Steam 公开库存若未返回某批的解锁时间，可在下方登记到账时间或补填 Steam 显示的时间。')
        averages = {row['item']: position_average(row) for row in positions}
        ordered = sorted(positions, key=lambda row: (row['item'] not in signals, -(row['recent_purchase_at'] or 0)))
        st.dataframe([{
            '持仓饰品': row['label'],
            '出手状态': _position_status(row['item'], signals, current_quotes, platforms, verified.get(row['item']), now),
            '库存件数': row['quantity'],
            '近 7 日持仓记录（北京时间）': recent_position_text(verified.get(row['item'], {})) or '—',
            '登记批次交易状态 / CD': delivery_text(delivery_status(row, 'YOUPIN', now), now),
            '已填写成本件数': row['quantity_costed'], '平均每件成本': averages[row['item']],
            '登记平台': '、'.join(platforms.get(p, p) for p in row['platforms'].split(',')),
        } for row in ordered], hide_index=True)
        by_name = {row['item']: row for row in ordered}
        item = st.selectbox('查看持仓', list(by_name), format_func=lambda name: (
            f'⚠ {by_name[name]["label"]}' if name in signals else by_name[name]['label']
        ))
        row = by_name[item]
        st.caption(f'Steam 市场名 · {item}')
        choices = list(platforms)
        signal_platform = signals.get(item, (choices[0],))[0]
        platform = st.selectbox('查询出手的平台', choices, format_func=platforms.get,
                                index=choices.index(signal_platform), key=f'inventory_platform_{item}')
        _position_quote(key, item, platform, verified.get(item))
        _edit_batch_delivery(item)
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

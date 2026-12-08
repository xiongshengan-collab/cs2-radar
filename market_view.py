import os
import sqlite3
import time
from html import escape

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from decision_summary import TREND_LABELS, decision_evidence
from inventory_view import exit_tracking_button, purchase_form
from market_entry import LOW_ENTRY_STAGE, TRIAL_STAGES
from market_item_graph import item_structure
from market_population import POPULATION_MAX, POPULATION_MIN, item_url
from market_scan import (
    collection_case_labels, current_sell_signals, inspect_item, pause_scan, position_results, progress,
    standings, start_scan, supply_observations,
)
from market_signals import (
    ACTION_COVERAGE_MIN, ACTION_MARGIN_MIN, ACTION_QUOTE_AGE, ACTION_SCORE_MIN,
    BUY_SCORE_MIN, CANDLE_PATTERN_DIRECTIONS, EARLY_BUY_MIN, SIGNALS, SUPPLY_STATES, SUPPLY_WINDOWS,
    TIMEFRAMES, candle_wicks, meets_action_score,
    with_market_score,
)
from market_volume import early_volume_conflict, volume_blocks
from market_volume_view import show_volume
from names_zh import WEARS, norm
from radar_core import QUOTE_MAX_AGE
from steam_mcp import MCPError
from steam_watch import monitored_positions, recent_position_at, recent_position_text
from trade_availability import EXIT_LABELS, beijing_time, delivery_status, delivery_text, exit_state
from trade_plan import BUY_STRONG, trade_plan
from trade_plan_view import show_trade_plan

STATE = {'running': '扫描中', 'pausing': '当前批次结束后暂停', 'paused': '已暂停', 'done': '已完成'}
BOARDS = {'买入候选': 'buy', '折价观察': 'watch', '异动跟踪': 'supply', '出手候选': 'sell', '全部结果': 'all'}
BEHAVIOR_EVIDENCE = {
    'shape': '影线或价格形态', 'confirmed': '有下一根收盘验证',
    'book': '有 24 小时盘口变化', 'short_book': '有短时盘口变化',
    'formation': '已收盘成形', 'pending': '等待收盘确认', 'failed': '收盘未守住',
    'range_exit': '收盘确认越界', 'neckline': '收盘确认越过颈线',
}


def _local_time(timestamp):
    if timestamp is None:
        return '缺失'
    local = pd.Timestamp(timestamp, unit='s', tz='UTC').tz_convert('Asia/Shanghai')
    return local.strftime('%m-%d %H:%M')


def _technical_charts(technical, item, rules, patterns):
    by_period = {rule['name']: rule for rule in rules}
    for period, (label, _) in TIMEFRAMES.items():
        data = technical[period]
        rule = by_period.get(label, {})
        st.markdown(f'**{label}** · {data["evidence"]}')
        if data.get('structure'):
            st.caption(data['structure'])
        grade = rule.get('adjusted_grade') or data.get('grade')
        if grade:
            if data['side'] == 'neutral' and rule.get('side') == 'buy':
                st.caption(f'企稳 {rule["points"]:.1f}/12 分 · {rule["evidence"]}')
            elif data['side'] in ('buy', 'sell'):
                st.caption(f'K 线 {grade["points"]}/20 分 · 均线结构 {grade["trend"]}/14 · '
                           f'动能 {grade["momentum"]}/3 · 支撑压力 {grade["swing"]}/3')
                notes = grade['momentum_notes'] + grade['swing_notes']
                if notes:
                    st.caption(' · '.join(notes))
            values = []
            if grade['rsi'] is not None:
                values.append(f'RSI14 {grade["rsi"]:.1f}')
            if grade['hist'] is not None:
                values.append(f'MACD 柱 {grade["hist"]:+.2f}')
            if grade['extension'] is not None:
                values.append(f'距 MA5 {grade["extension"]:+.1f} 倍 ATR')
            if values:
                st.caption(' · '.join(values))
            if grade['risk']:
                st.caption(' · '.join(grade['risk']) + f' · 动能与形态额外分回收 {grade["brake"]} 分。')
        elif data['side'] != 'missing':
            st.caption('用上方复核按钮更新这档报价与日周线，可查看细分评分。')
        if data.get('source'):
            st.caption(f'数据来源 · {data["source"]}')
        if not data['chart']:
            continue
        wicks = data.get('wicks') or candle_wicks(data['chart'][-1])
        if wicks:
            last = data['chart'][-1]
            amplitude = (last['h'] - last['l']) / last['c']
            st.caption(f'最近已收盘 · 上影 {wicks["upper"]:.0%} · 下影 {wicks["lower"]:.0%} · 实体 {wicks["body"]:.0%}'
                       f' · 高低价差相当于收盘价的 {amplitude:.1%}。')
        frame = pd.DataFrame(data['chart'])
        shown = pd.to_datetime(frame.t, unit='s', utc=True).dt.tz_convert('Asia/Shanghai').dt.tz_localize(None)
        chart = go.Figure(go.Candlestick(
            x=shown, open=frame.o, high=frame.h, low=frame.l, close=frame.c, name=label,
        ))
        chart.add_scatter(x=shown, y=frame.ma5, name='MA5', mode='lines')
        chart.add_scatter(x=shown, y=frame.ma20, name='MA20', mode='lines')
        if grade and grade['support'] < grade['resistance']:
            chart.add_hline(y=grade['support'], line_dash='dot', opacity=.45, annotation_text='近 10 期支撑')
            chart.add_hline(y=grade['resistance'], line_dash='dot', opacity=.45, annotation_text='近 10 期压力')
        for pattern in patterns:
            if pattern.get('period') != period or not pattern.get('at') or not pattern.get('price'):
                continue
            upper = (CANDLE_PATTERN_DIRECTIONS.get(pattern['kind']) == -1
                     or pattern['kind'] in ('bull_trap', 'upper_rejection', 'double_top_setup'))
            neutral = pattern.get('confidence') in ('pending', 'failed')
            marked = pd.Timestamp(pattern['at'], unit='s', tz='UTC').tz_convert('Asia/Shanghai').tz_localize(None)
            chart.add_scatter(x=[marked], y=[pattern['price']], mode='markers', name=pattern['label'],
                              marker={'size': 11, 'symbol': 'diamond' if neutral else 'triangle-down' if upper else 'triangle-up'},
                              text=[pattern['evidence']], hoverinfo='text')
        chart.update_layout(xaxis_title='北京时间', xaxis_rangeslider_visible=False, height=340)
        st.plotly_chart(chart, key=f'market_{period}_{item}')


def _judgment(row, now, *, position=None):
    if row['signal'] == 'sell' and position and not position.get('exit_tracking', True):
        return '自用 · 出手追踪已取消'
    if row['signal'] in ('buy', 'sell'):
        if row['quote_at'] is None or now - row['quote_at'] > ACTION_QUOTE_AGE:
            return '需复核报价'
        stage = row.get('buy_stage')
        if not meets_action_score(row['signal'], row['coverage'], row['buy'], row['sell'], row.get('buy_raw'), stage):
            return SIGNALS['wait']
        if volume_blocks(row.get('volume_check'), row['signal'], now):
            return '量价分歧复核'
        if row['signal'] == 'buy' and stage in TRIAL_STAGES:
            if early_volume_conflict(row.get('volume_check'), now):
                return '量价分歧复核'
            return '低位试单' if stage == LOW_ENTRY_STAGE else '企稳试单'
    if row.get('buy_heat'):
        return '已拉升 · 等回踩'
    if row.get('low_entry'):
        return '低位承接观察'
    if row.get('book_support') and not row.get('technical'):
        return '盘口承接 · 待日周线'
    if row['signal'] in ('wait', 'review') and (row.get('rotation') or {}).get('extended'):
        return '涨幅待复核'
    if (row.get('buy_setup') and row['signal'] in ('wait', 'review') and row['quote_at'] is not None
            and now - row['quote_at'] <= ACTION_QUOTE_AGE):
        return '折价观察'
    if row.get('rotation') and row['signal'] in ('wait', 'review'):
        return '联动待复核'
    return '市场偏弱' if row['signal'] == 'sell' and not position else SIGNALS[row['signal']]


def _supply_table(rows):
    return [{
        '饰品': row['label'], '观察': SUPPLY_STATES[row['kind']],
        '在售件数': f'{row["old_supply"]:,} → {row["supply"]:,}',
        '在售变化': f'{row["supply"] - row["old_supply"]:+,} 件（{row["supply_pct"]:+.1f}%）',
        '在售价变化': '缺失' if row['price_pct'] is None else f'{row["price_pct"]:+.1f}%',
        '近价求购变化': '缺失' if row['demand_delta'] is None else f'{row["demand_delta"]:+,} 件',
        '基准时间': _local_time(row['baseline_at']), '记录时间': _local_time(row['quote_at']),
    } for row in rows]


def _supply_board(platform, now, detail_key):
    st.caption('在售件数来自同平台、同外观的两份报价快照。价格和近价求购能相互印证时，优先复核日周线。')
    hours = st.radio('比较窗口', list(SUPPLY_WINDOWS), format_func=lambda h: f'{h} 小时', horizontal=True)
    days = st.radio('记录范围', [1, 7], format_func=lambda d: f'近 {d} 天', horizontal=True)
    count, pct = SUPPLY_WINDOWS[hours]
    st.caption(f'在售增减至少 {count} 件且达到 {pct}%。下方时间均为北京时间。')
    term = st.text_input('搜索异动饰品')
    since = now - days * 86400
    rows = supply_observations(platform, hours, since, term=term)
    if not rows:
        st.info('此窗口暂无达到阈值的在售异动记录。扫描持续积累同外观快照。')
        return
    st.dataframe(_supply_table(rows), hide_index=True)
    labels = {row['item']: row['label'] for row in rows}
    item = st.selectbox('查看该外观的异动记录', labels, index=None, format_func=labels.get)
    if item:
        st.button('查看报价和日周线', on_click=_set_detail, args=(detail_key, item), key=f'{detail_key}_chart')
        st.dataframe(_supply_table(supply_observations(platform, hours, since, item=item)), hide_index=True)


def _activity_board(run, platform, now, detail_key):
    mode = st.radio('跟踪类型', ['价格急涨跌', '盘面行为', '在售量变化', '报价复核'], horizontal=True,
                    key='market_activity_mode')
    if mode == '在售量变化':
        _supply_board(platform, now, detail_key)
        return
    if mode == '盘面行为':
        _behavior_board(run['id'], detail_key)
        return
    signal, reason_type = 'volatile', None
    if mode == '报价复核':
        options = {'全部报价问题': None, '求购倒挂': 'bid_cross', '跨平台偏离': 'reference_gap'}
        reason_type = options[st.selectbox('报价问题', list(options), key='market_quote_issue')]
        signal = 'risk'
        st.caption('先核对平台的真实挂单、同外观和更新时间。下一批有效报价到达后，雷达会重新分类。')
    else:
        st.caption('同平台约 1 小时涨跌达到 8%，或约 24 小时达到 20%。有可核对盘口的记录会排入日周线复核。')
    term = st.text_input('搜索异动饰品', key='market_price_activity_search')
    rows = standings(run['id'], signal, term=term, review_type=reason_type)
    if not rows:
        st.info('当前没有匹配的记录。')
        return
    st.caption(f'当前显示 {len(rows)} 款 · 报价时间为北京时间。'
               + ('可搜索完整名称查看更多。' if len(rows) == 100 else ''))
    table = []
    for row in rows:
        metric = row['metrics']
        item = {
            '饰品': row['label'], '在售价': metric.get('ask'),
            '接口求购价': metric.get('raw_bid', metric.get('bid')), '在售件数': metric.get('raw_supply'),
            '报价时间': _local_time(row['quote_at']),
        }
        if signal == 'volatile':
            flow = row.get('flow', {})
            for hours in ('1', '24'):
                change = flow.get(hours, {}).get('price_pct')
                item[f'{hours} 小时在售价'] = f'{change:+.1f}%' if change is not None else '缺历史'
            technical = row.get('technical') or {}
            for period, (label, _) in TIMEFRAMES.items():
                item[label] = TREND_LABELS[technical.get(period, {}).get('side', 'missing')]
        item['依据'] = ' · '.join(row['flags'])
        table.append(item)
    st.dataframe(table, hide_index=True)
    labels = {row['item']: row['label'] for row in rows}
    item = st.selectbox('查看复核详情', labels, index=None, format_func=labels.get,
                        key=f'{detail_key}_activity_item')
    if item:
        st.button('查看报价和日周线', on_click=_set_detail, args=(detail_key, item), key=f'{detail_key}_activity')


def _behavior_board(run_id, detail_key):
    choices = {
        '全部迹象': (), '低位承接': ('accumulation', 'accumulation_watch'),
        '诱多与冲高回落': ('bull_trap', 'failed_breakout', 'distribution'),
        '诱空与下探收回': ('bear_trap', 'shakeout'), '影线试探': ('upper_rejection', 'lower_rejection'),
        '启明星与黄昏星': ('morning_star', 'evening_star'),
        '看涨与看跌吞没': ('bullish_engulfing', 'bearish_engulfing'),
        '内包整理与突破': ('inside_setup', 'inside_breakout', 'inside_breakdown', 'inside_failed'),
        '双底与双顶': ('double_bottom_setup', 'double_top_setup', 'double_bottom', 'double_top'),
    }
    selection = st.selectbox('看哪类盘面', list(choices), key='market_behavior_kind')
    kinds = choices[selection]
    term = st.text_input('搜索盘面饰品', key='market_behavior_search')
    rows = standings(run_id, 'patterns', term=term, pattern_kinds=kinds)
    st.caption('标记来自已收盘 K 线及同平台挂单变化。能核对的是价格形态、盘口和延续情况，参与者身份与意图未知。')
    if not rows:
        st.info('近期复核结果里暂无这类证据。')
        return
    now = time.time()
    st.dataframe([{
        '饰品': row['label'], '周期': TIMEFRAMES.get(pattern.get('period'), ('盘口',))[0],
        '观察': pattern['label'], '证据级别': BEHAVIOR_EVIDENCE.get(pattern.get('confidence'), '盘口线索'),
        '买卖判断': _judgment(row, now),
        '触发依据': pattern['evidence'], '复核价位': pattern.get('invalidation'), '报价时间': _local_time(row['quote_at']),
    } for row in rows for pattern in row['patterns'] if not kinds or pattern['kind'] in kinds], hide_index=True)
    labels = {row['item']: row['label'] for row in rows}
    item = st.selectbox('查看盘面详情', labels, index=None, format_func=labels.get, key=f'{detail_key}_behavior_item')
    if item:
        st.button('查看标记和日周线', on_click=_set_detail, args=(detail_key, item), key=f'{detail_key}_behavior')


def _inspection_matches(cached, identity, row, now):
    if not isinstance(cached, dict) or cached.get('identity') != identity:
        return False
    if not 0 <= now - cached['checked'] <= ACTION_QUOTE_AGE:
        return False
    return cached.get('original') == row


def _reason_card(row, current_run, key, position):
    st.subheader(row['label'])
    st.caption(row['item'])
    if position:
        if recent := recent_position_text(position):
            st.caption(recent)
        exit_tracking_button(row['item'], position, 'market')
    identity = (current_run['platform'], row['round_id'], row['item'])
    if st.button('复核这一档的最新报价和日周线'):
        st.session_state.pop('market_inspection', None)
        try:
            with st.spinner('正在查询该外观的最新报价、日线和周线…'):
                analysis = inspect_item(key, row['item'], current_run['platform'], row['fee'])
            if analysis['quote_at'] is not None and row['quote_at'] is not None and analysis['quote_at'] < row['quote_at']:
                st.warning('复核返回的报价时间早于榜单，以下沿用较新的榜单记录。')
            else:
                st.session_state.market_inspection = {
                    'identity': identity, 'checked': time.time(), 'analysis': analysis,
                    'original': row,
                }
        except (MCPError, ValueError) as exc:
            st.error(str(exc))
    cached = st.session_state.get('market_inspection')
    if _inspection_matches(cached, identity, row, time.time()):
        row = dict(row)
        row.pop('rotation', None)
        row.update(cached['analysis'])
        st.caption(f'手动复核于 {_local_time(cached["checked"])}（北京时间）。')
    if row['quote_at'] is not None and time.time() - row['quote_at'] > QUOTE_MAX_AGE:
        st.warning('此报价已过期，以下分数仅供回看。')
    summary = st.container()
    purchase_form(row['item'], row['label'], current_run['platform'], 'market')
    with st.expander('核对原始数据和日周线'):
        check = show_volume(row['item'], 'market', row.get('technical'), embedded=True)
        now = time.time()
        row = with_market_score(row, check, now)
        _raw_review(row)
    with summary:
        if (structure := item_structure(row['item']))['collections'] or structure['cases']:
            labels = collection_case_labels(structure['cases'])
            row = dict(row, item_structure=structure | {'cases': tuple(labels.get(name, name) for name in structure['cases'])})
        show_trade_plan(row, position, f'market_plan_{current_run["platform"]}_{row["item"]}',
                        judgment=_judgment(row, now, position=position), platform=current_run['platform'])


def _raw_review(row):
    if count := row.get('population'):
        people = row.get('holders')
        population = f'存世量 {count:,} 件 · 核验于 {_local_time(row["population_at"])}'
        if people:
            population += f' · {people:,} 位持有者 · 每位平均 {count / people:.2f} 件'
        st.caption(population)
    st.link_button('SteamDT 饰品详情', item_url(row['item']))
    if row.get('wear_attempts', 1) > 1:
        st.caption(f'从 {row["first_wear"]} 向下查了 {row["wear_attempts"]} 档，当前外观为 {row["wear"]}。')
    metric = row['metrics']
    summary = {
        '在售价': metric.get('ask'), '接口求购价': metric.get('raw_bid'),
        '接口在售量': metric.get('raw_supply'), '接口求购量': metric.get('raw_demand'),
        '近价求购参考量': metric.get('demand'),
        '参考买入上限': metric.get('buy_ceiling'),
        '按求购价估算净收入': metric.get('net_bid'), '买入后保本挂牌价': metric.get('break_even'),
    }
    st.dataframe(pd.DataFrame([summary]).round(2), hide_index=True)
    st.caption('近价求购参考量筛选距最低在售价 5% 以内的报价。实际可接数量需到平台逐档核对。')
    st.caption(f'平台报价更新于 {_local_time(metric.get("source_time"))}（北京时间） · 卖出费率 {row["fee"]:.1%}')
    if metric.get('net_bid') is not None:
        cost = st.number_input('每件实际买入总成本（选填）', min_value=0.0, step=1.0, key=f'market_cost_{row["item"]}')
        if cost > 0:
            difference = metric['net_bid'] - cost
            st.caption(f'按当前求购报价扣费估算，每件盈亏 {difference:+,.2f}（{difference / cost:+.1%}）。')
    if row['rules']:
        base = row.get('buy_base')
        volume_points = row.get('buy_volume_points') or {}
        if base is not None and row.get('candidate') == 'buy':
            st.caption(f'基础买入分 {base:.1f} · 成交佐证 {row.get("buy_volume_effect", 0):+.1f} · '
                       f'板块与供给关系 {row.get("buy_rotation_points", 0):+.1f} · '
                       f'综合买入分 {row["buy"]:.1f} · 有效覆盖 {row["coverage"]}/100。')
        st.dataframe([{
            '规则': rule['name'], '权重': rule['weight'],
            '买入分': rule['points'] if rule['side'] == 'buy' else 0 if rule['side'] != 'missing' else None,
            '盘面调整': rule.get('behavior_points'),
            '成交佐证调整': volume_points.get('day') if rule['name'] == '日线'
                            else volume_points.get('week') if rule['name'] == '周线' else None,
            '出手分': rule['points'] if rule['side'] == 'sell' else 0 if rule['side'] != 'missing' else None,
            '依据': rule['evidence'],
        } for rule in row['rules']], hide_index=True)
    long = row.get('long')
    if long is not None:
        st.write(f'**{long["trend"]} · {long["score"]:.1f}/100** · {long["evidence"]}')
    else:
        st.caption('长线判断需要至少 26 根连续、可确认的周线。')
    for pattern in row.get('patterns', []):
        st.info(f'{pattern["label"]} · {pattern["evidence"]}')
        if pattern.get('invalidation'):
            st.caption(pattern['invalidation'])
    if row.get('patterns'):
        st.caption('盘面迹象来自报价、挂单快照和 K 线，无法确认交易者身份或操作意图。')
    technical = row.get('technical')
    if technical is not None:
        events = row.get('supply_events', [])
        if events:
            for event in events:
                st.caption(f'{event["hours"]} 小时 · {SUPPLY_STATES[event["kind"]]} · 在售 '
                           f'{event["old_supply"]:,} → {event["supply"]:,} 件（{event["supply_pct"]:+.1f}%）')
            kinds = {event['kind'] for event in events}
            daily, weekly = technical['day']['side'], technical['week']['side']
            if 'support' in kinds and 'pressure' in kinds:
                st.info('两个时间窗口的盘口出现反向变化，继续核对是否持续。')
            elif 'support' in kinds:
                st.info('近价求购和在售变化与日周线转强一致，下一步核对限价和长线。'
                        if daily == weekly == 'buy' else '盘口出现承接，日周线尚未共同转强，继续观察支撑。')
            elif 'pressure' in kinds:
                st.info('供给压力与日周线偏弱一致，持仓下一步核对可交易数量和扣费价格。'
                        if daily == weekly == 'sell' else '盘口出现供给压力，日周线尚未共同转弱，继续观察压力位。')
        _technical_charts(technical, row['item'], row['rules'], row.get('patterns', []))


def _set_detail(view_key, item):
    st.session_state[view_key] = item


def _open_table_item(view_key, widget_key):
    _set_detail(view_key, st.session_state[widget_key])


def _candidate_cards(rows, now, view_key, positions, platform):
    for index in range(0, len(rows), 2):
        columns = st.columns(2, gap='small')
        for column, row in zip(columns, rows[index:index + 2]):
            side = row['signal']
            position = positions.get(row['item'])
            held = position['quantity'] if position else 0
            delivery = delivery_status(position, platform, now) if position else None
            plan = trade_plan(row, now, holding=held) if side != 'sell' or (held and position.get('exit_tracking', True)) else None
            judgment = _judgment(row, now, position=position)
            title = plan['title'] if plan else judgment
            points = row.get(side)
            badge = f'{points:.1f} 分' if points is not None else judgment
            metric = row['metrics']
            ask = f'¥{metric["ask"]:,.2f}' if metric.get('ask') is not None else '缺失'
            bid = f'¥{metric["bid"]:,.2f}' if metric.get('bid') is not None else '缺失'
            with column.container(border=True):
                st.markdown(
                    f'<div class="radar-card-top radar-{side}">'
                    f'<strong>{escape(row["label"])}</strong><span>{escape(badge)}</span></div>',
                    unsafe_allow_html=True,
                )
                state = exit_state(delivery, row['quote_at']) if side == 'sell' and delivery and plan and plan['steps'] else None
                if state and state != 'ready':
                    action = EXIT_LABELS[state]
                else:
                    action = f'{title} · {plan["summary"]}' if plan else judgment
                st.write(f'**{action}**')
                st.caption(' '.join(decision_evidence(row, compact=True)))
                if plan and plan.get('estimated_unlock_at'):
                    st.caption(f'若现在到账，预计最早 {beijing_time(plan["estimated_unlock_at"])} 解锁（北京时间）。')
                if not plan and judgment == '折价观察' and metric.get('buy_ceiling') is not None:
                    st.caption(f'参考限价 ¥{metric["buy_ceiling"]:,.2f}')
                st.caption(f'在售 {ask} · 求购 {bid} · 报价 {_local_time(row["quote_at"])}')
                if held:
                    source = (recent_position_text(position) or
                              ('登记买入' if position['registered_quantity'] else 'Steam 库存'))
                    st.caption(f'持有 {held:,} 件 · {source}')
                    st.caption(delivery_text(delivery, now))
                st.button(
                    '查看综合判断',
                    key=f'{view_key}_open_{row["item"]}', on_click=_set_detail, args=(view_key, row['item']),
                )


def _active_candidates(run_id, side, now, term=''):
    raw = standings(run_id, side, term=term)
    rows = [row for row in raw if trade_plan(row, now)['steps']]
    return rows, len(raw) == 100


def _collect_details(run):
    total, processed = run['total'], run['processed']
    skipped, unknown = run['skipped'] or 0, run['unknown'] or 0
    st.progress(min(processed / total, 1.) if total else 0.,
                text=f'本轮已处理 {processed:,} / {total:,} 款' if total else '正在准备饰品目录')
    st.caption(f'已查报价 {run["checked"]:,} 档 · 最近一小时有效 {run["fresh"]:,} 款 · '
               f'等待日周线复核 {run["reviews"]:,} 款')
    st.caption(f'SteamDT 存世量 {POPULATION_MIN:,}–{POPULATION_MAX:,} 件。全盘跳过 StatTrak™（暗金），每款优先取有效报价的最佳外观。')
    st.caption(f'近 24 小时已核实 {run["population_cached"]:,} 档存世量 · 待查报价 {run["population_ready"]:,} 档 · '
               f'本轮超出范围 {skipped:,} 款 · 存世量未确认 {unknown:,} 款')
    st.caption(f'目录更新于 {_local_time(run["catalog_at"])}（北京时间） · 本轮卖出费率 {run["fee"]:.1%}')


def _scan_action(key, platform, run, fee):
    state = run['state'] if run else None
    waiting_for_worker = state == 'paused' and run['enabled'] and os.getenv('RADAR_EXTERNAL_SCANNER') == '1'
    if state == 'running' or waiting_for_worker:
        if st.button('暂停扫描'):
            pause_scan(run['id'])
            st.rerun()
    elif state == 'pausing':
        st.caption('当前批次完成后暂停。')
    elif st.button('继续持续扫描' if state == 'paused' else '开始持续扫描', type='primary'):
        try:
            start_scan(key, platform, fee)
            st.rerun()
        except ValueError as exc:
            st.warning(str(exc))


def _comparison_table(rows, now, view_key, positions, platform):
    choices = {row['item']: row for row in rows}
    widget_key = f'{view_key}_select'
    st.selectbox(
        '查看单件综合判断', list(choices), index=None, placeholder='选择一件饰品',
        format_func=lambda value: f'{choices[value]["label"]} · {value}',
        key=widget_key, on_change=_open_table_item, args=(view_key, widget_key),
    )
    cutoff = now - QUOTE_MAX_AGE
    output = []
    for row in rows:
        position = positions.get(row['item'])
        judgment = _judgment(row, now, position=position)
        if position and judgment == SIGNALS['sell']:
            judgment = EXIT_LABELS[exit_state(delivery_status(position, platform, now), row['quote_at'])]
        output.append({
            '饰品': row['label'], '外观': row['wear'], '判断': judgment,
            '报价有效期': ('有效' if row['quote_at'] >= cutoff else '已过期') if row['quote_at'] is not None else '报价不足',
            '买入分': row['buy'], '出手分': row['sell'], '覆盖分 / 100': row['coverage'],
            '综合依据': ' '.join(decision_evidence(row, compact=True)),
            '存世量': row['population'],
            '在售价': row['metrics'].get('ask'), '接口在售量': row['metrics'].get('raw_supply'),
            '近价求购参考量': row['metrics'].get('demand'),
            '报价时间': _local_time(row['metrics'].get('source_time')),
        })
    st.dataframe(output, hide_index=True)


def _market_board(key, platforms, mobile):
    with st.container(key='scan_controls'):
        heading, controls = st.columns([4, 1], vertical_alignment='center')
        heading.subheader('全盘扫描')
        settings = controls.popover('扫描设置', width='stretch')
        with settings:
            requested = st.query_params.get('platform')
            platform = st.selectbox(
                '全盘评分平台', list(platforms), format_func=platforms.get, key='market_platform',
                index=list(platforms).index(requested) if requested in platforms else 0,
            )
            fee = st.number_input('新一轮卖出手续费 %', 0., 30., 2.5, key='market_fee') / 100
    run = progress(platform)
    if run is None:
        st.info(f'{platforms[platform]} 还没有扫描记录。启动后会先核实存世量，再查询报价和日周线。')
        _scan_action(key, platform, run, fee)
        return
    state = run['state']
    waiting_for_worker = state == 'paused' and run['enabled'] and os.getenv('RADAR_EXTERNAL_SCANNER') == '1'
    if state == 'paused' and run['enabled'] and not waiting_for_worker:
        try:
            start_scan(key, platform, run['fee'])
            st.rerun()
        except ValueError as exc:
            st.warning(str(exc))
    with settings:
        _scan_action(key, platform, run, fee)
        _collect_details(run)
    if state == 'paused' and not waiting_for_worker:
        st.warning('扫描已暂停。可在「扫描设置」里继续。')
    elif state == 'pausing':
        st.info('当前批次完成后暂停。')
    if run['note'] and not waiting_for_worker:
        st.warning(run['note'])
    last = _local_time(run['last_quote']) if run['last_quote'] is not None else '本轮等待首份有效报价'
    state_label = '等待独立扫描进程' if waiting_for_worker else STATE[state]
    st.caption(f'{platforms[platform]} · {state_label} · 最近有效报价 {last}')

    now = time.time()
    positions = monitored_positions(now)
    reviews = {pair: result for pair, result in position_results(positions).items() if pair[1] == platform}
    sell_directions = current_sell_signals(reviews, now, positions=positions)
    deliveries = {item: delivery_status(position, platform, now) for item, position in positions.items()}
    exit_states = {item: exit_state(deliveries[item], result['quote_at'])
                   for item, (_, result) in sell_directions.items()}
    held_rows = {
        item: dict(result, item=item, label=positions[item]['label'], round_id=run['id'],
                   wear=result.get('wear') or WEARS.get(item.rpartition(' (')[2].removesuffix(')'), '无磨损分级'))
        for (item, _), result in reviews.items()
    }
    held_order = sorted((item for item, state in exit_states.items() if state == 'ready'), key=lambda item: (
        -recent_position_at(positions[item]), not positions[item]['registered_quantity'], -sell_directions[item][1]['sell'], item
    ))
    candidates = {}
    board_names = {}
    for label, side in BOARDS.items():
        if side in ('all', 'supply'):
            board_names[label] = label
            continue
        if side == 'watch':
            candidates[side] = standings(run['id'], side)
            capped = len(candidates[side]) == 100
        elif side == 'sell':
            candidates[side] = [held_rows[item] for item in held_order]
            capped = False
        else:
            candidates[side], capped = _active_candidates(run['id'], side, now)
        count = len(candidates[side])
        display = {'sell': '持仓出手', 'watch': '买入观察'}.get(side, label)
        board_names[label] = f'{display}  {count}' + ('+' if capped else '')
    with st.container(key='scan_board'):
        if st.session_state.get('market_board') == '龙头跟随' or (
            'market_board' not in st.session_state and st.query_params.get('board') == 'rotation'
        ):
            st.session_state.market_board = '折价观察'
        view = st.radio('榜单', list(BOARDS), format_func=board_names.get,
                        horizontal=True, key='market_board', label_visibility='collapsed')
    board = BOARDS[view]
    detail_key = f'market_detail_{platform}_{board}'
    alert_item = st.query_params.get('item', '')
    alert_identity = (platform, alert_item)
    if (alert_item and st.query_params.get('platform', platform) == platform
            and st.session_state.get('market_opened_alert') != alert_identity):
        _set_detail(detail_key, alert_item)
        st.session_state.market_opened_alert = alert_identity
    detail = st.session_state.get(detail_key)
    if detail:
        st.button('返回榜单', on_click=_set_detail, args=(detail_key, None), key=f'{detail_key}_back')
        row = held_rows.get(detail)
        if row is None and board != 'sell':
            records = standings(run['id'], 'all', include_old=True, term=detail)
            row = next((saved for saved in records if saved['item'] == detail), None)
        if row is None:
            st.info('此外观暂无有效持仓复核记录。' if board == 'sell'
                    else '此确切外观已不在当前存世量范围或最新榜单。可在「饰品查询」核对完整 Steam 市场名。')
            st.link_button('SteamDT 饰品详情', item_url(detail))
        else:
            _reason_card(row, run, key, positions.get(row['item']))
        return

    if board == 'supply':
        _activity_board(run, platform, now, detail_key)
        return
    st.subheader('综合判断')
    if board == 'sell':
        active = {item: position for item, position in positions.items() if position.get('exit_tracking', True)}
        priority = sorted(((item, position) for item, position in active.items()
                           if position['registered_quantity'] or recent_position_at(position)),
                          key=lambda entry: (-recent_position_at(entry[1]), entry[0]))
        st.caption(f'当前跟踪 {len(active):,} 款持仓，其中 {len(priority):,} 款重点复核。自用可在「我的库存」取消出手追踪。')
        waiting = [item for item, state in exit_states.items() if state != 'ready']
        if waiting:
            with st.expander('锁仓和待核验的持仓风险', expanded=not candidates['sell']):
                st.dataframe([{
                    '饰品': positions[item]['label'], '出手状态': EXIT_LABELS[exit_states[item]],
                    '出手分': held_rows[item]['sell'], '交易状态 / CD': delivery_text(deliveries[item], now),
                } for item in waiting], hide_index=True)
                risk = st.selectbox('查看哪件持仓的风险依据', waiting, index=None, format_func=lambda item: positions[item]['label'])
                if risk is not None:
                    st.button('查看风险依据', on_click=_set_detail, args=(detail_key, risk))
        if priority:
            tracked = []
            for item, position in priority:
                quoted_at = held_rows.get(item, {}).get('quote_at')
                status = '等待有效报价'
                if item in exit_states:
                    status = EXIT_LABELS[exit_states[item]]
                elif quoted_at is not None and -300 <= now - quoted_at <= ACTION_QUOTE_AGE:
                    status = '未达出手条件'
                tracked.append({
                    '饰品': position['label'], '持有件数': position['quantity'], '出手状态': status,
                    '重点跟踪': recent_position_text(position) or '登记买入',
                    '交易状态 / CD': delivery_text(deliveries[item], now),
                    '最近报价（北京时间）': _local_time(quoted_at),
                })
            with st.expander('重点跟踪的持仓', expanded=not candidates['sell']):
                st.dataframe(tracked, hide_index=True)
    if board == 'watch':
        st.caption('优先展示低位承接观察，其次是折价与低涨幅联动。已拉升的饰品排在后面，等待回踩。')
    with st.expander('筛选与显示'):
        term = st.text_input('按中文或 Steam 市场名搜索', key=f'market_search_{platform}_{board}')
        show_cards = st.toggle('卡片视图', value=mobile or board in ('buy', 'sell', 'watch'), key=f'market_cards_{board}')
        selected, include_old = board, False
        min_buy = EARLY_BUY_MIN
        if board == 'buy':
            min_buy = st.number_input('买入分筛选下限', min_value=EARLY_BUY_MIN, max_value=100,
                                     value=EARLY_BUY_MIN, step=1, key='market_min_entry_score')
            st.caption(f'{EARLY_BUY_MIN} 分起企稳试单。日线偏强、周线企稳时最多 1 件，首笔限单品预算的 15%。')
            st.caption(f'{EARLY_BUY_MIN} 分起低位试单。日线反复守住支撑、周线企稳、近价求购持续且有成交佐证时，'
                       '最多 1 件，首笔限单品预算的 15%。')
            st.caption(f'{BUY_SCORE_MIN} 分起趋势试单，{BUY_STRONG} 分起为强信号。两档均需盘口达标，'
                       f'覆盖至少 {ACTION_COVERAGE_MIN} 分，领先至少 {ACTION_MARGIN_MIN} 分。')
            st.caption('日线看近 24 小时成交，周线看近 7 天成交。确认放量上涨时每周期加 2 分，'
                       '确认放量下跌时减 2 分，成交证据不足维持基础分。')
            st.caption('确认领涨时序、近 7 日涨幅及盘口承接后，板块与供给关系最多加 3 分。'
                       '有直连关系且已明显拉升时扣 2 分。')
        elif board == 'sell':
            st.caption(f'跟踪 Steam 已核对库存和登记买入。出手分至少 {ACTION_SCORE_MIN}，日线和周线均偏弱。')
        elif board == 'all':
            options = {'all': '全部分类', 'patterns': '盘面异动', **SIGNALS, 'sell': '市场偏弱'}
            selected = st.selectbox('查看结果', list(options), format_func=options.get, key='market_filter')
            include_old = st.checkbox('也看过期结果')
        st.caption('方向榜仅纳入报价在 30 分钟内且可形成计划的饰品。每榜最多读取 100 款，更多匹配可用完整名称搜索。')

    if board == 'watch':
        rows = standings(run['id'], board, term=term) if term.strip() else candidates[board]
    elif board == 'sell':
        query = norm(term)
        rows = [row for row in candidates[board] if query in norm(row['label']) or query in norm(row['item'])]
    elif board in candidates:
        rows = _active_candidates(run['id'], board, now, term)[0] if term.strip() else candidates[board]
        if board == 'buy' and min_buy > EARLY_BUY_MIN:
            rows = [row for row in rows if row['buy'] >= min_buy]
    else:
        rows = standings(run['id'], selected, include_old, term)
    if not rows:
        if term.strip() or min_buy > EARLY_BUY_MIN or selected != board:
            st.info('当前筛选条件下暂无结果，可展开「筛选与显示」调整。')
        elif board == 'sell':
            st.info('当前持仓没有通过出手复核。可在「我的库存」查看跟踪状态。' if positions
                    else '还没有可跟踪的持仓。可在「我的库存」核对 Steam，或从买入详情登记。')
        elif not run['fresh']:
            if waiting_for_worker:
                st.info('启动请求已保存，独立扫描进程接手后会更新报价。')
            elif run['checked'] or state != 'running':
                st.info('当前没有符合时效要求的有效报价。')
            else:
                st.info('正在核验存世量并准备首批行情。')
        elif board in candidates:
            st.info(f'当前没有通过{view[:2]}条件的饰品。')
            if run['reviews']:
                st.caption(f'有 {run["reviews"]:,} 款仍在等待日线和周线复核。')
            if board == 'buy':
                previews = candidates['sell'][:1]
                previewed = {row['item'] for row in previews}
                previews += [row for row in candidates['watch'] if row['item'] not in previewed][:1]
                if previews:
                    st.caption('本轮其他结果')
                    _candidate_cards(previews, now, detail_key, positions, platform)
                else:
                    st.button('查看全部结果', key=f'{detail_key}_all',
                              on_click=_open_all_results, args=(platform,))
        else:
            st.info('当前榜单暂无可展示的结果。')
        return
    if show_cards:
        page_size = 6
        pages = (len(rows) + page_size - 1) // page_size
        page = st.selectbox('结果页', range(1, pages + 1),
                            format_func=lambda p: f'第 {p} / {pages} 页') if pages > 1 else 1
        _candidate_cards(rows[(page - 1) * page_size:page * page_size], now, detail_key, positions, platform)
    else:
        _comparison_table(rows, now, detail_key, positions, platform)


def _open_all_results(platform):
    st.session_state.pop(f'market_detail_{platform}_all', None)
    st.session_state.market_board = '全部结果'


@st.fragment(run_every=12)
def show_market_scan(key, platforms, mobile=False):
    try:
        _market_board(key, platforms, mobile)
    except sqlite3.Error:
        st.error('无法访问全盘扫描数据库，请检查 SQLite 文件与目录权限。')

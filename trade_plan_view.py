import time

import streamlit as st

from decision_summary import decision_evidence
from market_signals import SIGNALS
from trade_availability import EXIT_LABELS, delivery_status, delivery_text, exit_state
from trade_plan import trade_plan


def position_average(position):
    if position and position['quantity_costed'] == position['quantity']:
        return position['known_cost_cents'] / (100 * position['quantity'])
    return None


def show_trade_plan(row, position, namespace, *, judgment=None, platform=None):
    now = time.time()
    held = position['quantity'] if position else 0
    average = position_average(position)
    personal = position and not position.get('exit_tracking', True)
    plan = trade_plan(row, now, holding=held, average_cost=average) if row['signal'] != 'sell' or (held and not personal) else None
    title = (plan['title'] if plan else judgment or ('市场偏弱' if row['signal'] == 'sell' else SIGNALS[row['signal']]))
    if personal and row['signal'] == 'sell':
        title = '自用 · 出手追踪已取消'
    delivery = delivery_status(position, platform or row.get('platform'), now) if held else None
    blocked_exit = None
    if delivery and plan and plan['steps'] and row['signal'] == 'sell':
        state = exit_state(delivery, row['quote_at'])
        if state != 'ready':
            blocked_exit = title = EXIT_LABELS[state]
    score = ' · '.join(f'{label} {row[key]:.1f} 分' for key, label in (('buy', '买入'), ('sell', '出手'))
                       if row.get(key) is not None)
    coverage = row.get('coverage')
    with st.container(border=True):
        st.markdown(f'#### 综合判断 · {title}')
        if score and coverage is not None:
            st.caption(f'{score} · 数据覆盖 {coverage}/100')
        if plan and not plan['steps']:
            st.warning(plan['summary'])
        if delivery:
            st.caption(delivery_text(delivery, now))
        if blocked_exit:
            st.warning('当前行情转弱。确认可交付后，按解锁后的新报价重新评估出手。')
        for evidence in decision_evidence(row):
            st.write(evidence)
        net = (row.get('metrics') or {}).get('net_bid')
        if average is not None and net is not None:
            diff = net - average
            pnl = f'{diff:+,.2f} 元' if average == 0 else f'{diff:+,.2f} 元（{diff / average:+.1%}）'
            st.caption(f'按登记成本 ¥{average:,.2f} 估算，当前求购扣费后每件盈亏 {pnl}。')
        if plan is None or not plan['steps'] or blocked_exit:
            return
        if row['signal'] == 'buy':
            entered = st.number_input(
                '此款可用预算（元）', value=None, min_value=0., max_value=10_000_000., step=50.,
                placeholder='留空查看试单条件',
                key=f'{namespace}_budget', help='填写扣除已有及待成交资金后，愿意为这款预留的预算。输入 0 表示暂时没有可用资金。',
            )
            plan = trade_plan(row, now, budget=entered)
        elif delivery:
            maximum = delivery['available']
            sellable = st.number_input(
                '本次可实际交付件数', min_value=0, max_value=maximum, value=maximum, step=1,
                key=f'{namespace}_sellable_{maximum}', help='上限按已核验的可交付库存计算，请扣除已挂单或待交付的件数。',
            )
            plan = trade_plan(row, now, holding=held, sellable=sellable, average_cost=average)
        st.write(f'**{plan["summary"]}**')
        if row['signal'] == 'buy':
            st.caption(f'按目前求购价扣费，每件估算到手 ¥{plan["net_bid"]:,.2f}，'
                       f'比计划入场价低 ¥{plan["exit_gap"]:,.2f}。解锁时请按新盘口重算。')
            st.caption(f'日线前 10 期支撑 ¥{plan["support"]:,.2f}、压力 ¥{plan["resistance"]:,.2f}。'
                       f'按限价入场并假设在这两个价位卖出，扣费后分别约 '
                       f'{plan["support_return"]:+.1%} 和 {plan["resistance_return"]:+.1%}。')
        for index, step in enumerate(plan['steps'], start=1):
            st.markdown(f'{index}. {step}')
        st.caption('金额按当前费率估算。平台额外费用计入实际成本，收益目标随新报价复核。')

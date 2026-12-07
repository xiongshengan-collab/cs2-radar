import time

import streamlit as st

from trade_plan import trade_plan


def position_average(position):
    if position and position['quantity_costed'] == position['quantity']:
        return position['known_cost_cents'] / (100 * position['quantity'])
    return None


def show_trade_plan(row, position, namespace):
    now = time.time()
    held = position['quantity'] if position else 0
    plan = trade_plan(row, now, holding=held, average_cost=position_average(position))
    if plan is None:
        return
    with st.container(border=True):
        st.markdown(f'#### 操作计划 · {plan["title"]}')
        if not plan['steps']:
            st.warning(plan['summary'])
            return
        if row['signal'] == 'buy':
            entered = st.number_input(
                '此款可用预算（元）', value=None, min_value=0., max_value=10_000_000., step=50.,
                placeholder='留空查看试单条件',
                key=f'{namespace}_budget', help='填写扣除已有及待成交资金后，愿意为这款预留的预算。输入 0 表示暂时没有可用资金。',
            )
            plan = trade_plan(row, now, budget=entered)
        elif held:
            sellable = st.number_input(
                '已确认现在可交易的件数', min_value=0, max_value=held, step=1,
                key=f'{namespace}_sellable_{held}', help='以 Steam 库存限制与所选平台可交付件数为准。',
            )
            plan = trade_plan(row, now, holding=held, sellable=sellable, average_cost=position_average(position))
        st.write(f'**{plan["summary"]}**')
        if row['signal'] == 'buy':
            st.caption(f'按目前求购价扣费，每件估算到手 ¥{plan["net_bid"]:,.2f}，'
                       f'比计划入场价低 ¥{plan["exit_gap"]:,.2f}。解锁时请按新盘口重算。')
            with st.expander('支撑压力与扣费情景'):
                st.write(f'日线近 10 期支撑 ¥{plan["support"]:,.2f}，压力 ¥{plan["resistance"]:,.2f}。')
                st.caption(f'按限价入场并假设随后能在支撑或压力价卖出，扣费后分别约 '
                           f'{plan["support_return"]:+.1%} 和 {plan["resistance_return"]:+.1%}。'
                           '实际卖出取决于可交易时间和届时盘口。')
        for index, step in enumerate(plan['steps'], start=1):
            st.markdown(f'{index}. {step}')
        st.caption('金额按当前费率估算。平台额外费用计入实际成本，收益目标随新报价复核。')

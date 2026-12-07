import sqlite3
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import streamlit as st

from market_volume import SALES_STALE, SALES_TTL, read_sales, refresh_sales, volume_check

KLINE_SIDES = {'buy': '偏强', 'sell': '偏弱', 'neutral': '方向未确认', 'missing': '数据不足'}
WINDOW_LABELS = {'24h': '近 24 小时', '7d': '近 7 天', '30d': '近 30 天'}
JOINT_LABELS = {
    'support': '成交支持 K 线', 'conflict': '成交与 K 线方向相反',
    'lead': '成交放量，K 线方向待确认', 'unconfirmed': '等待共同确认',
}


def show_volume(item, scope, technical, *, embedded=False):
    key = f'sales_{scope}_{item}'
    panel = st.container() if embedded else st.expander('成交量与 K 线一起看', expanded=True)
    with panel:
        st.caption('K 线使用当前查看的平台。成交件数与成交中位价来自 Skinport 同款同外观，反映该平台的成交。')
        try:
            fetched_at, versions = read_sales(item)
            now = time.time()
            due = fetched_at is None or now - fetched_at >= SALES_TTL
            if due and st.button('获取成交量' if fetched_at is None else '刷新成交量', key=key):
                with st.spinner('正在查询 Skinport 实际成交…'):
                    message = refresh_sales([item])
                if message:
                    st.info(message)
                fetched_at, versions = read_sales(item)
        except sqlite3.Error:
            st.info('暂时无法读取成交记录。')
            return None
        if fetched_at is None:
            st.caption('候选和在售异动会自动补查。也可点上方直接查询这一外观。')
            return None
        stamp = datetime.fromtimestamp(fetched_at, ZoneInfo('Asia/Shanghai')).strftime('%m-%d %H:%M')
        st.caption(f'成交统计读取于 {stamp}（北京时间）')
        if not versions:
            st.caption('Skinport 暂未返回这一确切市场名的成交统计。')
            return None
        if len(versions) == 1 and versions[0]['version'] is None:
            record = versions[0]
        else:
            st.caption('此市场名有特殊版本口径，选中的成交数据只适用于该版本。')
            choices = {record['version'] or '未细分版本': record for record in versions}
            selected = st.selectbox('Skinport 版本', list(choices), index=None, key=f'{key}_version')
            if selected is None:
                return None
            record = choices[selected]
        shown = record['windows']
        st.dataframe([{
            '成交窗口': label,
            '成交件数': shown.get(period, {}).get('volume'),
            '成交中位价（元）': shown.get(period, {}).get('median'),
        } for period, label in WINDOW_LABELS.items()], hide_index=True)
        now = time.time()
        check = volume_check(technical, fetched_at, versions, now)
        if check is None:
            if now - fetched_at > SALES_STALE:
                st.caption('成交统计已有两个小时，刷新后再做联合判断。')
            elif not technical:
                st.caption('取得日线和周线后，可以判断成交是否支持 K 线方向。')
            return None
        st.write(f'**{check["label"]}**')
        for period, label in (('day', '日线 / 近 24 小时'), ('week', '周线 / 近 7 天')):
            entry = check['periods'][period]
            caption = f'{label} · K 线{KLINE_SIDES[entry["kline"]]} · {JOINT_LABELS[entry["status"]]}'
            sales = entry['sales']
            if sales:
                caption += f' · {sales["label"]}'
                if sales['multiple'] is not None:
                    caption += f' · 成交量为前段同期折算的 {sales["multiple"]:.2f} 倍'
                if sales['price_move'] is not None:
                    caption += f' · 成交中位价较长窗口 {sales["price_move"]:+.1f}%'
            st.caption(caption)
        st.caption('量能对比先扣除近期成交，再把余下时段折算成同样长的窗口。放量确认要求至少 1.5 倍，且成交中位价变动达到 2%。')
        return check

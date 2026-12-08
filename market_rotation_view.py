from urllib.parse import urlencode

import streamlit as st

from market_item_graph import CATALOG_SOURCE
from market_rotation import EDGE_LABEL, MAX_LAGGARD_DAY, MAX_LAGGARD_WEEK, rotation_status
from trade_availability import beijing_time


def show_rotation(report, platform):
    st.subheader('龙头与未拉升观察')
    if report is None:
        st.info('等待所选平台生成联动样本。持续扫描时会定期更新。')
        return
    st.caption(f'北京时间 {beijing_time(report["computed_at"])} · 同平台饰品可比 {report["comparable"]:,}'
               f' / {report["eligible"]:,} 款 · 武器箱有效报价 {report["case_quotes"]} / {report["case_total"]} 个'
               f' · 武器箱可比 {report["case_comparable"]} 个')
    if report['leaders']:
        st.markdown('#### 已确认领涨')
        st.dataframe([{
            '口径': row['kind'], '板块或收藏品': row['group'], '领涨饰品': row['label'],
            '24 小时涨幅': f'{row["day"]:+.1f}%', '最近 1 小时前涨幅': f'{row["past"]:+.1f}%',
            '在售变化': f'{row["supply_delta"]:+,} 件', '近价求购变化': f'{row["demand_delta"]:+,} 件',
        } for row in report['leaders']], hide_index=True)
    else:
        st.info('暂未确认同时有早先上涨和盘口支持的龙头。')
    if report.get('cases'):
        with st.expander('武器箱参考报价'):
            st.dataframe([{
                '武器箱': row['label'], '最低在售': f'¥{row["price"]:,.2f}', '在售': row['supply'],
                '近价求购': row['demand'], '报价时间（北京时间）': beijing_time(row['quote_at']),
                '24 小时变化': f'{row["day"]:+.1f}%' if row['day'] is not None else '积累对照样本',
            } for row in report['cases']], hide_index=True)

    st.markdown('#### 未拉升跟随观察')
    targets = report['targets']
    if not targets:
        st.info('当前没有满足时序、涨幅差与盘口检查的跟随品。')
    else:
        options = {'all': '全部关系', **EDGE_LABEL}
        kind = st.selectbox('筛选传导路径', options, format_func=options.get, key=f'rotation_path_{platform}')
        matched = [entry for entry in targets if kind == 'all' or kind == entry['kind']]
        if not matched:
            st.info('当前这个路径暂无通过盘口筛选的饰品。')
        else:
            shown = matched[:40]
            st.dataframe([{
                '饰品': row['label'], '观察分': row['score'], '关联路径': EDGE_LABEL[row['kind']],
                '板块或来源': row['group'], '龙头': row['leader_label'],
                '龙头 / 本品 24 小时': f'{row["leader_day"]:+.1f}% / {row["day"]:+.1f}%',
                '近 7 日': f'{row["week"]:+.1f}%' if row['week'] is not None else '待核验',
                '在售 / 近价求购': f'{row["supply_delta"]:+,} / {row["demand_delta"]:+,} 件',
                '在售占观测存世': f'{row["listing_ratio"]:.3f}%',
                '状态': rotation_status(row),
            } for row in shown], hide_index=True)
            entries = {row['item']: row for row in shown}
            item = st.selectbox('选择一件查看依据', entries, index=None, format_func=lambda name: entries[name]['label'])
            if item is not None:
                st.write(entries[item]['relation'])
                st.link_button('打开这个饰品的综合判断', '?' + urlencode({'view': 'market', 'platform': platform, 'item': item}))
    with st.expander('联动口径与来源'):
        st.write('同平台先比较 24 小时在售价，再用约 1 小时前的快照核对龙头是否已经起涨。'
                 '板块领涨需要同类上涨扩散，直连路径核对箱内产出或同收藏品下一档稀有度。')
        st.write(f'候选 24 小时涨幅最多 {MAX_LAGGARD_DAY:g}%。在售收缩且近价求购增加时优先复核。'
                 '有箱内或收藏品关系但承接尚未同时出现的品列为预观察。'
                 f'近 7 日涨幅有数据时上限为 {MAX_LAGGARD_WEEK:g}%。缺日周线或 7 日样本会标明待核验。'
                 '观察分用于复核排序，买入仍按单品的日周线、盘口和限价判断。')
        st.write('在售占观测存世来自所选平台在售和 SteamDT 存世样本。'
                 '掉落轮换、开箱消耗、再发行和替代来源都会改变供给。')
        st.write(f'[收藏品与箱内清单]({CATALOG_SOURCE}) · '
                 '[Valve 普通汰换规则](https://help.steampowered.com/en/faqs/view/0151-608B-BCAA-D7D5) · '
                 '[Valve 隐秘级汰换更新](https://www.counter-strike.net/newsentry/516350567072662004?l=english)')

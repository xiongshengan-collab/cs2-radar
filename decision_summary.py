from market_signals import TIMEFRAMES, behavior_note, early_entry_limit
from market_rotation import EDGE_LABEL, rotation_status


TREND_LABELS = {'buy': '偏强', 'sell': '偏弱', 'neutral': '方向未确认', 'missing': '待核验'}
VOLUME_LABELS = {'support': '支持 K 线', 'conflict': '与 K 线相反', 'lead': '等待 K 线确认'}


def _trend_and_volume(row, compact):
    technical = row.get('technical')
    if not technical:
        return ''
    check = row.get('volume_check') or {}
    observations = []
    for period, (label, _) in TIMEFRAMES.items():
        candle = technical.get(period, {})
        trend = candle.get('side', 'missing')
        description = '企稳，趋势待确认' if period == 'week' and row.get('buy_stage') == 'early' else TREND_LABELS[trend]
        observation = f'{label}{description}'
        details = []
        if not compact and trend != 'missing' and (chart := candle.get('chart')):
            last = chart[-1]
            if all(last.get(field) is not None for field in ('c', 'ma5', 'ma20')):
                details.append(f'收盘 ¥{last["c"]:,.2f}，MA5 {last["ma5"]:,.2f}，MA20 {last["ma20"]:,.2f}')
        entry = check.get('periods', {}).get(period, {})
        if (sales := entry.get('sales')) and sales.get('label'):
            status = VOLUME_LABELS.get(entry.get('status'))
            details.append(sales['label'])
            if status:
                details.append(status)
            if not compact and sales.get('volume') is not None:
                details.append(f'{sales["volume"]:,} 件')
                if sales.get('multiple') is not None and sales['volume'] > 0:
                    details.append(f'基准的 {sales["multiple"]:.2f} 倍')
        if details:
            observation += f'（{"，".join(details)}）'
        observations.append(observation)
    if long := row.get('long'):
        observations.append(f'{long.get("trend", "长线")} {long["score"]:.1f}/100')
    else:
        observations.append('长线周线样本不足')
    source = '（成交来自 Skinport 同款同外观）' if check else '，同款成交待核验'
    text = ' · '.join(observations) + source + '。'
    if not compact and check.get('blocked_side'):
        text += f' {check["label"]}。'
    if not compact and row.get('buy_volume_points'):
        text += f' 成交佐证实际调整买入分 {row.get("buy_volume_effect", 0):+.1f}。'
    if not compact and long and long.get('evidence'):
        text += f' {long["evidence"]}'
    return text


def _current_book(row):
    metrics = row.get('metrics') or {}
    if metrics.get('ask') is None:
        return ''
    parts = [f'最低在售 ¥{metrics["ask"]:,.2f}']
    if metrics.get('supply') is not None:
        parts.append(f'在售 {metrics["supply"]:,} 件')
    demand = metrics.get('demand')
    parts.append(f'近价求购 {demand:,} 件' if demand is not None else '近价求购量待核验')
    for key, label in (('bid', '求购报价'), ('reference', '同款参考价'), ('net_bid', '扣费到手估算')):
        if metrics.get(key) is not None:
            parts.append(f'{label} ¥{metrics[key]:,.2f}')
    if metrics.get('net_gap') is not None:
        parts.append(f'扣费后与在售价差 {metrics["net_gap"]:.1f}%')
    ceiling = metrics.get('buy_ceiling')
    if row.get('buy_stage') == 'early':
        ceiling = early_entry_limit(row.get('technical') or {}, metrics)
    if ceiling is not None and row.get('signal') != 'sell':
        parts.append(f'参考买入上限 ¥{ceiling:,.2f}')
    return ' · '.join(parts) + '。'


def _book_movement(row):
    windows = []
    for period in ('1', '24'):
        sampled = (row.get('flow') or {}).get(period, {})
        changes = []
        for field, label in (('price', '在售价'), ('supply', '在售'), ('demand', '近价求购')):
            pct = sampled.get(f'{field}_pct')
            if pct is not None:
                changes.append(f'{label} {pct:+.1f}%')
            elif field != 'price' and sampled.get(field) is not None:
                changes.append(f'{label} {sampled[field]:+,.0f} 件')
        if changes:
            hours = sampled.get('elapsed_hours', float(period))
            windows.append(f'约 {hours:.1f} 小时内' + '、'.join(changes))
    return '。'.join(windows) + '。' if windows else ''


def decision_evidence(row, *, compact=False):
    """Explain the current decision using only the evidence in its observation."""
    reason = row.get('reason', '').strip()
    side = row.get('signal')
    if side not in ('buy', 'sell'):
        side = (row.get('behavior_block') or {}).get('side') or row.get('candidate')
    if side not in ('buy', 'sell'):
        buy, sell = row.get('buy') or 0, row.get('sell') or 0
        side = 'buy' if buy > sell else 'sell' if sell > buy else None
    if side:
        pattern = behavior_note(row, side)
    else:
        labels = list(dict.fromkeys(p['label'] for p in row.get('patterns', [])))
        pattern = f'盘面观察 {"、".join(labels[:3])}，买卖方向待确认。' if labels else ''
    evidence = [reason, _trend_and_volume(row, compact), pattern]
    if entry := row.get('low_entry'):
        book = row['book_support']
        message = f'低位承接迹象。{entry["evidence"]}{book["evidence"]}'
        if not compact:
            message += book['note'] + entry['sales']
        evidence.append(message)
    if rotation := row.get('rotation'):
        points = row.get('buy_rotation_points', 0)
        impact = f'，综合买入分 {points:+.1f} 分' if points else ''
        line = (f'{EDGE_LABEL[rotation["kind"]]}「{rotation["group"]}」{impact}。'
                f'龙头 {rotation["leader_label"]} 24 小时 {rotation["leader_day"]:+.1f}%，'
                f'本品 {rotation["day"]:+.1f}%。')
        if not compact:
            week = (f'近 7 日 {rotation["week"]:+.1f}%（{rotation["week_source"]}）。'
                    if rotation['week'] is not None else '')
            line += (f'在售 {rotation["supply_delta"]:+,} 件，近价求购 {rotation["demand_delta"]:+,} 件。'
                     f'在售约占 SteamDT 观测存世的 {rotation["listing_ratio"]:.3f}%。'
                     f'{week}{rotation["relation"]}')
            if row['signal'] != 'buy' or rotation.get('extended'):
                line += f'{rotation_status(rotation)}。'
        evidence.append(line)
    if not compact:
        if structure := row.get('item_structure'):
            parts = []
            for key, label in (('collections', '收藏品'), ('rarities', '稀有度'), ('cases', '已核实武器箱来源')):
                if names := structure.get(key):
                    tail = f'等 {len(names)} 个' if len(names) > 3 else ''
                    parts.append(f'{label} {"、".join(names[:3])}{tail}')
            if parts:
                evidence.append(' · '.join(parts) + '。')
            for description, source in structure.get('supply_history', ()):
                evidence.append(f'{description}。[Valve 更新]({source})')
        evidence.extend((_current_book(row), _book_movement(row)))
        seen = reason
        for risk in (*row.get('flags', []), *row.get('notes', [])):
            if risk and risk not in seen:
                evidence.append(risk)
                seen += ' ' + risk
    return tuple(filter(None, evidence))

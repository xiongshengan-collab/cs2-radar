from statistics import median

import pandas as pd

from candle_patterns import additional_patterns
from market_entry import LOW_ENTRY_STAGE, TRIAL_STAGES, book_support, entry_heat, low_entry
from market_rotation import MAX_LAGGARD_DAY, MAX_LAGGARD_WEEK, MAX_ROTATION_POINTS, REPORT_MAX_AGE
from market_volume import buy_volume_points, early_volume_conflict
from radar_core import MAX_EFFECTIVE_SPREAD, flow_changes, indicators

REFERENCE_PLATFORMS = ('BUFF', 'YOUPIN', 'C5')
SIGNALS = {
    'buy': '确认买入', 'sell': '出手观察', 'risk': '报价复核', 'volatile': '价格异动',
    'liquidity': '流动性不足', 'incomplete': '求购数据不足',
    'wait': '继续观察', 'review': '待日周线复核', 'unpriced': '报价不足',
}
WEIGHTS = {
    '同款参考价': 18, '求购与在售': 12, '24 小时价格': 12,
    '1 小时价格': 6, '在售量变化': 6, '求购量变化': 6, '日线': 20, '周线': 20,
}
TIMEFRAMES = {'day': ('日线', 1), 'week': ('周线', 7)}
MIN_STOCK = 5
MAX_REFERENCE_DRIFT = 12
ACTION_QUOTE_AGE = 1800
BUY_SCORE_MIN = 60
BUY_STRONG = 75
EARLY_BUY_MIN = 42
EARLY_BUY_MAX = 59.9
EARLY_WEEK_MAX = 12
BEHAVIOR_VERSION = 5
CANDLE_PATTERN_DIRECTIONS = {
    'morning_star': 1, 'evening_star': -1, 'bullish_engulfing': 1, 'bearish_engulfing': -1,
    'inside_breakout': 1, 'inside_breakdown': -1, 'double_bottom': 1, 'double_top': -1,
}
BEHAVIOR_DIRECTIONS = {
    **CANDLE_PATTERN_DIRECTIONS,
    'bull_trap': -1, 'bear_trap': 1, 'upper_rejection': -1, 'lower_rejection': 1,
    'distribution': -1, 'failed_breakout': -1, 'accumulation': 1, 'accumulation_watch': 1, 'shakeout': 1,
}
BUY_MAX_ADJUSTMENT = 6
ACTION_SCORE_MIN = 50
ACTION_COVERAGE_MIN = 70
ACTION_MARGIN_MIN = 10
SUPPLY_WINDOWS = {1: (10, 20), 24: (15, 25)}
SUPPLY_STATES = {
    'support': '承接迹象', 'pressure': '供给压力', 'unverified': '待核对报价',
    'drop': '在售减少', 'rise': '在售增加',
}


def _points(weight, strength, threshold, full, floor=.5):
    fraction = max(0., min(1., (strength - threshold) / (full - threshold)))
    return round(weight * (floor + (1 - floor) * fraction), 1)


def _reference(frame, current):
    if current.platform not in REFERENCE_PLATFORMS:
        return None, []
    peers = frame.loc[
        frame.platform.isin(REFERENCE_PLATFORMS)
        & (frame.platform != current.platform)
        & frame.valid
        & (frame.sellCount >= MIN_STOCK)
        & ((frame.updateTime - current.updateTime).abs() <= 1800)
    ]
    if len(peers) < 2:
        return None, []
    return median(peers.sellPrice), list(zip(peers.platform, peers.sellPrice))


def _supply_events(changes, supply, demand, flags):
    events = []
    for hours, (min_count, min_pct) in SUPPLY_WINDOWS.items():
        change = changes.get(hours, {})
        pct = change.get('supply_pct')
        if pct is None or abs(pct) < min_pct or abs(change['supply']) < min_count:
            continue
        old = int(change['baseline_supply'])
        if old < MIN_STOCK:
            continue
        price, order_pct, order_delta = change['price_pct'], change['demand_pct'], change['demand']
        order_usable = (demand is not None and order_pct is not None and price is not None
                        and min(demand, demand - order_delta) >= MIN_STOCK)
        kind = 'drop' if supply < old else 'rise'
        if flags:
            kind = 'unverified'
        elif order_usable and kind == 'drop' and -1.5 <= price <= 3 and order_pct >= 20 and order_delta >= MIN_STOCK:
            kind = 'support'
        elif order_usable and kind == 'rise' and -3 <= price <= 1.5 and order_pct <= -20 and order_delta <= -MIN_STOCK:
            kind = 'pressure'
        events.append({
            'hours': hours, 'baseline_at': change['baseline_at'], 'old_supply': old, 'supply': supply,
            'supply_pct': float(pct), 'price_pct': float(price) if price is not None else None,
            'demand_delta': int(order_delta) if order_delta is not None else None, 'kind': kind,
        })
    return events


def _review_status(flags, kinds):
    if kinds == {'price_move'}:
        return 'volatile', flags[0] + ' 观察下轮报价及日周线。'
    return 'risk', '先复核报价与挂单条件。' + flags[0]


def _volatile_book(supply, net_gap):
    return (supply or 0) >= MIN_STOCK and net_gap is not None and net_gap < 15


def assess(frame, platform, history_frame, fee):
    flags, liquidity, notes, rules = [], [], [], []
    review_types = set()

    def check(name, side, evidence, strength=0., threshold=0., full=1.):
        weight = WEIGHTS[name]
        points = _points(weight, strength, threshold, full) if side in ('buy', 'sell') else 0.
        rules.append({'name': name, 'weight': weight, 'side': side, 'points': points, 'evidence': evidence})

    def unavailable(name, reason):
        check(name, 'missing', reason)

    current_rows = frame.loc[frame.platform == platform]
    current = None if current_rows.empty else current_rows.iloc[0]
    raw = {
        'raw_supply': int(current.sellCount) if current is not None and pd.notna(current.sellCount) else None,
        'raw_demand': int(current.biddingCount) if current is not None and pd.notna(current.biddingCount) else None,
        'raw_bid': float(current.biddingPrice) if current is not None and pd.notna(current.biddingPrice) else None,
        'source_time': int(current.updateTime) if current is not None and pd.notna(current.updateTime) else None,
    }
    if current is None or not current.valid or current.sellCount == 0:
        supply_events = []
        if current is None:
            reason = '所选平台没有返回报价。'
        elif not current.valid:
            reason = f'所选平台报价无效。{current.status}。'
        else:
            reason = '所选平台返回的在售量为 0。'
            supply_events = _supply_events(flow_changes(history_frame, current), 0, None, [reason])
        return {
            'signal': 'unpriced', 'buy': None, 'sell': None, 'coverage': 0, 'quote_at': None,
            'reason': reason, 'flags': [], 'rules': [], 'metrics': raw, 'supply_events': supply_events,
        }

    ask = float(current.sellPrice)
    supply = int(current.sellCount)
    demand = int(current.effective_demand) if pd.notna(current.effective_demand) else None
    bid = float(current.biddingPrice) if current.bid_valid and current.biddingCount else None
    spread = float(current.spread) if bid is not None else None
    net_bid = bid * (1 - fee) if bid is not None else None
    net_gap = (1 - net_bid / ask) * 100 if net_bid is not None else None
    ratio = demand / supply if demand is not None else None

    if supply < MIN_STOCK:
        liquidity.append(f'仅 {supply} 件在售，最低挂单容易被单笔报价改变。')
    if not current.bid_valid:
        reported_bid = current.biddingPrice
        has_reported_bid = pd.notna(reported_bid) and (raw['raw_demand'] or 0) > 0
        if has_reported_bid and reported_bid > ask:
            flags.append(f'求购价 {reported_bid:,.2f} 高于在售价 {ask:,.2f}，需要核对挂单条件。')
            review_types.add('bid_cross')
        elif has_reported_bid and 0 < reported_bid < .5 * ask:
            liquidity.append(f'接口求购价 {reported_bid:,.2f} 低于在售价一半，退出成本较高。')
        else:
            notes.append('求购价格与数量缺少可相互验证的记录。')
    elif demand is None:
        notes.append('求购价离最低在售价超过 5%，这批求购量不计入近价盘口。')
    elif demand < MIN_STOCK:
        liquidity.append(f'仅 {demand} 件近价求购，退出依赖少量挂单。')
    if spread is not None and (spread >= 12 or net_gap >= 15):
        liquidity.append(f'买卖价差 {spread:.1f}%，按设置费率估算，买入后按求购价卖出的差额为 {net_gap:.1f}%。')

    ref, peers = _reference(frame, current)
    enough_ref = ref is not None
    if enough_ref and (max(p for _, p in peers) - min(p for _, p in peers)) / ref * 100 > MAX_REFERENCE_DRIFT:
        notes.append('其他有效平台报价相差超过 12%，参考价有分歧，本项暂停计分。')
        enough_ref = False
    buy_ceiling = modeled_edge = None
    if enough_ref:
        deviation = (ask / ref - 1) * 100
        modeled_edge = (ref * (1 - fee) / ask - 1) * 100
        buy_ceiling = min(.96 * ref, ref * (1 - fee) / 1.02)
        if abs(round(deviation, 8)) >= 20:
            flags.append(f'在售价较同款参考中位价偏离 {deviation:+.1f}%，需要复核挂单。')
            review_types.add('reference_gap')
            side = 'neutral'
        elif ask <= buy_ceiling:
            side = 'buy'
        else:
            side = 'sell' if deviation >= 5 else 'neutral'
        evidence = (
            f'在售价 {ask:,.2f}，较另外 {len(peers)} 个平台中位价 {ref:,.2f} 偏离 {deviation:+.1f}%。'
            f'假设未来能按参考价卖出，扣费后相对当前在售价为 {modeled_edge:+.1f}%。'
        )
        if side == 'buy':
            check('同款参考价', side, evidence, modeled_edge, 2, 10)
        else:
            check('同款参考价', side, evidence, deviation, 5, 15)
    else:
        unavailable('同款参考价', '需要 BUFF、悠悠有品、C5 中另外两家的同款有效报价，更新时间差不超过 30 分钟。')

    changes = flow_changes(history_frame, current)
    support = (book_support(history_frame, current, changes, MIN_STOCK)
               if not flags and not liquidity and bid is not None and demand is not None
               and net_gap is not None and net_gap <= 10 else None)
    weak_price = (
        enough_ref and ask >= ref * 1.05
        or any(changes.get(h, {}).get('price_pct') is not None and changes[h]['price_pct'] <= -threshold
               for h, threshold in ((1, 2), (24, 4)))
    )
    if ratio is None:
        unavailable('求购与在售', '所选平台缺少距最低在售价 5% 以内的可用求购数据。')
    else:
        side = 'buy' if ratio >= 1.2 and demand >= MIN_STOCK else 'neutral'
        if ratio <= 0.25 and supply >= MIN_STOCK and weak_price:
            side = 'sell'
        evidence = f'求购 {demand} 件，在售 {supply} 件，求购量为在售量的 {ratio:.2f} 倍。'
        if ratio <= .25 and not weak_price:
            evidence += '求购相对少，价格暂未显示走弱或较同款偏贵，本项计中性。'
        if side == 'buy':
            check('求购与在售', side, evidence, ratio, 1.2, 3)
        else:
            check('求购与在售', side, evidence, .25 - ratio, 0, .20)

    for hour, threshold, extreme in ((24, 4, 20), (1, 2, 8)):
        change = changes.get(hour, {})
        pct = change.get('price_pct')
        rule = f'{hour} 小时价格'
        if pct is None:
            unavailable(rule, '缺少该平台对应时间窗口的历史快照。')
        else:
            if abs(round(pct, 8)) >= extreme:
                flags.append(f'在售价约 {change["elapsed_hours"]:.1f} 小时内变化 {pct:+.1f}%，波动过大。')
                review_types.add('price_move')
            if '价格与在售量同向变化' in change['alerts']:
                notes.append(f'约 {change["elapsed_hours"]:.1f} 小时内价格和在售量同向变化，留意后续供需。')
            side = 'buy' if pct >= threshold else 'sell' if pct <= -threshold else 'neutral'
            check(rule, side, f'同平台在售价约 {change["elapsed_hours"]:.1f} 小时内变化 {pct:+.1f}%。',
                  abs(pct), threshold, extreme)

    supply_events = _supply_events(changes, supply, demand, flags)
    for field, label in (('supply', '在售量'), ('demand', '求购量')):
        rule = label + '变化'
        pct_field = f'{field}_pct'
        hours = (24, 1) if field == 'demand' and support and support['sustained'] else (1, 24)
        change = next((changes[h] for h in hours if changes.get(h, {}).get(pct_field) is not None), None)
        if change is None:
            unavailable(rule, '需要同平台的有效历史挂单量，且历史基数大于 0，才能计算变化幅度。')
            continue
        if field == 'supply':
            verified = [event for event in supply_events if event['kind'] in ('support', 'pressure')]
            kinds = {event['kind'] for event in supply_events}
            if verified and not {'support', 'pressure'} <= kinds:
                event = verified[0]
                side = 'buy' if event['kind'] == 'support' else 'sell'
                check(rule, side, f'{event["hours"]} 小时窗口在售 {event["old_supply"]} → {supply} 件'
                      f'（{event["supply_pct"]:+.1f}%），价格和求购变化支持{SUPPLY_STATES[event["kind"]]}。',
                      abs(event['supply_pct']), SUPPLY_WINDOWS[event['hours']][1], 60)
            else:
                check(rule, 'neutral', '已比较同平台在售量，价格和求购尚未共同支持一个方向。')
            continue
        amount, pct = change[field], change[pct_field]
        side = 'neutral'
        if abs(amount) >= MIN_STOCK and abs(pct) >= 20:
            favorable = amount < 0 if field == 'supply' else amount > 0
            side = 'buy' if favorable else 'sell'
        check(rule, side, f'同平台{label}约 {change["elapsed_hours"]:.1f} 小时内变化 {amount:+.0f} 件（{pct:+.1f}%）。',
              abs(pct), 20, 60)

    coverage, buy, sell = _totals(rules)
    leading = 'buy' if buy > sell else 'sell'
    # Direction needs evidence beyond the order book (a reference price or price history).
    price_basis = any(
        rule['side'] == leading for rule in rules
        if rule['name'] in ('同款参考价', '24 小时价格', '1 小时价格')
    )
    directional = coverage >= 30 and max(buy, sell) >= 18 and abs(buy - sell) >= 8 and price_basis
    buy_setup = (not flags and not liquidity and demand is not None and bid is not None and buy_ceiling is not None
                 and ask <= buy_ceiling and net_gap is not None and net_gap <= 10)
    candidate = None
    if flags:
        signal, reason = _review_status(flags, review_types)
    elif liquidity:
        signal = 'liquidity'
        reason = liquidity[0]
    elif bid is None or demand is None:
        signal = 'incomplete'
        if bid is not None and spread is not None:
            reason = (f'在售价 {ask:,.2f}，接口求购价 {bid:,.2f}，相差 {spread:.1f}%。'
                      f'等待价差回到 {MAX_EFFECTIVE_SPREAD}% 以内并有可验证的求购数量。')
        else:
            reason = f'需要有效求购价和数量，且求购价距最低在售价在 {MAX_EFFECTIVE_SPREAD}% 以内。'
    elif buy_setup or support or (directional and leading == 'sell'):
        signal, candidate = 'review', 'sell' if directional and leading == 'sell' else 'buy'
        evidence = [rule['evidence'] for rule in rules if rule['side'] == candidate]
        reason = '等待日线和周线复核。' + ' '.join(evidence[:2])
    else:
        signal = 'wait'
        if directional and leading == 'buy':
            reason = '买入价未满足参考价上限或当前买卖成本过高。'
        elif coverage < 30:
            reason = '已记录盘口，继续积累参考报价或历史快照。'
        else:
            reason = '已取得报价，支持同一方向的证据不足。'
    for label, _ in TIMEFRAMES.values():
        unavailable(label, '等待符合复核条件后获取该周期的 K 线，也可在详情中查看。')
    flow = {
        str(hours): {field: float(change[field]) for field in
                     ('elapsed_hours', 'supply', 'demand', 'supply_pct', 'demand_pct', 'price_pct')
                     if change[field] is not None}
        for hours, change in changes.items()
    }
    meaningful_flow = any(
        abs(change.get('demand_pct', 0)) >= 20 and abs(change.get('demand', 0)) >= MIN_STOCK
        for change in flow.values()
    )
    review_supply = any(event['kind'] != 'unverified' for event in supply_events)
    review_volatile = signal == 'volatile' and _volatile_book(supply, net_gap)
    needs_review = bool(candidate is not None or review_supply or review_volatile or (
        supply >= MIN_STOCK and demand is not None and not flags and not liquidity
        and (meaningful_flow or max(buy, sell) >= 12)
    ))
    return {
        'signal': signal, 'buy': buy if coverage else None, 'sell': sell if coverage else None,
        'coverage': coverage, 'quote_at': int(current.updateTime),
        'reason': reason, 'flags': flags, 'notes': liquidity + notes, 'rules': rules, 'candidate': candidate,
        'review_types': sorted(review_types),
        'flow': flow, 'needs_review': needs_review, 'buy_setup': bool(buy_setup), 'book_support': support,
        'supply_events': supply_events,
        'metrics': {
            **raw,
            'ask': ask, 'supply': supply, 'bid': bid, 'demand': demand, 'spread': spread,
            'net_bid': net_bid, 'net_gap': net_gap, 'break_even': ask / (1 - fee),
            'reference': ref if enough_ref else None, 'reference_quotes': peers,
            'buy_ceiling': buy_ceiling, 'modeled_edge': modeled_edge,
        },
    }


def _totals(rules):
    coverage = sum(rule['weight'] for rule in rules if rule['side'] != 'missing')
    buy = round(sum(rule['points'] for rule in rules if rule['side'] == 'buy'), 1)
    sell = round(sum(rule['points'] for rule in rules if rule['side'] == 'sell'), 1)
    return coverage, buy, sell


def meets_action_score(side, coverage, buy, sell, buy_raw=None, buy_stage=None):
    points, opposing = (buy, sell) if side == 'buy' else (sell, buy)
    raw = buy if buy_raw is None else buy_raw
    margin = (raw - sell) * (1 if side == 'buy' else -1) if raw is not None and sell is not None else None
    minimum = BUY_SCORE_MIN if side == 'buy' else ACTION_SCORE_MIN
    if side == 'buy' and buy_stage in TRIAL_STAGES:
        minimum = EARLY_BUY_MIN
    return (points is not None and opposing is not None and coverage >= ACTION_COVERAGE_MIN
            and points >= minimum and margin is not None and margin >= ACTION_MARGIN_MIN)


def closed_klines(frame, period, now):
    _, days = TIMEFRAMES[period]
    duration = pd.Timedelta(days=days)
    anchor = pd.Timestamp(now, unit='s', tz='UTC')
    # Treat ambiguous timestamps conservatively and keep one point per period.
    closed = frame.loc[frame.t <= anchor - duration].copy()
    calendar = closed.t.dt.tz_convert('Asia/Shanghai').dt.normalize()
    if period == 'week':
        calendar -= pd.to_timedelta((calendar.dt.dayofweek + 1) % 7, unit='d')
    closed['bucket'] = calendar
    return closed.drop_duplicates('bucket', keep='last'), anchor, duration


def candle_wicks(bar):
    span = bar['h'] - bar['l']
    if span <= 0:
        return None
    return {
        'upper': (bar['h'] - max(bar['c'], bar['o'])) / span,
        'lower': (min(bar['c'], bar['o']) - bar['l']) / span,
        'body': abs(bar['c'] - bar['o']) / span,
    }


def _wick_test(bar, support, resistance):
    wicks = candle_wicks(bar)
    if not wicks or bar['h'] - bar['l'] < .01 * bar['c']:
        return None
    if support >= resistance or (bar['l'] < support and bar['h'] > resistance):
        return None
    if wicks['upper'] >= .45 and bar['c'] < resistance and bar['h'] >= resistance * .99:
        breakout = bar['h'] >= resistance * 1.005
        return 'upper', breakout, resistance, wicks['upper']
    if wicks['lower'] >= .45 and bar['c'] > support and bar['l'] <= support * 1.01:
        breakout = bar['l'] <= support * .995
        return 'lower', breakout, support, wicks['lower']
    return None


def _grade_candles(closed, duration, side, support, resistance):
    segments = closed.bucket.diff().ne(duration).cumsum()
    continuous = closed.loc[segments.eq(segments.iloc[-1])]
    enriched = indicators(continuous)
    last, previous = enriched.iloc[-1], enriched.iloc[-2]
    rsi = float(last.RSI) if pd.notna(last.RSI) else None
    hist = float(last.HIST) if pd.notna(last.HIST) else None
    prior_hist = float(previous.HIST) if pd.notna(previous.HIST) else None
    atr = float(last.ATR14) if pd.notna(last.ATR14) and last.ATR14 > 0 else None
    extension = float((last.c - last.MA5) / atr) if atr else None
    momentum = swing = brake = 0
    trend_points = 0
    momentum_notes, swing_notes, risk = [], [], []
    if side in ('buy', 'sell'):
        trend_points = 14
        bullish = side == 'buy'
        sign = 1 if bullish else -1
        if hist is not None:
            if hist * sign > 0:
                momentum += 1
                momentum_notes.append('MACD 柱与趋势同向')
                if prior_hist is not None and (hist - prior_hist) * sign > 0:
                    momentum += 1
                    momentum_notes.append('同向动能扩大')
            else:
                momentum_notes.append('MACD 柱尚未支持当前方向')
        else:
            momentum_notes.append('MACD 柱样本不足')
        if rsi is not None and (52 <= rsi <= 75 if bullish else 25 <= rsi <= 48):
            momentum += 1
            momentum_notes.append('RSI 处于本方向的温和区间')
        elif rsi is not None:
            momentum_notes.append('RSI 未进入本方向的温和区间')

        recent, earlier = continuous.iloc[-3:], continuous.iloc[-6:-3]
        moving = recent.l.min() > earlier.l.min() if bullish else recent.h.max() < earlier.h.max()
        if moving:
            swing += 1
            swing_notes.append('近三期低点抬高' if bullish else '近三期高点下移')
        if (last.c > resistance if bullish else last.c < support):
            swing += 2
            swing_notes.append('收盘突破近十期压力' if bullish else '收盘跌破近十期支撑')
        wick = _wick_test(last, support, resistance)
        if wick and wick[1] and wick[0] == ('upper' if bullish else 'lower'):
            swing = max(0, swing - 1)
            swing_notes.append('影线试破后收回，形态加分少计 1 分' if moving else '影线试破后收回，等待下一根收盘')
        if rsi is not None and (rsi >= 80 if bullish else rsi <= 20):
            risk.append(f'RSI {rsi:.1f}，动能已处于极端区间')
        if extension is not None and extension * sign >= 2:
            risk.append(f'收盘距 MA5 已达 {abs(extension):.1f} 倍 ATR')
        if risk:
            brake = max(0, momentum + swing - 3)
    return {
        'points': trend_points + momentum + swing - brake, 'trend': trend_points, 'momentum': momentum,
        'swing': swing, 'brake': brake, 'support': support, 'resistance': resistance,
        'rsi': rsi, 'hist': hist, 'atr': atr, 'extension': extension, 'risk': risk,
        'momentum_notes': momentum_notes, 'swing_notes': swing_notes,
    }


def trend(frame, period, now):
    label, _ = TIMEFRAMES[period]
    closed, anchor, duration = closed_klines(frame, period, now)
    closed['ma5'] = closed.c.rolling(5).mean()
    closed['ma20'] = closed.c.rolling(20).mean()
    chart = [
        {
            't': int(row.t.timestamp()), 'o': row.o, 'h': row.h, 'l': row.l, 'c': row.c,
            'ma5': row.ma5 if pd.notna(row.ma5) else None,
            'ma20': row.ma20 if pd.notna(row.ma20) else None,
        }
        for row in closed.tail(30).itertuples()
    ]
    if len(closed) < 21:
        return {'side': 'missing', 'evidence': f'{label}只有 {len(closed)} 根可用，需要至少 21 根确认均线。', 'chart': chart}
    recent = closed.tail(21)
    last, previous = recent.iloc[-1], recent.iloc[-2]
    if anchor - last.t > 3 * duration or not recent.bucket.diff().iloc[1:].eq(duration).all():
        return {'side': 'missing', 'evidence': f'{label}过期或最近 21 个周期不连续。', 'chart': chart}
    if last.c > last.ma5 > last.ma20 > previous.ma20:
        side, direction = 'buy', '偏强，收盘价高于 MA5，MA5 高于 MA20，MA20 上行'
    elif last.c < last.ma5 < last.ma20 < previous.ma20:
        side, direction = 'sell', '偏弱，收盘价低于 MA5，MA5 低于 MA20，MA20 下行'
    else:
        side, direction = 'neutral', '方向未确认'
    evidence = f'{label}{direction}。收盘 {last.c:,.2f}，MA5 {last.ma5:,.2f}，MA20 {last.ma20:,.2f}。'
    distance = (last.c / last.ma20 - 1) * 100
    result = {'side': side, 'evidence': evidence, 'chart': chart, 'strength': abs(distance)}
    previous_bars = recent.iloc[-11:-1]
    support, resistance = float(previous_bars.l.min()), float(previous_bars.h.max())
    result['grade'] = _grade_candles(closed, duration, side, support, resistance)
    result['wicks'] = candle_wicks(chart[-1])
    distance_5 = (last.c / recent.iloc[-6].c - 1) * 100
    shape = '收盘跌破支撑' if last.c < support else '收盘突破压力' if last.c > resistance else '收盘仍在区间'
    if last.l < support <= last.c:
        shape += '，盘中跌破后收回'
    if last.h > resistance >= last.c:
        shape += '，冲高后回到压力下方'
    result['structure'] = (
        f'近 5 根已收盘 K 线涨跌 {distance_5:+.1f}%。此前 10 根的支撑 {support:,.2f}，'
        f'压力 {resistance:,.2f}，{shape}。'
    )
    if period == 'week' and len(closed) >= 26 and closed.bucket.tail(26).diff().iloc[1:].eq(duration).all():
        window = closed.tail(26)
        low, high = float(window.l.min()), float(window.h.max())
        slope = float((last.ma20 / closed.ma20.iloc[-5] - 1) * 100)
        eight_weeks = float((last.c / closed.c.iloc[-9] - 1) * 100)
        position = float((last.c - low) / (high - low) * 100) if high > low else 50.

        def contribution(value, full, weight):
            return max(-1., min(1., value / full)) * weight

        score = round(50 + contribution(distance, 15, 20) + contribution(slope, 8, 20)
                      + contribution(eight_weeks, 20, 10), 1)
        result['long'] = {
            'score': score, 'position': position,
            'trend': '长线偏强' if score >= 60 else '长线偏弱' if score <= 40 else '长线震荡',
            'evidence': f'处于 26 周高低区间的 {position:.0f}% 位置。收盘较周 MA20 {distance:+.1f}%，'
                        f'周 MA20 四周斜率 {slope:+.1f}%，八周价格变化 {eight_weeks:+.1f}%。',
        }
    return result


def _wick_behavior(technical, period):
    data = technical.get(period, {})
    chart = data.get('chart', [])
    if data.get('side') in (None, 'missing') or len(chart) < 11:
        return None
    label = TIMEFRAMES[period][0]
    previous_event = None
    for index in range(max(10, len(chart) - 2), len(chart)):
        bar = chart[index]
        prior = chart[index - 10:index]
        found = _wick_test(bar, min(c['l'] for c in prior), max(c['h'] for c in prior))
        if not found:
            continue
        shadow, breakout, level, fraction = found
        upper = shadow == 'upper'
        next_bar = chart[index + 1] if index + 1 < len(chart) else None
        body_edge = min(bar['o'], bar['c']) if upper else max(bar['o'], bar['c'])
        confirmed = bool(breakout and next_bar and (next_bar['c'] < body_edge if upper else next_bar['c'] > body_edge))
        if next_bar and not confirmed:
            continue
        kind, title = ('upper_rejection', '上影遇阻') if upper else ('lower_rejection', '下影获支撑')
        if breakout:
            kind, title = ('bull_trap', '疑似诱多形态') if upper else ('bear_trap', '疑似诱空形态')
        price = bar['h'] if upper else bar['l']
        boundary = '压力' if upper else '支撑'
        shadow_name = '上影线' if upper else '下影线'
        location = (f'{"越过" if upper else "跌破"}{boundary} {level:,.2f}' if breakout
                    else f'接近{boundary} {level:,.2f}')
        evidence = (f'{label}{shadow_name}占振幅 {fraction:.0%}，'
                    f'{"最高" if upper else "最低"} {price:,.2f}，{location}，'
                    f'收在 {bar["c"]:,.2f}。')
        if confirmed:
            evidence += f'后一根已收盘 K 线收在 {next_bar["c"]:,.2f}，越过前一根实体的{"下" if upper else "上"}沿。'
        pattern = {
            'kind': kind, 'label': title, 'evidence': evidence, 'period': period,
            'at': bar.get('t'), 'price': price, 'confidence': 'confirmed' if confirmed else 'shape',
        }
        if confirmed:
            previous_event = pattern
        else:
            return previous_event or pattern
    return previous_event


def _star_at(chart, end, period):
    first, middle, third = chart[end - 2:end + 1]
    context = chart[end - 7:end - 2]
    first_move, last_move = first['c'] - first['o'], third['c'] - third['o']
    first_body = abs(first_move)
    if first_body < .01 * first['o'] or first_move * last_move >= 0 or abs(last_move) < .6 * first_body:
        return None
    first_wicks, middle_wicks, last_wicks = (candle_wicks(c) for c in (first, middle, third))
    if (not first_wicks or not middle_wicks or not last_wicks or first_wicks['body'] < .5 or last_wicks['body'] < .5
            or abs(middle['c'] - middle['o']) > .4 * first_body):
        return None
    morning = first_move < 0
    sign = 1 if morning else -1
    midpoint = (first['c'] + first['o']) / 2
    if ((context[-1]['c'] - context[0]['c']) * sign > 0 or (first['c'] - context[-1]['c']) * sign > 0
            or (third['c'] - midpoint) * sign <= 0):
        return None
    middle_edge = max(middle['o'], middle['c']) if morning else min(middle['o'], middle['c'])
    if (middle_edge - first['c']) * sign > .25 * first_body:
        return None
    if morning:
        level = min(bar['l'] for bar in context)
        near_level = min(first['l'], middle['l']) <= level * 1.02
    else:
        level = max(bar['h'] for bar in context)
        near_level = max(first['h'], middle['h']) >= level * .98
    if not near_level:
        return None
    following = chart[end + 1] if end + 1 < len(chart) else None
    confirmed = following is not None and (following['c'] - third['c']) * sign > 0
    if following and not confirmed:
        return None
    label = '启明星' if morning else '黄昏星'
    if middle_wicks['body'] <= .10:
        label = '十字' + label
    evidence = (f'{TIMEFRAMES[period][0]}在{"下跌后靠近支撑" if morning else "上涨后靠近压力"} {level:,.2f}。'
                f'第一根收 {first["c"]:,.2f}，第二根实体为第一根的 '
                f'{abs(middle["c"] - middle["o"]) / first_body:.0%}，第三根收 {third["c"]:,.2f}，'
                f'{"站上" if morning else "跌破"}第一根实体中点 {midpoint:,.2f}。')
    if confirmed:
        evidence += f'下一根继续{"上行" if morning else "下行"}至 {following["c"]:,.2f}。'
    return {
        'kind': 'morning_star' if morning else 'evening_star', 'label': label, 'evidence': evidence,
        'period': period, 'at': third.get('t'), 'price': third['l'] if morning else third['h'],
        'confidence': 'confirmed' if confirmed else 'formation',
    }


def _star_behavior(technical, period):
    data = technical.get(period, {})
    chart = data.get('chart', [])
    if data.get('side') in (None, 'missing'):
        return None
    for end in range(max(7, len(chart) - 2), len(chart)):
        if pattern := _star_at(chart, end, period):
            return pattern
    return None


def market_patterns(result, technical):
    long = technical.get('week', {}).get('long')
    daily = technical.get('day', {})
    chart = daily.get('chart', [])
    patterns = []
    candle_patterns = [pattern for period in TIMEFRAMES for identify in (_wick_behavior, _star_behavior)
                       if (pattern := identify(technical, period))]
    for period, (label, _) in TIMEFRAMES.items():
        data = technical.get(period, {})
        if data.get('side') in ('buy', 'sell', 'neutral'):
            candle_patterns.extend(additional_patterns(data.get('chart', []), period, label))
    flow = result.get('flow', {}) if result.get('signal') not in ('risk', 'unpriced') else {}

    def report(kind, label, explanation, **details):
        patterns.append({'kind': kind, 'label': label, 'evidence': explanation, **details})

    for hours in ('1', '24'):
        change = flow.get(hours, {})
        demand = change.get('demand_pct')
        price = change.get('price_pct')
        if demand is not None and price is not None and abs(demand) >= 40 and abs(change['demand']) >= MIN_STOCK and abs(price) < 2:
            report('order_shift', '求购挂单骤变',
                   f'约 {change["elapsed_hours"]:.1f} 小时内求购量变化 {demand:+.1f}%，在售价仅变动 {price:+.1f}%。')
            break

    if long is None or daily.get('side') == 'missing' or len(chart) < 11:
        return long, patterns + candle_patterns

    prior = chart[-11:-1]
    last = chart[-1]
    support = min(bar['l'] for bar in prior)
    resistance = max(bar['h'] for bar in prior)
    lower_wick = (candle_wicks(last) or {}).get('lower', 0)
    shifts = flow.get('24', {})
    supply, demand = shifts.get('supply_pct'), shifts.get('demand_pct')
    quote_change = shifts.get('price_pct')
    position = long['position']
    close_held = last['c'] >= support and .98 <= last['c'] / chart[-4]['c'] <= 1.08
    enough_shifts = supply is not None and demand is not None and all(
        abs(shifts.get(field, 0)) >= MIN_STOCK for field in ('supply', 'demand')
    )
    if (position <= 40 and close_held and enough_shifts and supply <= -15 and demand >= 20
            and quote_change is not None and -2 <= quote_change <= 3):
        sustained = (result.get('book_support') or {}).get('sustained')
        report('accumulation' if sustained else 'accumulation_watch', '疑似持续低位承接' if sustained else '低位承接待确认',
               f'价格位于 26 周区间的 {position:.0f}% 位置，日线支撑 {support:,.2f} 仍守住。'
               f'约 {shifts["elapsed_hours"]:.1f} 小时内在售量 {supply:+.1f}%，近价求购量 {demand:+.1f}%，'
               f'在售价 {quote_change:+.1f}%。', period='day', confidence='book' if sustained else 'short_book')
    elif position <= 30 and close_held and not enough_shifts:
        hour = flow.get('1', {})
        hour_supply, hour_demand, hour_price = (hour.get(k) for k in ('supply_pct', 'demand_pct', 'price_pct'))
        if (None not in (hour_supply, hour_demand, hour_price)
                and hour_supply <= -20 and hour.get('supply', 0) <= -MIN_STOCK
                and hour_demand >= 20 and hour.get('demand', 0) >= MIN_STOCK and -2 <= hour_price <= 5):
            report('accumulation_watch', '低位承接待确认',
                   f'日线守住支撑 {support:,.2f}，约 {hour["elapsed_hours"]:.1f} 小时内'
                   f'在售量 {hour_supply:+.1f}%，近价求购量 {hour_demand:+.1f}%，等待更长盘口窗口复核。',
                   period='day', confidence='short_book')
    if long['score'] >= 55 and last['l'] <= .99 * support and last['c'] >= support and lower_wick >= .4:
        report('shakeout', '下探后收回，疑似洗盘形态',
               f'日内低点 {last["l"]:,.2f} 跌破此前支撑 {support:,.2f}，收盘回到 {last["c"]:,.2f}，'
               f'下影线占当日价格区间 {lower_wick:.0%}，长线结构分 {long["score"]:.1f}。',
               period='day', confidence='shape')
    if position >= 70 and last['h'] >= 1.01 * resistance and last['c'] < resistance:
        if enough_shifts and supply >= 20 and demand <= -20:
            report('distribution', '冲高回落并出现供给压力',
                   f'日内高点 {last["h"]:,.2f} 突破 {resistance:,.2f} 后收回至 {last["c"]:,.2f}，'
                   f'约 {shifts["elapsed_hours"]:.1f} 小时内在售量 {supply:+.1f}%，近价求购量 {demand:+.1f}%。',
                   period='day', confidence='book')
        else:
            report('failed_breakout', '高位突破回落',
                   f'价格位于 26 周区间的 {position:.0f}% 位置。日内高点 {last["h"]:,.2f} '
                   f'越过此前压力 {resistance:,.2f}，收盘回到 {last["c"]:,.2f}。',
                   period='day', confidence='shape')
    return long, patterns + candle_patterns


def early_week_evidence(technical, long):
    week = technical.get('week', {})
    chart = week.get('chart', [])
    if (technical.get('day', {}).get('side') != 'buy' or week.get('side') != 'neutral'
            or not long or long.get('position', 100) > 60 or len(chart) < 4):
        return None
    last, prior = chart[-1], chart[-2]
    floor = min(bar['l'] for bar in chart[-4:-1])
    ma5 = last.get('ma5')
    if ma5 is None or last['c'] <= ma5 or last['c'] <= prior['c'] or last['l'] < floor:
        return None
    gain = (last['c'] / prior['c'] - 1) * 100
    points = _points(EARLY_WEEK_MAX, gain, 0, 12, 2 / 3)
    reason = (f'周线企稳，收盘 {last["c"]:,.2f} 高于周 MA5 {ma5:,.2f}，'
              f'较前一周回升 {gain:.1f}%，守住前三周低点 {floor:,.2f}。')
    return points, reason


def early_entry_limit(technical, metric):
    day = technical.get('day', {}).get('chart', [])
    ceiling = metric.get('buy_ceiling')
    if len(day) < 11 or not ceiling or not day[-1].get('ma5'):
        return None
    return min(ceiling, 1.03 * day[-1]['c'], 1.12 * day[-1]['ma5'])


def _opposing_behavior(patterns, side):
    kinds = ('distribution', 'failed_breakout') if side == 'buy' else ('accumulation', 'shakeout')
    confirmed_kinds = (('bull_trap', 'evening_star', 'bearish_engulfing', 'double_top') if side == 'buy'
                       else ('bear_trap', 'morning_star', 'bullish_engulfing', 'double_bottom'))
    return next((p for p in patterns if p['kind'] in kinds
                 or (p['kind'] in confirmed_kinds and p.get('confidence') in ('confirmed', 'neckline'))), None)


def _pattern_adjustment(patterns, side):
    directions = {BEHAVIOR_DIRECTIONS[p['kind']] for p in patterns}
    label = '、'.join(dict.fromkeys(p['label'] for p in patterns))
    if len(directions) != 1:
        return 0, f'{label}方向冲突'
    return directions.pop() * (1 if side == 'buy' else -1), label


def behavior_note(row, side):
    patterns = row.get('patterns') or []
    if not patterns:
        return ''
    points = sum(rule.get('behavior_points', 0) for rule in row.get('rules', []) if rule['side'] == side)
    wanted = 1 if side == 'buy' else -1
    support, conflict, observe = [], [], []
    block = row.get('behavior_block') or {}
    for pattern in patterns:
        if row.get('low_entry') and pattern['kind'] in ('accumulation', 'accumulation_watch'):
            continue
        label = TIMEFRAMES.get(pattern.get('period'), ('',))[0] + pattern['label']
        direction = BEHAVIOR_DIRECTIONS.get(pattern['kind'])
        status = pattern.get('confidence')
        if status in ('shape', 'short_book', 'pending', 'failed') or direction is None:
            observe.append(label)
        elif direction == wanted:
            support.append(label)
        else:
            conflict.append(label)
    direction_label = '买入' if side == 'buy' else '出手'
    parts = [f'盘面计入日周线 {points:+.1f} 分（{direction_label}方向）。']
    if block.get('side') == side:
        parts.append(f'暂缓原因 {block["label"]}。')
    for prefix, names in (('支持方向', support), ('反向证据', conflict), ('观察线索', observe)):
        if names:
            parts.append(f'{prefix} {"、".join(list(dict.fromkeys(names))[:3])}。')
    if any(p['kind'] in ('accumulation', 'accumulation_watch', 'distribution') for p in patterns):
        parts.append('挂单变化由供需项评估。')
    return ' '.join(parts)


def _pattern_grade(grade, patterns, side):
    adjustment, label = _pattern_adjustment(patterns, side)
    score = max(0, min(3, grade['swing'] + adjustment))
    brake = max(0, grade['momentum'] + score - 3) if grade['risk'] else 0
    change = score - grade['swing']
    note = f'{label}，形态分调整 {change:+d}'
    return dict(grade, swing=score, brake=brake, points=grade['trend'] + grade['momentum'] + score - brake,
                swing_notes=grade['swing_notes'] + [note])


def _active_rotation(result, now):
    rotation = result.get('rotation')
    if (rotation and now is not None and rotation.get('quote_at') is not None
            and result.get('quote_at') == rotation['quote_at']
            and rotation.get('leader_quote_at') is not None
            and rotation.get('observed_at') is not None
            and 0 <= now - rotation['observed_at'] <= REPORT_MAX_AGE
            and 0 <= now - rotation['quote_at'] <= ACTION_QUOTE_AGE
            and 0 <= now - rotation['leader_quote_at'] <= ACTION_QUOTE_AGE):
        return rotation
    return None


def _rotation_points(result, now):
    entry = _active_rotation(result, now)
    if not entry or entry['week'] is None:
        return 0
    if entry.get('extended') and entry['week'] > MAX_LAGGARD_WEEK and entry['day'] >= MAX_LAGGARD_DAY:
        return -2
    if not entry['book_confirmed'] or not -5 <= entry['week'] <= MAX_LAGGARD_WEEK or entry['day'] > MAX_LAGGARD_DAY:
        return 0
    return {'trade_up': MAX_ROTATION_POINTS, 'gold': MAX_ROTATION_POINTS, 'case': 2, 'collection': 2, 'sector': 1}.get(
        entry['kind'], 0,
    )


def _combined_buy_score(result, base, now, *, early=False):
    points = buy_volume_points(result.get('volume_check'), now, early=early)
    maximum = EARLY_BUY_MAX if early else (100 if result['buy_raw'] >= BUY_STRONG else BUY_STRONG - .1)
    volume_score = round(max(0., min(maximum, base + sum(points.values()))), 1)
    score = round(max(0., min(maximum, volume_score + _rotation_points(result, now))), 1)
    result.update(buy_base=base, buy_volume_points=points, buy_volume_effect=round(volume_score - base, 1),
                  buy_rotation_points=round(score - volume_score, 1))
    return score


def with_market_score(row, check, now):
    result = dict(row, volume_check=check)
    if not _active_rotation(result, now):
        result.pop('rotation', None)
    technical = result.get('technical') or {}
    if (result.get('candidate') == 'buy' and TIMEFRAMES.keys() <= technical.keys() and result.get('rules')
            and (check or result.get('buy_volume_points') or result.get('rotation') or result.get('buy_rotation_points')
                 or result.get('book_support') or (result.get('behavior_version') or 0) < BEHAVIOR_VERSION)):
        result['rules'] = [dict(rule) for rule in row['rules']]
        confirm(result, technical, now=now)
    return result


def confirm(result, technical, *, now=None):
    long, patterns = market_patterns(result, technical)
    priced_patterns = {
        period: [p for p in patterns if p.get('period') == period and (
            p['kind'] in CANDLE_PATTERN_DIRECTIONS
            or (p['kind'] in ('bull_trap', 'bear_trap') and p.get('confidence') == 'confirmed')
        )]
        for period in TIMEFRAMES
    }
    for period, (name, _) in TIMEFRAMES.items():
        rule = next(rule for rule in result['rules'] if rule['name'] == name)
        observed = technical[period]
        side = observed['side']
        points = _points(rule['weight'], observed.get('strength', 0), 0, 12, .65) if side in ('buy', 'sell') else 0.
        evidence = observed['evidence']
        grade = observed.get('grade')
        rule.pop('adjusted_grade', None)
        behavior_points = 0
        if grade and side in ('buy', 'sell'):
            if priced_patterns[period]:
                base = grade['points']
                grade = _pattern_grade(grade, priced_patterns[period], side)
                rule['adjusted_grade'] = grade
                behavior_points = grade['points'] - base
            points = grade['points']
            evidence += (f'趋势结构 {grade["trend"]} 分，动能 {grade["momentum"]} 分，'
                         f'支撑压力 {grade["swing"]} 分。')
            if grade['brake']:
                evidence += f'短期拉伸扣回 {grade["brake"]} 分。'
            if priced_patterns[period]:
                evidence += f'{grade["swing_notes"][-1]}。'
        rule.update(side=side, evidence=evidence, points=points, behavior_points=behavior_points)
    candidate = result['candidate']
    entry = low_entry(result, technical, long, now) if candidate == 'buy' else None
    low = bool(entry and entry['structure'])
    heat = entry_heat(result, technical) if candidate == 'buy' else None
    if low:
        for rule in result['rules']:
            if rule['side'] == 'neutral' and rule['name'] in ('日线', '周线'):
                is_day = rule['name'] == '日线'
                rule.update(side='buy', points=(15 if is_day else 11), evidence=(
                    f'{rule["evidence"]}{entry["evidence"]}' if is_day else
                    f'{rule["evidence"]}本周低点守在前三周低点附近，收盘未继续明显下移。'
                ))
    early = early_week_evidence(technical, long) if candidate == 'buy' and result.get('buy_setup') and not low else None
    if early:
        week_rule = next(rule for rule in result['rules'] if rule['name'] == '周线')
        points, evidence = early
        behavior_points = 0
        if priced_patterns['week']:
            adjustment, label = _pattern_adjustment(priced_patterns['week'], 'buy')
            revised = max(0, min(EARLY_WEEK_MAX, points + adjustment))
            evidence += f'{label}，企稳分调整 {revised - points:+.1f}。'
            behavior_points = revised - points
            points = revised
        week_rule.update(side='buy', points=points, evidence=evidence, behavior_points=behavior_points)
    coverage, buy, sell = _totals(result['rules'])
    result.update(coverage=coverage, buy=buy, buy_raw=buy, sell=sell, technical=technical, long=long,
                  patterns=patterns, behavior_version=BEHAVIOR_VERSION, buy_stage=None,
                  behavior_block=None, buy_base=buy, buy_volume_points={},
                  buy_volume_effect=0., buy_rotation_points=0., low_entry=entry, buy_heat=heat)
    if candidate is None:
        return result
    opposing = _opposing_behavior(patterns, candidate)
    if heat:
        result.update(signal='wait', reason=f'暂缓追涨。{heat}等待回到可复核的入场区间。')
        return result
    if low or early:
        score = _combined_buy_score(result, min(buy, EARLY_BUY_MAX), now, early=True)
        stage = LOW_ENTRY_STAGE if low else 'early'
        result.update(buy=score, buy_stage=stage)
        metric = result['metrics']
        limit = entry['limit'] if low else early_entry_limit(technical, metric)
        setup = '低位承接' if low else '周线有企稳迹象'
        if opposing:
            result.update(signal='wait', behavior_block=dict(side=candidate, label=opposing['label']),
                          reason=f'{setup}，同时出现{opposing["label"]}。等待价格重新确认。')
        elif low and not entry['ready']:
            result.update(signal='wait', reason=entry['reason'])
        elif limit is None or metric['ask'] > limit:
            price = (f'在售价 {metric["ask"]:,.2f} 高于试单限价 {limit:,.2f}。'
                     if limit is not None else '暂时算不出试单限价。')
            result.update(signal='wait', reason=f'{setup}，{price}')
        elif now is not None and early_volume_conflict(result.get('volume_check'), now):
            result.update(signal='wait', reason='成交方向出现放量下跌，先观察日周线能否守住支撑。')
        elif not meets_action_score(candidate, coverage, score, sell, buy, stage):
            result.update(signal='wait', reason=f'{setup}。买入分 {score:.1f}/{EARLY_BUY_MIN}，'
                          f'覆盖 {coverage}/{ACTION_COVERAGE_MIN}，领先分 {buy - sell:.1f}/{ACTION_MARGIN_MIN}。')
        else:
            reason = (f'低位反复守住支撑，求购持续且有同款成交佐证。试单限价 {limit:,.2f}。' if low else
                      f'日线偏强，{early[1]} 试单限价 {limit:,.2f}。长线结构 {long["score"]:.1f} 分，限小仓试单。')
            result.update(signal='buy', reason=reason)
        return result
    if candidate == 'buy' and result.get('book_support') and not result.get('buy_setup'):
        result.update(signal='wait', reason=(entry or {}).get('reason') or '盘口出现承接迹象，等待低位结构或折价条件。')
        return result
    score = buy
    if (candidate == 'buy' and BUY_SCORE_MIN - BUY_MAX_ADJUSTMENT <= buy < BUY_SCORE_MIN
            and coverage >= ACTION_COVERAGE_MIN and all(technical[period]['side'] == 'buy' for period in TIMEFRAMES)):
        score = min(BUY_SCORE_MIN, round(min(buy + BUY_MAX_ADJUSTMENT, buy * 100 / coverage), 1))
    if candidate == 'buy' and all(technical[period]['side'] == 'buy' for period in TIMEFRAMES):
        score = _combined_buy_score(result, score, now)
        result['buy'] = score
    if not all(technical[period]['side'] == candidate for period in TIMEFRAMES):
        result.update(signal='wait', reason='日线和周线未同时确认初筛方向。请查看各周期依据。')
    elif long is None:
        result.update(signal='wait', reason='长线周线样本不足，暂不确认买入或出手方向。')
    elif opposing:
        result.update(signal='wait', behavior_block=dict(side=candidate, label=opposing['label']),
                      reason=f'出现{opposing["label"]}，先复核支撑和压力。{opposing["evidence"]}')
    elif candidate == 'buy' and long['score'] < 40:
        result.update(signal='wait', reason='长线结构偏弱，等待周线修复。')
    elif not meets_action_score(candidate, coverage, score, sell, buy):
        minimum = BUY_SCORE_MIN if candidate == 'buy' else ACTION_SCORE_MIN
        direction_score, margin = (score, buy - sell) if candidate == 'buy' else (sell, sell - buy)
        result.update(signal='wait', reason=f'方向已确认。方向分 {direction_score:.1f}/{minimum}，'
                      f'覆盖 {coverage}/{ACTION_COVERAGE_MIN}，领先分 {margin:.1f}/{ACTION_MARGIN_MIN}。')
    else:
        order_side = result['metrics']
        evidence = ' '.join(rule['evidence'] for rule in result['rules'] if rule['side'] == candidate
                            and rule['name'] not in ('日线', '周线'))
        if candidate == 'buy':
            condition = f'日线和周线均偏强，观察买入价上限为 {order_side["buy_ceiling"]:,.2f}。'
        else:
            condition = f'日线和周线均偏弱。若已持有，按当前求购价估算每件净收入 {order_side["net_bid"]:,.2f}。'
        result.update(signal=candidate, buy=score, reason=f'{condition} {evidence}')
    return result


def reclassify_risk(result):
    """Reclassify saved observations with their original evidence."""
    if result['signal'] != 'risk' or 'review_types' in result:
        return False
    risk, liquidity, incomplete, notes = [], [], [], []
    review_types = set()
    for flag in result['flags']:
        if 'notes' not in result and flag.startswith(('仅 ', '买卖价差')):
            liquidity.append(flag)
        elif 'notes' not in result and flag.startswith('求购价格或数量异常'):
            incomplete.append(flag)
        elif 'notes' not in result and (flag.startswith('其他有效平台报价差距') or '价格和在售量同向变化' in flag):
            notes.append(flag)
        else:
            risk.append(flag)
            if flag.startswith('在售价约') and '波动过大' in flag:
                review_types.add('price_move')
            elif flag.startswith('在售价较同款参考'):
                review_types.add('reference_gap')
            elif flag.startswith('求购价 ') and '高于在售价' in flag:
                review_types.add('bid_cross')
            else:
                review_types.add('other')
    result.update(flags=risk, notes=result.get('notes', []) + liquidity + incomplete + notes,
                  review_types=sorted(review_types))
    if risk:
        signal, reason = _review_status(risk, review_types)
        result.update(signal=signal, reason=reason)
        if signal == 'volatile':
            metric = result.get('metrics', {})
            result['needs_review'] = bool(not result.get('technical') and
                                          _volatile_book(metric.get('supply'), metric.get('net_gap')))
    elif liquidity:
        result.update(signal='liquidity', reason=liquidity[0])
    elif incomplete:
        result.update(signal='incomplete', reason='缺少可用于估算卖出的有效求购价或数量。')
    else:
        result.update(signal='wait', reason='已记录参考价分歧或供需变化，等待新报价确认方向。')
    return True

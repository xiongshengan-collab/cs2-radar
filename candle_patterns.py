"""Price structures built from consecutive, already closed candles."""


def _observation(period, bar, kind, title, evidence, price, confidence, invalidation=''):
    return {
        'kind': kind, 'label': title, 'period': period, 'at': bar.get('t'), 'price': price,
        'confidence': confidence, 'evidence': evidence, 'invalidation': invalidation,
    }


def _engulfing(chart, period, label):
    for end in range(max(5, len(chart) - 2), len(chart)):
        first, second = chart[end - 1:end + 1]
        prior = chart[end - 5:end - 1]
        a, b = first['c'] - first['o'], second['c'] - second['o']
        if abs(a) < .003 * first['o'] or abs(b) < .01 * second['o'] or a * b >= 0 or abs(b) <= abs(a):
            continue
        up = b > 0
        sign = 1 if up else -1
        if ((second['o'] - first['c']) * sign > 0 or (second['c'] - first['o']) * sign < 0
                or (prior[-1]['c'] - prior[0]['c']) * sign >= 0):
            continue
        price = min(first['l'], second['l']) if up else max(first['h'], second['h'])
        level = min(c['l'] for c in prior) if up else max(c['h'] for c in prior)
        if (price - level) * sign > .02 * level:
            continue
        following = chart[end + 1] if end + 1 < len(chart) else None
        if following and (following['c'] - second['c']) * sign <= 0:
            continue
        boundary = '支撑' if up else '压力'
        reason = (f'{label}在{"回落后接近" if up else "上涨后接近"}{boundary} {level:,.2f}，'
                  f'第二根{"阳" if up else "阴"}线实体覆盖前一根，收在 {second["c"]:,.2f}。')
        if following:
            reason += f'下一根收于 {following["c"]:,.2f}，方向延续。'
        return _observation(
            period, second, 'bullish_engulfing' if up else 'bearish_engulfing',
            '看涨吞没' if up else '看跌吞没', reason, price, 'confirmed' if following else 'formation',
            f'留意其后收盘是否{"跌破" if up else "突破"}两根极值 {price:,.2f}。',
        )
    return None


def _inside(mother, child):
    return (mother['h'] - mother['l'] >= .01 * mother['c']
            and mother['h'] > child['h'] and mother['l'] < child['l'])


def _inside_behavior(chart, period, label):
    for end in range(len(chart) - 1, max(1, len(chart) - 3), -1):
        mother, child, bar = chart[end - 2:end + 1]
        if not _inside(mother, child):
            continue
        low, high = mother['l'], mother['h']
        interval = f'{label}内包区间 {low:,.2f}–{high:,.2f}'
        up = bar['c'] >= 1.005 * high
        down = bar['c'] <= .995 * low
        if up or down:
            level = high if up else low
            following = chart[end + 1] if end + 1 < len(chart) else None
            failed = following and (following['c'] <= level if up else following['c'] >= level)
            if failed:
                return _observation(period, following, 'inside_failed', '内包突破回吐',
                                    f'{interval}。先收在 {bar["c"]:,.2f}，随后收在 {following["c"]:,.2f}，'
                                    f'失去突破边界 {level:,.2f}。', level, 'failed')
            direction = '突破' if up else '跌破'
            reason = f'{interval}。收盘 {bar["c"]:,.2f} {direction}边界 {level:,.2f}。'
            if following:
                reason += f'下一根收在 {following["c"]:,.2f}，仍在边界之外。'
            return _observation(
                period, bar, 'inside_breakout' if up else 'inside_breakdown', '内包向上突破' if up else '内包向下跌破',
                reason, level, 'range_exit', f'后来收盘回到 {level:,.2f} {"下方" if up else "上方"}时复核突破。',
            )
        if end == len(chart) - 1 and low <= bar['c'] <= high and (bar['h'] >= 1.005 * high or bar['l'] <= .995 * low):
            return _observation(period, bar, 'inside_failed', '内包试破后收回',
                                f'{interval}。盘中越界后收回至 {bar["c"]:,.2f}。', bar['c'], 'failed')
    if len(chart) >= 2 and _inside(chart[-2], chart[-1]):
        low, high = chart[-2]['l'], chart[-2]['h']
        return _observation(period, chart[-1], 'inside_setup', '内包整理',
                            f'{label}后一根的高低价都在前一根之内，等收盘离开 {low:,.2f}–{high:,.2f}。',
                            chart[-1]['c'], 'pending')
    return None


def _double_turn(chart, period, label, *, bottom):
    sign = 1 if bottom else -1
    field = 'l' if bottom else 'h'
    pivots = []
    for index in range(4, len(chart) - 2):
        value = chart[index][field] * sign
        neighbors = [bar[field] * sign for bar in chart[index - 2:index + 3]]
        if value == min(neighbors) and value < min(neighbors[1], neighbors[3]):
            pivots.append(index)
    title = '双底' if bottom else '双顶'
    for j in range(len(pivots) - 1, 0, -1):
        right = pivots[j]
        second = chart[right][field]
        for left in reversed(pivots[:j]):
            if not 5 <= right - left <= 18 or (chart[left]['c'] - chart[left - 4]['c']) * sign >= 0:
                continue
            first = chart[left][field]
            if abs(first - second) > .03 * min(first, second):
                continue
            between = chart[left + 1:right]
            neck = max(bar['h'] for bar in between) if bottom else min(bar['l'] for bar in between)
            near = max(first, second) if bottom else min(first, second)
            if (neck - near) * sign < .04 * near:
                continue
            boundary = min(first, second) if bottom else max(first, second)
            after = chart[right + 1:]
            if any((bar[field] - boundary) * sign < 0 for bar in after):
                continue
            crossing = next((i for i, bar in enumerate(after) if (bar['c'] - neck) * sign >= .005 * neck), None)
            if crossing is not None and (crossing < len(after) - 2 or (chart[-1]['c'] - neck) * sign <= 0):
                continue
            if crossing is None and len(after) > 7:
                continue
            confirmed = crossing is not None
            bar = after[crossing] if confirmed else chart[right]
            evidence = f'{label}两处{"低点" if bottom else "高点"} {first:,.2f}、{second:,.2f}，颈线 {neck:,.2f}。'
            direction = '突破' if bottom else '跌破'
            evidence += f'收于 {bar["c"]:,.2f}，{direction}颈线。' if confirmed else f'等待收盘{direction}颈线。'
            if confirmed:
                kind = 'double_bottom' if bottom else 'double_top'
                invalidation = f'留意收盘是否回到颈线 {neck:,.2f} 的原区间。'
            else:
                kind = 'double_bottom_setup' if bottom else 'double_top_setup'
                invalidation = f'留意价格是否{"跌破" if bottom else "升过"}两处极值 {boundary:,.2f}。'
            return _observation(period, bar, kind, title if confirmed else title + '待确认', evidence,
                                neck if confirmed else second, 'neckline' if confirmed else 'pending', invalidation)
    return None


def additional_patterns(chart, period, label):
    return [pattern for pattern in (
        _engulfing(chart, period, label), _inside_behavior(chart, period, label),
        _double_turn(chart, period, label, bottom=True), _double_turn(chart, period, label, bottom=False),
    ) if pattern]

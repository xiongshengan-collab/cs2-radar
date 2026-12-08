from market_volume import SALES_STALE, early_volume_conflict


LOW_ENTRY_STAGE = 'accumulation'
TRIAL_STAGES = ('early', LOW_ENTRY_STAGE)
HOUR = 3600


def book_support(history, quote, changes, minimum):
    day = changes.get(24, {})
    supply, demand, price = (day.get(field + '_pct') for field in ('supply', 'demand', 'price'))
    if (None in (supply, demand, price) or supply > -15 or demand < 20 or not -2 <= price <= 3
            or day['supply'] > -minimum or day['demand'] < minimum
            or quote.effective_demand - day['demand'] < minimum or day['baseline_supply'] < minimum):
        return None

    # Keep the 24-hour anchor and two independently timed observations distinct.
    at = quote.updateTime
    recent = history.loc[history.t.between(at - 6 * HOUR, at - 1)]
    earlier = recent.loc[recent.t <= at - 2.5 * HOUR]
    nearer = recent.loc[recent.t.between(at - 1.75 * HOUR, at - .5 * HOUR)]
    book = {'sustained': False, 'evidence': (
        f'约 {day["elapsed_hours"]:.1f} 小时内在售 {day["supply"]:+.0f} 件（{supply:+.1f}%），'
        f'近价求购 {day["demand"]:+.0f} 件（{demand:+.1f}%），在售价 {price:+.1f}%。'
    )}
    if earlier.empty or nearer.empty:
        return dict(book, note='等待两个错开的有效盘口时点，复核求购是否持续。')

    observed = recent.loc[recent.t >= earlier.iloc[-1].t]
    floor = quote.effective_demand - day['demand']
    demand_ok = observed.near_demand.ge(max(floor + 2, floor * 1.1)).all()
    price_ok = observed.price.between(quote.sellPrice * .97, quote.sellPrice * 1.03).all()
    stock_ok = observed.supply.ge(minimum).all()
    if not (demand_ok and price_ok and stock_ok):
        return dict(book, note='中间快照缺少可比挂单，或近价求购没有持续高于基准。')
    if (quote.effective_demand < observed.near_demand.max() * .8
            or quote.sellCount - observed.supply.min() >= max(minimum, .15 * observed.supply.min())):
        return dict(book, note='此前近价求购已明显回落，或在售重新增加，等待下一次复核。')

    span = (at - observed.iloc[0].t) / HOUR
    return dict(book, sustained=True, note=(
        f'约 {span:.1f} 小时内 {len(observed) + 1} 次同平台报价均有近价求购高于基准，'
        f'最低 {min(quote.effective_demand, observed.near_demand.min()):.0f} 件，24 小时基准 {floor:.0f} 件。'
    ))


def entry_heat(result, technical):
    """Use the current same-platform ask to distinguish a pullback from a stretched entry."""
    flow = (result.get('flow') or {}).get('24', {})
    move = flow.get('price_pct')
    if move is not None and round(move, 8) >= 5:
        return f'同平台在售价约 {flow.get("elapsed_hours", 24):.1f} 小时已涨 {move:+.1f}%。'
    day = technical.get('day', {})
    chart = day.get('chart') or []
    ask = (result.get('metrics') or {}).get('ask')
    if day.get('side') not in ('buy', 'sell', 'neutral') or not ask:
        return None
    for offset, threshold, anchor in ((1, 5, '最近日线收盘'), (4, 7, '3 个日线周期前收盘'),
                                      (8, 12, '7 个日线周期前收盘')):
        if len(chart) >= offset and chart[-offset]['c'] > 0:
            change = (ask / chart[-offset]['c'] - 1) * 100
            if round(change, 8) >= threshold:
                return f'当前在售价较{anchor}高 {change:.1f}%。'
    return None


def entry_sales(check, now):
    if not check or now is None or not 0 <= now - check['fetched_at'] <= SALES_STALE:
        return None, '等待同款同外观的近期成交数据。'
    if early_volume_conflict(check, now):
        return None, 'Skinport 同款有放量下跌，继续观察支撑。'
    sales = (check.get('periods', {}).get('day', {}).get('sales') or {})
    if (sales.get('multiple') is not None and sales['multiple'] >= 1.2
            and (sales.get('previous') or 0) >= 3 and (sales.get('volume') or 0) >= 5
            and sales.get('price_move') is not None and -2 < sales['price_move'] <= 4):
        return sales, (f'Skinport 同款同外观近 24 小时实际成交 {sales["volume"]} 件，为此前折算日均 '
                       f'{sales["multiple"]:.2f} 倍，成交中位价较近 7 日中位价 {sales["price_move"]:+.1f}%。')
    return None, 'Skinport 同款的成交样本或量价变化尚未确认低位承接。'


def low_entry(result, technical, long, now):
    book = result.get('book_support')
    daily, weekly = technical['day'], technical['week']
    day, week = daily.get('chart', []), weekly.get('chart', [])
    if (not book or not long or long['position'] > 40 or len(day) < 11 or len(week) < 4
            or 'missing' in (daily['side'], weekly['side'])):
        return None
    prior = day[-11:-1]
    support, resistance = min(bar['l'] for bar in prior), max(bar['h'] for bar in prior)
    metric = result['metrics']
    ask = metric['ask']
    if not 0 < support <= ask <= 1.06 * support or day[-1]['c'] < support or ask >= resistance:
        return None

    touches = [index for index, bar in enumerate(day[-11:])
               if bar['l'] <= 1.02 * support and bar['c'] >= support]
    defended = bool(touches and touches[-1] >= 7 and touches[-1] - touches[0] >= 2)
    stabilized = (daily['side'] != 'sell' and day[-1]['c'] >= .985 * day[-3]['c']
                  and weekly['side'] != 'sell' and week[-1]['l'] >= .985 * min(bar['l'] for bar in week[-4:-1])
                  and week[-1]['c'] >= .98 * week[-2]['c'])
    # The last term leaves 2% net room before the established resistance.
    cap = min(support * 1.04, day[-1]['c'] * 1.025, metric.get('reference') or resistance,
              resistance * (ask / metric['break_even']) / 1.02)
    sales, sales_note = entry_sales(result.get('volume_check'), now)
    evidence = (f'周线收盘处在 26 周区间的 {long["position"]:.0f}%，在售价距日线支撑 ¥{support:,.2f} '
                f'{(ask / support - 1) * 100:+.1f}%，近 11 根日线有 {len(touches)} 次试探该区间后守住。')
    if not defended or not stabilized:
        reason = '等待日线重复守住支撑，周线低点和收盘企稳。'
    elif ask > cap:
        reason = f'目前在售价高于低位限价 ¥{cap:,.2f}，等价格回到区间。'
    elif not book['sustained']:
        reason = book['note']
    elif not sales:
        reason = sales_note
    else:
        reason = ''
    return {'ready': not reason, 'structure': defended and stabilized, 'limit': cap, 'support': support,
            'resistance': resistance, 'reason': reason, 'evidence': evidence, 'sales': sales_note,
            'sustained': book['sustained']}

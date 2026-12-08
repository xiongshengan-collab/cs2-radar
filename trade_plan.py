from decimal import Decimal, ROUND_DOWN, ROUND_UP

from market_entry import LOW_ENTRY_STAGE, TRIAL_STAGES, entry_heat, entry_sales
from market_population import POPULATION_MAX, POPULATION_MIN, POPULATION_TTL
from market_signals import (
    ACTION_QUOTE_AGE, BUY_STRONG, MIN_STOCK, TIMEFRAMES, early_entry_limit, early_week_evidence, meets_action_score,
)
from market_volume import early_volume_conflict, volume_blocks
from radar_core import MAX_EFFECTIVE_SPREAD
from trade_availability import TRADE_PROTECTION_DAYS, TRADE_PROTECTION_SECONDS, beijing_time

SELL_STRONG = 70
RETURN_FLOOR = Decimal('1.02')
CENT = Decimal('.01')


def _decimal(value):
    return Decimal(str(value))


def _cents(value, rounding):
    return value.quantize(CENT, rounding=rounding)


def _positive(value):
    return value is not None and value > 0


def _blocked(reason):
    return {'title': '先复核', 'summary': reason, 'steps': [], 'quantity': 0, 'ready': False}


def trade_plan(row, now, *, budget=None, holding=0, sellable=0, average_cost=None):
    side = row.get('signal')
    if side not in ('buy', 'sell'):
        return None
    quote_at = row.get('quote_at')
    if quote_at is None or not -300 <= now - quote_at <= ACTION_QUOTE_AGE:
        return _blocked('先刷新同一平台的报价。买卖计划采用最近 30 分钟的数据。')
    stage = row.get('buy_stage')
    early = side == 'buy' and stage in TRIAL_STAGES
    low = side == 'buy' and stage == LOW_ENTRY_STAGE
    if not meets_action_score(side, row['coverage'], row['buy'], row['sell'], row.get('buy_raw'), stage):
        return _blocked('方向得分、覆盖或领先分差未满足当前门槛。')

    technical, long = row.get('technical') or {}, row.get('long')
    if side == 'buy' and (heat := entry_heat(row, technical)):
        return _blocked(f'暂缓追涨。{heat}')
    if low:
        entry = row.get('low_entry') or {}
        if not entry.get('ready') or not entry_sales(row.get('volume_check'), now)[0]:
            return _blocked('重新核对支撑、持续近价求购与近期成交后再考虑试单。')
    elif early:
        if not early_week_evidence(technical, long):
            return _blocked('企稳试单需要日线保持偏强，周线收回 MA5 并守住近期低点。')
        if early_volume_conflict(row.get('volume_check'), now):
            return _blocked('近期出现明确放量下跌，暂缓企稳试单。')
    elif not long or any(technical.get(period, {}).get('side') != side for period in TIMEFRAMES):
        return _blocked('需要用已收盘的日线和周线确认方向，并取得长线样本。')
    if volume_blocks(row.get('volume_check'), side, now):
        return _blocked('Skinport 的近 24 小时与近 7 天均有和 K 线相反的放量成交，先复核原方向。')
    day = technical['day'].get('chart', [])
    if len(day) < 11:
        return _blocked('需要最近 11 根已收盘日线，才能给出支撑和取消条件。')
    prior = day[-11:-1]
    support = min(bar['l'] for bar in prior)
    resistance = max(bar['h'] for bar in prior)

    fee = _decimal(row['fee'])
    if not Decimal('0') <= fee <= Decimal('.30'):
        return _blocked('当前费率无法用于估算卖出收入。')
    metric = row['metrics']
    bid = metric.get('bid')
    if not _positive(bid) or (metric.get('demand') or 0) < MIN_STOCK:
        return _blocked('缺少足量的近价求购，先在所选平台复核。')
    ask = metric.get('ask')
    if not _positive(ask) or bid > ask:
        return _blocked('买卖两侧报价缺失或倒挂，请核对同一外观的挂单条件。')
    if _decimal(bid) * 100 < _decimal(ask) * (100 - MAX_EFFECTIVE_SPREAD):
        return _blocked('求购价距离最低在售价超过 5%，请先核对平台挂单。')
    if side == 'buy':
        population, checked = row.get('population'), row.get('population_at')
        if (checked is None or not 0 <= now - checked <= POPULATION_TTL
                or population is None or not POPULATION_MIN <= population <= POPULATION_MAX):
            return _blocked('先核实此外观的 SteamDT 存世量，确认仍在扫描范围内。')
        ceiling = metric.get('buy_ceiling')
        if low:
            ceiling = entry['limit']
        elif early:
            ceiling = early_entry_limit(technical, metric)
        if (not _positive(ceiling) or ask > ceiling
                or (metric.get('supply') or 0) < MIN_STOCK or (metric.get('net_gap') is None)
                or metric['net_gap'] > 10):
            return _blocked('在售价、参考买入上限、在售量或扣费买卖差额未同时满足入场条件。')
        if day[-1]['c'] < support:
            return _blocked(f'最近日线已收破前 10 个交易日的支撑 {support:,.2f} 元，等重新站稳再评估。')
        return _buy_plan(row['buy'], fee, ask, ceiling, bid, support, resistance, budget, now=now, stage=stage)

    quantity = max(0, min(sellable, holding))
    return _sell_plan(row['sell'], fee, bid, resistance, holding, quantity, metric['demand'], average_cost)


def _buy_plan(score, fee, ask, ceiling, bid, support, resistance, budget, *, now, stage):
    early = stage in TRIAL_STAGES
    low = stage == LOW_ENTRY_STAGE
    strong = not early and score >= BUY_STRONG
    cap = _cents(min(_decimal(ask), _decimal(ceiling)), ROUND_DOWN)
    if cap <= 0:
        return _blocked('报价低于系统可给出的最小限价。')
    target = _cents(cap * RETURN_FLOOR / (1 - fee), ROUND_UP)
    break_even = _cents(cap / (1 - fee), ROUND_UP)
    net_bid = _cents(_decimal(bid) * (1 - fee), ROUND_DOWN)
    initial_share, extra_share = (40, 30) if strong else (25, 25)
    initial_max, extra_max = (3, 2) if strong else (1, 1)
    if early:
        initial_share, extra_share, initial_max, extra_max = 15, 0, 1, 0
    minimum_cash = _cents(cap * 100 / initial_share, ROUND_UP)
    # One conditional trial when budget is unknown. Explicit budgets always cap the amount.
    count, extra = 1, 0
    if budget is not None:
        cash = _decimal(budget)
        count = min(initial_max, int(cash * initial_share / 100 // cap))
        extra = min(extra_max, int(cash * extra_share / 100 // cap)) if count else 0
    title = '强信号 · 两段波段' if strong else '达标信号 · 小仓试单'
    if early:
        title = '企稳试单 · 最多 1 件'
    if low:
        title = '低位试单 · 最多 1 件'
    if budget is None:
        first = f'此款可用预算至少 ¥{minimum_cash:,.2f} 时，首笔可按 {initial_share}% 上限试 1 件。'
        summary = f'预算至少 ¥{minimum_cash:,.2f} 可试 1 件 · 每件限价 ¥{cap:,.2f}'
    elif count:
        first = f'首笔最多 {count} 件，合计不超过 {cap * count:,.2f} 元。' \
                f'首笔按填写预算的 {initial_share}% 计算。'
        summary = f'最多 {count} 件 · 每件不超过 ¥{cap:,.2f}'
    else:
        first = f'暂缓下单。按 {initial_share}% 的首笔预算比例，至少需要 {minimum_cash:,.2f} 元可用预算。'
        summary = '预算不足 · 暂买 0 件'
    second = (f'至少等下一根日线收盘。日周线依旧偏强、仍达买入分且可按原限价成交时，最多再买 {extra} 件。'
              if extra else '先复核下一根日线和周线，当前计划的追加数量为 0 件。')
    if early:
        second = '等周线也达到偏强、日线仍偏强和盘口重新核验后，再重新评估仓位。'
    cancellation = '周线跌破企稳条件' if early else '周线失去偏强结构'
    if low:
        second = '首笔只试 1 件。等下一根日线收盘，重新核对支撑、近价求购和成交后再评估。'
        cancellation = '近价求购明显撤回、在售重新增加或周线再创新低'
    unlock_at = now + TRADE_PROTECTION_SECONDS
    protection = (f'按至少 {TRADE_PROTECTION_DAYS} 天锁仓安排资金。如果现在到账，预计最早 '
                  f'{beijing_time(unlock_at)}（北京时间）可以转手，以 Steam 库存实际显示为准。'
                  '锁仓期间以日线观察风险、周线复核趋势。解锁后用新盘口重算目标和仓位。')
    target_note = (f'目标价高于此前 10 根已收盘日线的最高价 ¥{resistance:,.2f}。'
                   if target > _decimal(resistance) else '')
    return {
        'title': title,
        'summary': summary,
        'steps': [
            f'在所选平台核对每件挂单的外观、版本及含买方费用的价格。每件限价 ¥{cap:,.2f}。{first}',
            second + (' 追加的每批都从各自到账时间重新计时。' if not early else ''),
            f'按当前卖出费率估算，保本挂牌 ¥{break_even:,.2f}，要覆盖成本并留出 2% 净空间，'
            f'挂牌至少 ¥{target:,.2f}。{target_note}交割前核对可交付件数和届时求购。{protection}',
            f'实际价格超过限价、日线收盘跌破 ¥{support:,.2f} 或{cancellation}时，'
            '撤掉未成交买单。已经持有的部分等可交易并重新核对出手盘口。',
        ],
        'quantity': count, 'price': cap, 'target': target, 'support': support, 'ready': count > 0,
        'net_bid': net_bid, 'exit_gap': cap - net_bid,
        'resistance': resistance, 'estimated_unlock_at': unlock_at,
        'support_return': _decimal(support) * (1 - fee) / cap - 1,
        'resistance_return': _decimal(resistance) * (1 - fee) / cap - 1,
    }


def _sell_plan(score, fee, bid, resistance, holding, sellable, demand, average_cost):
    price = _cents(_decimal(bid), ROUND_DOWN)
    if price <= 0:
        return _blocked('有效求购低于系统可给出的最小限价。')
    net = _cents(price * (1 - fee), ROUND_DOWN)
    if average_cost is None:
        title = '分批降低持仓'
        cost = '持仓成本未填齐，先核对实际批次成本再确认是否接受这个价格。'
    else:
        average = _decimal(average_cost)
        title = '分批止盈' if net > average else '风险减仓' if net < average else '保本减仓'
        break_even = _cents(average / (1 - fee), ROUND_UP)
        cost = f'按已登记均价 ¥{average:,.2f}，估算每件盈亏 ¥{net - average:+,.2f}，保本挂牌 ¥{break_even:,.2f}。'
    first_share = 2 if score >= SELL_STRONG else 1
    planned = (first_share * sellable + 2) // 3
    count = min(planned, demand)
    if count:
        start = f'从已确认能交易的 {sellable} 件中，首批最多出 {count} 件。'
        if count < planned:
            start += f'按持仓比例原为 {planned} 件，当前整个平台仅有 {demand} 件求购。'
    elif holding:
        start = f'当前记有 {holding} 件。先确认能转出的件数，再计算首批数量。此时建议出 0 件。'
    else:
        start = '当前库存为 0 件，建议卖出 0 件。等后续重新通过买入条件后再评估入场。'
    rebuy = _cents(net / RETURN_FLOOR, ROUND_DOWN)
    return {
        'title': title, 'summary': f'首批最多 {count} 件 · 参考毛价 ¥{price:,.2f}' if count else '有可交易库存时分批出手',
        'steps': [
            f'{start} 以当前求购 ¥{price:,.2f} 作首批参考，单价达到该价的实际可接数量需到平台逐档确认。',
            f'按费率估算每件到手 ¥{net:,.2f}。{cost} 求购撤单或价格低于首批参考时暂停并重新计算。',
            f'剩余仓位等下一个日线收盘复核。周线转强或日线重新收在前 10 日高点 ¥{resistance:,.2f} 之上时，'
            '取消剩余出手计划并复核方向。若弱势持续，用新盘口重算下一笔。',
            f'当下按减仓处理。以后只有在日周线重新通过买入条件、能以至多 ¥{rebuy:,.2f} 含费用回补时，'
            f'才考虑用可交易的老仓做 T。回补的新批次到账后重新计算 {TRADE_PROTECTION_DAYS} 天，'
            '回补价按约 2% 净价差计算。',
        ],
        'quantity': count, 'price': price, 'rebuy': rebuy, 'ready': count > 0,
    }

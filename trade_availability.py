from datetime import datetime
from math import ceil
from zoneinfo import ZoneInfo


TRADE_PROTECTION_DAYS = 7
TRADE_PROTECTION_SECONDS = TRADE_PROTECTION_DAYS * 86400
BEIJING = ZoneInfo('Asia/Shanghai')
DELIVERY_MODES = {
    'estimate': '按 Steam 到账时间加 7 天估算',
    'steam': '填写 Steam 显示的可交易时间',
    'ready': '已核对目标平台可交付',
    'unknown': '未到账或可交易时间待确认',
}


def beijing_time(timestamp, *, seconds=False):
    return datetime.fromtimestamp(timestamp, BEIJING).strftime('%Y-%m-%d %H:%M:%S' if seconds else '%Y-%m-%d %H:%M')


def delivery_status(position, platform, now):
    steam = position.get('steam_delivery') or {}
    channel = 'market' if platform == 'STEAM' else 'trade'
    unlock_at = steam.get(f'{channel}_unlock_at')
    restricted = min(position['quantity'], max(position.get('locked_quantity', 0), steam.get(f'{channel}_blocked', 0)))
    available = min(
        max(position.get('available_quantity', 0), steam.get(f'{channel}_ready', 0)),
        position['quantity'] - restricted,
    )
    upcoming = (timestamp for timestamp in (position.get('next_unlock_at'), unlock_at)
                if timestamp is not None and timestamp > now)
    # A passed deadline can trigger a fresh market review. A Steam flag of zero still blocks delivery.
    released_at = max(position.get('last_unlock_at') or 0, unlock_at if unlock_at and unlock_at <= now else 0)
    return {
        'available': available, 'restricted': restricted, 'unknown': position['quantity'] - restricted - available,
        'unlock_at': min(upcoming, default=None), 'released_at': released_at,
    }


def exit_state(delivery, quote_at):
    if delivery['available']:
        return 'ready' if quote_at is not None and quote_at >= delivery['released_at'] else 'refresh'
    return 'locked' if delivery['restricted'] else 'verify'


def delivery_text(delivery, now):
    parts = [f'可交付 {delivery["available"]} 件']
    if delivery['restricted']:
        parts.append(f'锁定或受限 {delivery["restricted"]} 件')
    if delivery['unknown']:
        parts.append(f'待核验 {delivery["unknown"]} 件')
    if unlock_at := delivery['unlock_at']:
        days, remaining = divmod(max(0, ceil((unlock_at - now) / 60)), 1440)
        hours, minutes = divmod(remaining, 60)
        parts.append(f'最早预计解锁 {beijing_time(unlock_at)}（北京时间，剩 {days} 天 {hours} 小时 {minutes} 分）')
    return ' · '.join(parts)


EXIT_LABELS = {'ready': '出手信号', 'locked': '锁仓风险', 'verify': '可交付状态待核验', 'refresh': '解锁后待复核报价'}

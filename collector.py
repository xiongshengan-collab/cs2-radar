import logging
import os
import sqlite3
import time

from names_zh import extract, resolve
from radar_core import quotes, save
from steam_mcp import MCPError, call, redact

logger = logging.getLogger(__name__)


def request(key, name=None, args=None, **kwargs):
    for attempt in range(3):
        try:
            return call(key, name, args, **kwargs)
        except MCPError as exc:
            if not exc.retryable or attempt == 2:
                raise
            delay = 2 ** (attempt + 1)
            logger.warning('%s %s 秒后重试。', exc, delay)
            time.sleep(delay)


def collect(key, names, resolved):
    try:
        schemas = request(key)
    except MCPError as exc:
        logger.error('连接 SteamDT 失败 · %s', exc)
        return

    def search(text):
        return extract(request(key, 'search_items', schemas=schemas, query=text))

    scanned = set()
    for entered in names:
        try:
            if entered not in resolved:
                resolved[entered] = resolve(entered, search=search)
            name = resolved[entered]
            if name in scanned:
                continue
            scanned.add(name)
            data = request(key, 'get_item_prices', {'marketHashName': name}, schemas=schemas)
            frame = quotes(data)
            if frame.empty or not frame.valid.any():
                logger.warning('%s · 本次无有效平台报价。', redact(name, key))
            else:
                inserted = save(name, frame)
                logger.info('%s · %s 个有效平台，新增 %s 条快照。',
                            redact(name, key), int(frame.valid.sum()), inserted)
        except (MCPError, ValueError) as exc:
            logger.warning('%s · %s', redact(entered, key), exc)
            if isinstance(exc, MCPError) and exc.blocked:
                break
        except sqlite3.Error:
            logger.error('%s · SQLite 写入失败，请检查数据库目录。', redact(entered, key))
        time.sleep(2)


def main():
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    key = os.getenv('STEAMDT_API_KEY', '').strip()
    names = list(dict.fromkeys(
        line.strip() for line in os.getenv('RADAR_ITEMS', '').splitlines() if line.strip()
    ))
    if not key or not names:
        logger.error('请配置 STEAMDT_API_KEY 和 RADAR_ITEMS 后再启动采集器。')
        return 2
    try:
        interval = max(60, int(os.getenv('RADAR_INTERVAL', '900')))
    except ValueError:
        logger.error('RADAR_INTERVAL 必须是整数秒。')
        return 2

    resolved = {}
    logger.info('启动采集器 · %s 个输入，每 %s 秒一轮。', len(names), interval)
    try:
        while True:
            started = time.monotonic()
            collect(key, names, resolved)
            time.sleep(max(1, interval - (time.monotonic() - started)))
    except KeyboardInterrupt:
        logger.info('采集器已停止。')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
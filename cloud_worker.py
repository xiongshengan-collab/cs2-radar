import argparse
import logging
import os
import sqlite3
import time
import tomllib
from contextlib import closing
from pathlib import Path

from market_scan import _claim_run, _connect, _run, _watch

def initialize():
    with closing(_connect()) as connection, connection:
        connection.execute('BEGIN IMMEDIATE')
        # Only a brand-new watch list gets the default. A user's pause persists across restarts.
        connection.execute(
            """INSERT INTO market_watch(platform,enabled)
               SELECT 'YOUPIN',1 WHERE NOT EXISTS (SELECT 1 FROM market_watch)"""
        )


def next_run():
    with closing(_connect()) as connection:
        watch = connection.execute(
            """SELECT w.platform FROM market_watch w WHERE w.enabled=1
               ORDER BY (SELECT MAX(r.id) FROM market_runs r WHERE r.platform=w.platform) DESC,
                        w.platform LIMIT 1"""
        ).fetchone()
    if watch is None:
        return None
    return _claim_run(watch['platform'], .025, background=True)


def _key():
    value = os.getenv('STEAMDT_API_KEY', '').strip()
    if value:
        return value
    try:
        with Path('.streamlit/secrets.toml').open('rb') as config:
            key = tomllib.load(config).get('STEAMDT_API_KEY')
    except (OSError, ValueError):
        raise SystemExit('扫描后台无法读取挂载的 Secrets，请检查路径、权限和 TOML 格式。') from None
    if not isinstance(key, str) or not key.strip():
        raise SystemExit('扫描后台需要在挂载的 Secrets 中配置 STEAMDT_API_KEY。')
    return key.strip()


def run_window(key, seconds):
    initialize()
    job = next_run()
    if job is None:
        return
    run_id, owner = job
    try:
        _run(key, run_id, owner, until=time.monotonic() + seconds)
    finally:
        with closing(_connect()) as connection, connection:
            connection.execute(
                '''UPDATE market_runs SET state='paused',lease_until=0,note='本次分批已保存，等待下一次计划运行。'
                   WHERE id=? AND owner=? AND state IN ('running','pausing')''', (run_id, owner),
            )


def main():
    parser = argparse.ArgumentParser(description='运行独立的雷达后台扫描器')
    parser.add_argument('--window', type=int, help='单次分批的运行秒数')
    args = parser.parse_args()
    if args.window is not None and not 5 <= args.window <= 3600:
        parser.error('分批运行时间必须在 5 到 3600 秒之间。')
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(message)s')
    key = _key()
    if args.window is not None:
        run_window(key, args.window)
        return
    initialized = False
    while True:
        try:
            if not initialized:
                initialize()
                initialized = True
            job = next_run()
            if job is not None:
                logging.info('后台开始处理扫描 %d。', job[0])
                _watch(key, *job)
        except sqlite3.Error:
            logging.warning('暂时无法访问扫描数据库，将自动重试。')
        time.sleep(3)


if __name__ == '__main__':
    main()

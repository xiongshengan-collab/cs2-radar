import argparse
import os
import sqlite3
import tempfile
import zipfile
import zlib
from contextlib import closing
from io import BytesIO
from pathlib import Path

import requests
from cryptography.fernet import Fernet, InvalidToken

ARTIFACT = 'cs2-radar-checkpoint'
PAYLOAD = 'radar.sqlite3.enc'
MAX_ARTIFACT_BYTES = 20 * 1024 * 1024


def save_checkpoint(db_path, output, cipher):
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        copy = Path(tmp) / 'checkpoint.sqlite3'
        with closing(sqlite3.connect(db_path)) as current, closing(sqlite3.connect(copy)) as backup:
            current.backup(backup)
        payload = cipher.encrypt(zlib.compress(copy.read_bytes()))
        if len(payload) > MAX_ARTIFACT_BYTES:
            raise ValueError('加密快照超过设定的存储上限。')
        output.write_bytes(payload)


def restore_checkpoint(db_path, payload, cipher):
    if len(payload) > MAX_ARTIFACT_BYTES:
        raise ValueError('云端快照超出大小限制。')
    data = zlib.decompress(cipher.decrypt(payload))
    if not data.startswith(b'SQLite format 3\x00'):
        raise ValueError('云端快照不是有效的 SQLite 数据。')
    temporary = db_path.with_suffix('.restoring')
    temporary.write_bytes(data)
    temporary.replace(db_path)


def download_checkpoint():
    repo = os.environ['GITHUB_REPOSITORY']
    branch = os.environ['GITHUB_REF_NAME']
    headers = {'Authorization': 'Bearer ' + os.environ['GITHUB_TOKEN'], 'Accept': 'application/vnd.github+json'}
    base = f'https://api.github.com/repos/{repo}/actions/artifacts'
    response = requests.get(base, headers=headers, params={'name': ARTIFACT, 'per_page': 20}, timeout=12)
    response.raise_for_status()
    matches = [
        row for row in response.json()['artifacts']
        if row['name'] == ARTIFACT and not row['expired'] and row.get('workflow_run', {}).get('head_branch') == branch
    ]
    if not matches:
        return None
    artifact = max(matches, key=lambda row: row['id'])
    if artifact['size_in_bytes'] > MAX_ARTIFACT_BYTES + 1024:
        raise ValueError('云端快照超出大小限制。')
    download = requests.get(f'{base}/{artifact["id"]}/zip', headers=headers, timeout=15)
    download.raise_for_status()
    with zipfile.ZipFile(BytesIO(download.content)) as archive:
        if archive.getinfo(PAYLOAD).file_size > MAX_ARTIFACT_BYTES:
            raise ValueError('云端快照超出大小限制。')
        return archive.read(PAYLOAD)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('command', choices=('restore', 'save'))
    parser.add_argument('--output', default=PAYLOAD)
    args = parser.parse_args()
    try:
        cipher = Fernet(os.environ['RADAR_CHECKPOINT_KEY'])
        db_path = Path(os.environ['RADAR_DB'])
        if args.command == 'save':
            save_checkpoint(db_path, Path(args.output), cipher)
        else:
            payload = download_checkpoint()
            if payload is not None:
                restore_checkpoint(db_path, payload, cipher)
    except (OSError, ValueError, KeyError, InvalidToken, requests.RequestException, sqlite3.Error, zipfile.BadZipFile, zlib.error):
        raise SystemExit('云端快照操作失败。请检查快照记录和加密设置。') from None


if __name__ == '__main__':
    main()

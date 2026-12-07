import os
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import cloud_worker
from market_scan import _connect, pause_scan, progress, start_scan


class CloudWorkerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {
            'RADAR_DB': str(Path(self.tmp) / 'test.sqlite3'),
            'RADAR_EXTERNAL_SCANNER': '1',
        }))

    def test_first_start_and_lease_recovery_keep_manual_pause(self):
        cloud_worker.initialize()
        run_id, owner = cloud_worker.next_run()
        first = progress('YOUPIN')
        self.assertEqual(first['state'], 'running')
        self.assertIsNone(cloud_worker.next_run())
        with closing(_connect()) as connection, connection:
            connection.execute('UPDATE market_runs SET lease_until=? WHERE id=?', (time.time() - 1, run_id))
        resumed, new_owner = cloud_worker.next_run()
        self.assertEqual(resumed, run_id)
        self.assertNotEqual(new_owner, owner)
        pause_scan(run_id)
        with closing(_connect()) as connection, connection:
            connection.execute('UPDATE market_runs SET lease_until=0 WHERE id=?', (run_id,))
        cloud_worker.initialize()
        self.assertIsNone(cloud_worker.next_run())
        self.assertFalse(progress('YOUPIN')['enabled'])

    def test_web_submits_and_cancels_independent_worker_requests(self):
        with patch('market_scan.threading.Thread') as thread:
            start_scan('test-key', 'BUFF', .03)
            queued = progress('BUFF')
            self.assertEqual(queued['state'], 'paused')
            self.assertTrue(queued['enabled'])
            self.assertEqual(cloud_worker.next_run()[0], queued['id'])
            thread.assert_not_called()
        self.assertEqual(progress('BUFF')['fee'], .03)

    def test_timed_run_releases_lease_without_disabling_watch(self):
        with patch('cloud_worker._run') as scan:
            cloud_worker.run_window('test-key', 30)
        scan.assert_called_once()
        saved = progress('YOUPIN')
        self.assertEqual(saved['state'], 'paused')
        self.assertTrue(saved['enabled'])
        self.assertEqual(cloud_worker.next_run()[0], saved['id'])

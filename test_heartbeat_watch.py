import copy
import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import heartbeat_watch
import monitor


class HeartbeatWatchTests(unittest.TestCase):
    def test_fresh_heartbeat_does_nothing_and_writes_no_commits(self):
        now = datetime(2026, 12, 13, 20, 35, 0, tzinfo=timezone.utc)
        main_state = {'schema': 1, 'targets': {}, 'completed_at': (now - timedelta(minutes=5)).isoformat()}
        saved = []

        class FakeStore:
            def __init__(self, test=False, *, filename=None):
                self.filename = filename

            def load(self, bootstrap):
                if self.filename == 'state.json':
                    return copy.deepcopy(main_state)
                return {'schema': 1, 'targets': {}, 'checks': {}, 'completed_at': None}

            def save(self, state, **kwargs):
                saved.append((self.filename, copy.deepcopy(state)))

        with patch.dict(os.environ, {'WATCHDOG_MODE': 'check', 'WATCHDOG_TEST_DELIVERY_FAULT': 'none'}), \
                patch.object(monitor, 'Store', FakeStore), \
                patch.object(heartbeat_watch, 'datetime') as dt_cls, \
                patch.object(monitor, 'deliver') as deliver:
            dt_cls.now.return_value = now
            dt_cls.fromisoformat = datetime.fromisoformat
            self.assertEqual(heartbeat_watch.run(), 0)
        self.assertEqual(saved, [])
        deliver.assert_not_called()

    def test_stale_heartbeat_alerts_once_retries_failed_channel_and_clears_silently(self):
        now = datetime(2026, 12, 13, 21, 0, 0, tzinfo=timezone.utc)
        stale_at = (now - timedelta(minutes=30)).isoformat()
        fresh_at = (now - timedelta(minutes=2)).isoformat()
        stores = {
            'state.json': {'schema': 1, 'targets': {}, 'completed_at': stale_at},
            'watchdog-state.json': {'schema': 1, 'targets': {}, 'checks': {}, 'completed_at': None},
        }
        sent = []

        class FakeStore:
            def __init__(self, test=False, *, filename=None):
                self.filename = filename

            def load(self, bootstrap):
                return copy.deepcopy(stores[self.filename])

            def save(self, state, **kwargs):
                stores[self.filename] = copy.deepcopy(state)

        env = {'WATCHDOG_MODE': 'check', 'WATCHDOG_TEST_DELIVERY_FAULT': 'none'}
        # Run 1: stale, telegram succeeds, email fails -> exit 1, email remains pending.
        with patch.dict(os.environ, env), patch.object(monitor, 'Store', FakeStore), \
                patch.object(heartbeat_watch, 'datetime') as dt_cls, \
                patch.object(monitor, 'deliver', side_effect=lambda ch, txt: (sent.append((ch, txt)), ch == 'telegram')[1]):
            dt_cls.now.return_value = now
            dt_cls.fromisoformat = datetime.fromisoformat
            self.assertEqual(heartbeat_watch.run(), 1)
        self.assertEqual([ch for ch, _ in sent], ['telegram', 'email'])
        self.assertIn('Резервный мониторинг не завершал проверки', sent[0][1])
        self.assertIn('GITHUB_DISPATCH_TOKEN', sent[0][1])

        # Run 2: still stale -> retries ONLY email, no duplicate telegram.
        sent.clear()
        with patch.dict(os.environ, env), patch.object(monitor, 'Store', FakeStore), \
                patch.object(heartbeat_watch, 'datetime') as dt_cls, \
                patch.object(monitor, 'deliver', side_effect=lambda ch, txt: (sent.append((ch, txt)), True)[1]):
            dt_cls.now.return_value = now + timedelta(minutes=30)
            dt_cls.fromisoformat = datetime.fromisoformat
            self.assertEqual(heartbeat_watch.run(), 0)
        self.assertEqual([ch for ch, _ in sent], ['email'])

        # Run 3: still stale, both channels already accepted -> zero sends.
        sent.clear()
        with patch.dict(os.environ, env), patch.object(monitor, 'Store', FakeStore), \
                patch.object(heartbeat_watch, 'datetime') as dt_cls, \
                patch.object(monitor, 'deliver', side_effect=lambda ch, txt: (sent.append((ch, txt)), True)[1]):
            dt_cls.now.return_value = now + timedelta(minutes=60)
            dt_cls.fromisoformat = datetime.fromisoformat
            self.assertEqual(heartbeat_watch.run(), 0)
        self.assertEqual(sent, [])

        # Run 4: monitor resumes -> clears watchdog state silently (no recovery message).
        stores['state.json']['completed_at'] = fresh_at
        with patch.dict(os.environ, env), patch.object(monitor, 'Store', FakeStore), \
                patch.object(heartbeat_watch, 'datetime') as dt_cls, \
                patch.object(monitor, 'deliver', side_effect=lambda ch, txt: (sent.append((ch, txt)), True)[1]):
            dt_cls.now.return_value = now
            dt_cls.fromisoformat = datetime.fromisoformat
            self.assertEqual(heartbeat_watch.run(), 0)
        self.assertEqual(sent, [])
        self.assertEqual(stores['watchdog-state.json']['targets'], {})
        self.assertEqual(stores['watchdog-state.json']['status'], 'ok')

    def test_synthetic_mode_uses_isolated_test_state_and_marks_message(self):
        used_files = []
        sent = []

        class FakeStore:
            def __init__(self, test=False, *, filename=None):
                self.filename = filename
                used_files.append(filename)

            def load(self, bootstrap):
                return {'schema': 1, 'targets': {}, 'checks': {}, 'completed_at': None}

            def save(self, state, **kwargs):
                pass

        with patch.dict(os.environ, {'WATCHDOG_MODE': 'test-stale', 'WATCHDOG_TEST_DELIVERY_FAULT': 'none'}), \
                patch.object(monitor, 'Store', FakeStore), \
                patch.object(monitor, 'deliver', side_effect=lambda ch, txt: (sent.append((ch, txt)), True)[1]):
            self.assertEqual(heartbeat_watch.run(), 0)
        self.assertEqual(used_files, ['test-watchdog-state.json'])
        self.assertTrue(all(txt.startswith('[ТЕСТ]') for _, txt in sent))

    def test_live_mode_rejects_delivery_fault(self):
        with patch.dict(os.environ, {'WATCHDOG_MODE': 'check', 'WATCHDOG_TEST_DELIVERY_FAULT': 'all'}):
            with self.assertRaises(ValueError):
                heartbeat_watch.run()


if __name__ == '__main__':
    unittest.main()

from concurrent.futures import Future
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from requests import ConnectionError, Timeout

from resourcemgr.cloud_auth import CloudAuthRequired, CloudCancelled, CloudError
from resourcemgr.cloud_backup import asset_key
from resourcemgr.cloud_refresh import RemoteInventory, RefreshResult, read_refresh, reconcile
from resourcemgr.google_drive import Drive, RefreshTimeout


def asset(file_id, content='a', *, parent='game', corrupt=False):
    digest = content * 64
    properties = {'asset': asset_key('resource', digest), 'scope': 'production', 'version': '1',
                  'type': 'resource', 'size': '42', 'sha256': digest, 'appid': '0', 'id': 'local-' + content}
    return {'id': file_id, 'name': file_id + '.zip', 'size': '43' if corrupt else '42', 'parents': [parent],
            'appProperties': properties, 'sha256Checksum': digest}


def folder(file_id, parent, marker):
    return {'id': file_id, 'parents': [parent], 'appProperties': {'folder': marker}}


class Reply:
    def __init__(self, value, code=200):
        self.status_code, self.value = code, value

    def json(self):
        return self.value

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


class Session:
    def __init__(self, *replies):
        self.replies = iter(replies)
        self.calls = []

    def request(self, method, url, **kw):
        self.calls.append((method, url.rsplit('/', 1)[-1], kw))
        reply = next(self.replies)
        if isinstance(reply, Exception):
            raise reply
        return reply

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass


QUOTA = {'limit': '5000000000000', 'usage': '14645899100', 'usageInDrive': '14000000000', 'usageInDriveTrash': '9'}


class RefreshTransportTests(unittest.TestCase):
    def refresh(self, session):
        deadline = monotonic() + 35
        drive = Drive(session, deadline=deadline)
        with patch('resourcemgr.cloud_refresh.open_drive', return_value=drive) as connect:
            result = read_refresh(object(), 'steam-root', cancelled=lambda: False, deadline=deadline)
        self.assertFalse(connect.call_args.kwargs['persist'])
        return result

    def test_quota_and_scoped_multipage_inventory_preserve_raw_bytes(self):
        good, remote_only = asset('new'), asset('remote', 'b')
        invalid = asset('bad', 'c', corrupt=True)
        moved = asset('outside', 'd', parent='other-app')
        session = Session(
            Reply({'storageQuota': QUOTA}),
            Reply({'files': [folder('rs', 'steam-root', 'steamx:production:resource')]}),
            Reply({'files': [folder('game', 'rs', 'steamx:production:resource:0')]}),
            Reply({'files': [good], 'nextPageToken': 'page-2'}),
            Reply({'files': [remote_only, invalid, moved]}),
        )
        result = self.refresh(session)
        self.assertEqual(result.quota, QUOTA)
        self.assertIsNotNone(result.quota_at)
        self.assertEqual(result.inventory.rows, [good, remote_only])
        self.assertEqual(result.inventory.rejected_ids, {'bad', 'outside'})
        self.assertIn('部分成功', result.status())
        self.assertEqual([call[1] for call in session.calls], ['about', 'files', 'files', 'files', 'files'])
        self.assertEqual(session.calls[0][2]['params'], {'fields': 'storageQuota'})
        self.assertEqual(session.calls[-1][2]['params']['pageToken'], 'page-2')
        self.assertIn("key='scope' and value='production'", session.calls[-1][2]['params']['q'])
        self.assertTrue(all(call[2]['timeout'][1] <= 6 for call in session.calls))

    def test_repeated_page_or_incomplete_scan_keeps_fresh_quota(self):
        for pages in ((Reply({'files': [], 'nextPageToken': 'p'}), Reply({'files': [], 'nextPageToken': 'p'})),
                      (Reply({'incompleteSearch': True}),)):
            with self.subTest(pages=len(pages)):
                session = Session(Reply({'storageQuota': QUOTA}), *pages)
                result = self.refresh(session)
                self.assertEqual(result.quota, QUOTA)
                self.assertIsNone(result.inventory)
                self.assertIn('部分成功', result.status())

    def test_network_timeout_disconnect_and_401_are_bounded(self):
        for exception in (Timeout(), ConnectionError()):
            with self.subTest(exception=type(exception).__name__), patch('resourcemgr.google_drive.time.sleep'):
                session = Session(exception, exception, Reply({'files': []}), Reply({'files': []}))
                result = self.refresh(session)
                self.assertIsNone(result.quota)
                self.assertIsNotNone(result.inventory)
                self.assertEqual(len(session.calls), 4)
                if isinstance(exception, Timeout):
                    self.assertIsInstance(result.quota_error, RefreshTimeout)
        session = Session(Reply({}, 401))
        result = self.refresh(session)
        self.assertIsInstance(result.quota_error, CloudAuthRequired)
        self.assertEqual(len(session.calls), 1)
        self.assertIn('重新连接', result.status())

    def test_reconcile_receipts_handles_removed_changed_or_uncommitted_ids(self):
        good, pending, mismatch = asset('new-id'), asset('pending-upload', 'c'), asset('wrong-size', 'd', corrupt=True)
        removed = asset('deleted', 'b')
        latest = asset('just-uploaded', 'e')
        def receipt(cloud_file, *, file_id=None, status='done'):
            return {'asset_key': cloud_file['appProperties']['asset'], 'file_id': file_id or cloud_file['id'],
                    'status': status, 'error': '', 'progress': 0}

        queue = [receipt(good, file_id='old-id'), receipt(removed), receipt(pending, status='queued'),
                 receipt(mismatch), receipt(latest)]
        snapshot = RemoteInventory([good, pending], {'wrong-size'}, set(),
                                   {(row['asset_key'], row['file_id']) for row in queue[:4]})
        shown = reconcile(queue, snapshot, transferring=False)
        self.assertEqual([(row['status'], row['file_id']) for row in shown], [
            ('done', 'new-id'), ('missing', 'deleted'), ('done', 'pending-upload'),
            ('failed', 'wrong-size'), ('done', 'just-uploaded'),
        ])
        self.assertEqual(queue[0]['file_id'], 'old-id')
        self.assertEqual(reconcile(queue, snapshot, transferring=True)[2]['status'], 'queued')


class RefreshQtTests(unittest.TestCase):
    def setUp(self):
        from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget
        from resourcemgr.cloud_dialogs import CloudUi

        self.app = QApplication.instance() or QApplication([])
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.window = QWidget()
        self.window.ready = True
        self.window.save_ui = SimpleNamespace(relocating=False, restarting=False)
        self.window.data_directory = Path(temporary.name)
        self.window.record_feedback = lambda _: None
        self.cloud = CloudUi(self.window)
        self.addCleanup(self.cloud.close)
        self.cloud.settings(QVBoxLayout(self.window))
        self.cloud.connected = 'isolated-account'
        self.cloud.root_id = 'steam-root'
        self.cloud.prefs = self.cloud.queue.prefs({'automatic': True})
        self.cloud.local_inventory = lambda: []

    def drain(self):
        self.cloud.refresh_job[0].result(4)
        self.cloud.poll_refresh()

    def test_noop_automatic_check_no_network_and_no_stale_label(self):
        with patch('resourcemgr.cloud_dialogs.inventory', return_value=[]), patch.object(self.cloud, 'cloud') as connect:
            self.cloud.tick()
            self.cloud.future[0].result(4)
            self.cloud.poll()
            connect.assert_not_called()
        self.assertNotIn('正在检查', self.cloud.feedback.text())

    def test_duplicate_refresh_keeps_upload_worker_available_and_merges_batch_followup(self):
        start, release = Event(), Event()
        self.addCleanup(release.set)
        result_old = RefreshResult(quota={'usage': '1'}, quota_at=datetime.now(), inventory=RemoteInventory([], set(), set()))
        result_new = RefreshResult(quota=QUOTA, quota_at=datetime.now(), inventory=RemoteInventory([], set(), set()))

        def read(*args, **kw):
            if not start.is_set():
                start.set()
                release.wait(4)
                return result_old
            return result_new

        with patch('resourcemgr.cloud_dialogs.read_refresh', side_effect=read) as mocked:
            self.cloud.request_refresh()
            self.assertTrue(start.wait(2))
            for _ in range(8):
                self.cloud.request_refresh()
            self.assertTrue(self.cloud.run('正在上传…', lambda: '两个文件已上传', operation='upload'))
            self.cloud.future[0].result(2)
            self.cloud.poll()
            self.cloud.request_refresh()
            self.assertEqual(mocked.call_count, 1)
            release.set()
            self.drain()
            self.assertIsNone(self.cloud.quota)
            self.drain()
            self.assertEqual(mocked.call_count, 2)
        self.assertEqual(self.cloud.quota, QUOTA)
        self.assertIn('检查完成', self.cloud.feedback.text())

    def test_unchanged_quota_is_success_then_errors_retain_accepted_snapshot(self):
        result = RefreshResult(quota=QUOTA.copy(), quota_at=datetime.now(), inventory=RemoteInventory([], set(), set()))
        with patch('resourcemgr.cloud_dialogs.read_refresh', return_value=result) as read:
            self.cloud.request_refresh()
            self.drain()
            self.cloud.request_refresh()
            self.drain()
            self.cloud.show_page()
            self.assertEqual(read.call_count, 2)
        self.cloud.future[0].result(2)
        self.cloud.poll()
        self.cloud.apply_refresh(RefreshResult(quota_error=CloudError('disconnected')))
        self.assertEqual(self.cloud.quota, QUOTA)
        self.assertIn('检查失败', self.cloud.feedback.text())
        self.cloud.apply_refresh(RefreshResult(quota_error=CloudAuthRequired('expired')))
        self.assertTrue(self.cloud.refresh_needs_auth)
        self.assertEqual(self.cloud.view.connection_state.text(), '需要重新授权')
        self.assertIn('14.65', self.cloud.view.capacity.text())

    def test_timeout_and_user_cancel_drop_late_worker_result(self):
        for timeout in (True, False):
            with self.subTest(timeout=timeout):
                delayed = Future()
                self.cloud.refresh_job = delayed, Event(), self.cloud.refresh_epoch, monotonic() - 3, set()
                self.cloud.refresh_overdue = False
                if timeout:
                    self.cloud.poll_refresh()
                    self.assertIn('超时', self.cloud.feedback.text())
                else:
                    self.cloud.cancel_refresh()
                    self.assertIn('取消', self.cloud.feedback.text())
                delayed.set_result(RefreshResult(quota=QUOTA, quota_at=datetime.now()))
                self.cloud.poll_refresh()
                self.assertIsNone(self.cloud.refresh_job)
                self.assertIsNone(self.cloud.quota)

    def test_restored_session_refreshes_and_expired_page_cache_triggers_new_check(self):
        with patch.object(self.cloud.vault, 'load', return_value={'client': {}, 'authorization': {'fixture': True}}), \
                patch.object(self.cloud, 'resume_connection', return_value=('steam-root', {}, 'isolated-account')), \
                patch('resourcemgr.cloud_dialogs.read_refresh', return_value=RefreshResult(quota=QUOTA)) as read:
            self.cloud.start()
            self.cloud.future[0].result(2)
            self.cloud.poll()
            self.drain()
            self.cloud.future[0].result(2)
            self.cloud.poll()
            self.cloud.last_refresh -= 130
            self.cloud.show_page()
            self.drain()
            self.assertEqual(read.call_count, 2)

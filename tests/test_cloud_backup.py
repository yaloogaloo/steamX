import hashlib
import json
import os
from contextlib import closing, nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, sleep
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import build_opener, ProxyHandler
from zipfile import ZipFile

from resourcemgr.cloud_acceptance import verify
from resourcemgr.cloud_auth import AUTH, TOKEN, CloudCancelled, CloudError, CredentialVault, authorize, read_client
from resourcemgr.cloud_backup import CloudBackup, Queue, database_snapshot, import_download, inventory, read_database
from resourcemgr.google_drive import CHUNK, Drive, hashes, verify_remote
from resourcemgr.save_backup import SaveConflict
from resourcemgr.save_paths import SavePath
from resourcemgr.service import Manager
from resourcemgr.steam_process import STOPPED


class MemoryVault(dict):
    def load(self):
        return self

    def update(self, key, value):
        self[key] = value


class FakeDrive:
    namespace = 'test'
    cancelled = staticmethod(lambda: False)
    property_query = staticmethod(Drive.property_query)

    def __init__(self):
        self.items = {}
        self.content = {}
        self.session = nullcontext()
        self.next = 0
        self.interrupt = True

    def root(self):
        return 'root'

    def quota(self):
        return {'usage': '14645899100', 'limit': '5000000000000'}

    def folder(self, parent, key, title):
        return parent + '/' + key

    def reserve_id(self):
        self.next += 1
        return str(self.next)

    def file(self, key):
        return self.items.get(key)

    def list_files(self, expression):
        return (row for row in self.items.values()
                if "key='asset'" not in expression or row['appProperties']['asset'] in expression)

    def upload(self, path, metadata, file_id, session, persist, progress):
        if self.interrupt:
            self.interrupt = False
            persist('opaque session URL')
            progress(12)
            raise CloudError('test disconnect')
        content = path.read_bytes()
        row = dict(metadata, id=file_id, size=str(len(content)), sha256Checksum=hashlib.sha256(content).hexdigest())
        self.items[file_id] = row
        self.content[file_id] = content
        return row

    def download(self, file_id, path, props):
        path.write_bytes(self.content[file_id])


class Response:
    def __init__(self, code, headers=None, body=None):
        self.status_code, self.headers, self.value = code, headers or {}, body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def json(self):
        return self.value


class CloudTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.work = Path(self.temp.name)
        self.manager = Manager(self.work / 'data')
        self.addCleanup(self.manager.close)

    def resource(self, directory, contents=b'-- fixture'):
        directory.mkdir()
        path = directory / 'Resource.zip'
        with ZipFile(path, 'w') as zipped:
            zipped.writestr('file.lua', contents)
        return path

    @unittest.skipUnless(os.name == 'nt', 'Windows DPAPI')
    def test_desktop_json_and_dpapi_vault(self):
        path = self.work / 'client.json'
        synthetic = 'synthetic-client-secret'
        fields = {'client_id': 'fixture.apps.googleusercontent.com', 'client_secret': synthetic,
                  'auth_uri': AUTH, 'token_uri': TOKEN}
        path.write_text(json.dumps({'installed': fields}), encoding='utf-8')
        vault = CredentialVault(self.manager.data)
        vault.set_client(path)
        vault.update('authorization', {'refresh_token': 'synthetic-refresh'})
        raw = vault.path.read_bytes()
        self.assertNotIn(synthetic.encode(), raw)
        self.assertNotIn(b'synthetic-refresh', raw)
        self.assertEqual(vault.load()['authorization']['refresh_token'], 'synthetic-refresh')
        vault.disconnect()
        self.assertNotIn('authorization', vault.load())
        for invalid in ({'web': fields}, {'installed': dict(fields, token_uri='https://example.test/token')}):
            path.write_text(json.dumps(invalid), encoding='utf-8')
            with self.assertRaises(CloudError):
                read_client(path)

    def test_interrupted_upload_keeps_id_progress_and_vault_session(self):
        path = self.resource(self.work / 'source')
        self.manager.import_resource(path)
        asset, = inventory(self.manager.data, ('resource',))
        drive, vault = FakeDrive(), MemoryVault()
        service = CloudBackup(self.manager.data, vault, drive, 'one')
        with self.assertRaisesRegex(CloudError, 'disconnect'):
            service.publish(asset)
        row = Queue(self.manager.data).status('one', asset.key)
        self.assertEqual((row['file_id'], row['progress'], row['status']), ('1', 12, 'failed'))
        self.assertNotIn(b'opaque session URL', service.queue.path.read_bytes())
        self.assertIn('opaque session URL', vault.values())
        again = CloudBackup(self.manager.data, vault, drive, 'one')
        self.assertEqual(again.publish(asset)['id'], '1')
        self.assertEqual(again.publish(asset)['id'], '1')
        self.assertEqual(drive.next, 1)
        self.assertIsNone(service.queue.status('other-account', asset.key))
        self.assertEqual(hashes(path)[1], asset.sha)
        self.manager.delete_resource(asset.id)
        self.assertIn('1', drive.items)

    def test_drive_probes_server_offset_and_sends_only_remaining_chunk(self):
        source = self.work / 'test.zip'
        source.write_bytes(b'a' * CHUNK + b'tail')
        session = 'https://www.googleapis.com/upload/drive/v3/files?upload_id=opaque'
        calls, offsets = [], []
        drive = Drive(None)

        def request(method, url, **kwargs):
            calls.append((method, url, kwargs['headers']['Content-Range'], kwargs['data']))
            if len(calls) == 1:
                return Response(308, {'Range': f'bytes=0-{CHUNK - 1}'})
            return Response(200, body={'id': 'reserved'})

        with patch.object(drive, 'request', side_effect=request):
            result = drive.upload(source, {'mimeType': 'application/zip',
                                           'appProperties': {'size': str(CHUNK + 4)}},
                                  'reserved', session, self.fail, offsets.append)
        self.assertEqual(result['id'], 'reserved')
        self.assertEqual(calls[0][2], f'bytes */{CHUNK + 4}')
        self.assertEqual(calls[1][2:], (f'bytes {CHUNK}-{CHUNK + 3}/{CHUNK + 4}', b'tail'))
        self.assertEqual(offsets, [CHUNK, CHUNK + 4])
        with self.assertRaises(CloudError):
            Drive.validate_session('https://example.test/upload/drive/v3/files?upload_id=opaque')

    def test_oauth_callback_ignores_wrong_state_before_exchange(self):
        vault = MemoryVault(client={'installed': {}})
        replies = []
        received = []

        class Credentials:
            refresh_token = 'fixture'
            granted_scopes = []

            @staticmethod
            def to_json():
                return '{"refresh_token":"fixture"}'

        class Flow:
            credentials = Credentials()

            @staticmethod
            def authorization_url(**kwargs):
                return 'https://example.test/auth', 'expected-state'

            @staticmethod
            def fetch_token(**kwargs):
                received.append(kwargs['code'])

        flow = Flow()
        thread = None

        def browser(_):
            nonlocal thread

            def callback():
                opener = build_opener(ProxyHandler({}))
                for state, code in (('wrong', 'bad'), ('expected-state', 'good')):
                    try:
                        with opener.open(flow.redirect_uri + f'?state={state}&code={code}', timeout=3) as result:
                            replies.append(result.status)
                    except HTTPError as exc:
                        replies.append(exc.code)

            thread = Thread(target=callback)
            thread.start()

        with patch('google_auth_oauthlib.flow.InstalledAppFlow.from_client_config', return_value=flow):
            authorize(vault, browser, timeout=5)
        thread.join(timeout=4)
        self.assertEqual(replies, [400, 200])
        self.assertEqual(received, ['good'])

    def test_oauth_does_not_open_browser_until_loopback_probe_succeeds(self):
        vault = MemoryVault(client={'installed': {}})
        with (patch('google_auth_oauthlib.flow.InstalledAppFlow.from_client_config'),
              patch('resourcemgr.cloud_auth.create_connection', side_effect=OSError)):
            with self.assertRaisesRegex(CloudError, '未打开授权页面'):
                authorize(vault, self.fail, timeout=0)
        self.assertNotIn('authorization', vault)

    def test_oauth_distinguishes_browser_failure_timeout_and_cancel(self):
        vault = MemoryVault(client={'installed': {}})
        with patch('google_auth_oauthlib.flow.InstalledAppFlow.from_client_config') as factory:
            factory.return_value.authorization_url.return_value = ('https://example.test/auth', 'state')
            with self.assertRaisesRegex(CloudError, '无法打开默认浏览器'):
                authorize(vault, lambda _: False, timeout=0)
            with self.assertRaisesRegex(CloudError, '授权超时'):
                authorize(vault, lambda _: True, timeout=0)
            with self.assertRaises(CloudCancelled):
                authorize(vault, self.fail, cancelled=lambda: True, timeout=0)
            factory.return_value.fetch_token.assert_not_called()
        self.assertNotIn('authorization', vault)

    def test_synthetic_acceptance_checks_download_against_local_zip(self):
        messages = []
        drive = FakeDrive()
        drive.interrupt = False
        with patch('resourcemgr.cloud_acceptance.open_drive', return_value=drive) as connect:
            result = verify(self.work, MemoryVault(), progress=messages.append)
        self.assertTrue(connect.call_args.kwargs['namespace'].startswith('stage010-fixture-'))
        self.assertTrue(result['chunked_upload'])
        self.assertTrue(result['existing_save_protected'])
        self.assertEqual((result['uploads'], result['restored_files']), (3, 2))
        self.assertTrue(any('SHA-256' in message for message in messages))
        self.assertFalse(list(self.work.glob('gd-*')))

    def test_qt_reports_browser_launch_failure_and_reenables_connection(self):
        from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget
        from resourcemgr.cloud_dialogs import CloudUi

        app = QApplication.instance() or QApplication([])
        window = QWidget()
        window.data_directory = self.manager.data
        window.ready = True
        window.save_ui = SimpleNamespace(relocating=False, restarting=False)
        messages = []
        window.record_feedback = messages.append
        cloud = CloudUi(window)
        self.addCleanup(cloud.close)
        cloud.settings(QVBoxLayout(window))
        cloud.vault = MemoryVault(client={'installed': {}})
        cloud.start()
        deadline = monotonic() + 4
        while cloud.future and monotonic() < deadline:
            app.processEvents()
            sleep(0.01)
        self.assertTrue(cloud.loaded)
        self.assertTrue(cloud.connect_button.isEnabled())
        with (patch('google_auth_oauthlib.flow.InstalledAppFlow.from_client_config') as flow,
              patch('resourcemgr.cloud_dialogs.QDesktopServices.openUrl', return_value=False) as open_url):
            flow.return_value.authorization_url.return_value = ('https://example.test/auth', 'state')
            cloud.connect_button.click()
            self.assertTrue(cloud.authorizing)
            self.assertFalse(cloud.connect_button.isEnabled())
            self.assertEqual(cloud.pause_button.text(), '取消授权')
            deadline = monotonic() + 4
            while cloud.future and monotonic() < deadline:
                app.processEvents()
                sleep(0.01)
            open_url.assert_called_once()
            flow.return_value.fetch_token.assert_not_called()
        self.assertIsNone(cloud.future)
        self.assertEqual(messages[-1], '无法打开默认浏览器。')
        self.assertEqual(cloud.connect_button.text(), '重新连接 Google Drive')
        self.assertTrue(cloud.connect_button.isEnabled())
        self.assertFalse(cloud.verify_button.isEnabled())

    def test_same_filename_different_bytes_are_independent_in_drive(self):
        for directory, contents in (('a', b'-- demo a'), ('b', b'-- demo b')):
            self.manager.import_resource(self.resource(self.work / directory, contents), unique_local=True)
        assets = list(inventory(self.manager.data, ('resource',)))
        self.assertEqual({asset.name for asset in assets}, {'Resource.zip'})
        drive = FakeDrive()
        drive.interrupt = False
        cloud = CloudBackup(self.manager.data, MemoryVault(), drive, 'one')
        ids = [cloud.publish(asset)['id'] for asset in assets]
        self.assertEqual(len(set(ids)), 2)
        self.assertEqual(len(cloud.list_assets()), 2)

    def test_cloud_metadata_and_digest_must_match(self):
        props = {'size': '5', 'sha256': 'a' * 64}
        row = {'id': 'upload', 'parents': ['expected'], 'size': 5, 'appProperties': props,
               'sha256Checksum': props['sha256']}
        self.assertIs(verify_remote(row, props, 'expected', ''), row)
        with self.assertRaises(CloudError):
            verify_remote(row, props, 'wrong', '')
        with self.assertRaises(CloudError):
            verify_remote(dict(row, sha256Checksum='f' * 64), props, 'expected', 'valid-md5')
        self.assertTrue(verify_remote(dict(row, sha256Checksum=None, md5Checksum='md5'), props, 'expected', 'md5'))

    def test_new_database_recovers_both_volumes_and_never_overwrites_save(self):
        source = self.resource(self.work / 'source')
        game = self.manager.import_resource(source).game_id
        self.manager.saves.set_root(str(self.work / 'saved'))
        roots = []
        for index in range(2):
            root = self.work / f'slot-{index}'
            root.mkdir()
            path = root / 'save.fixture'
            path.write_bytes(bytes([index]))
            roots.append(path)
            self.manager.saves.add_path(game, SavePath(str(root), 'directory'))
        self.assertEqual(self.manager.saves.backup(game, lambda _: STOPPED).status, 'done')
        assets = list(inventory(self.manager.data))
        target = Manager(self.work / 'target')
        self.addCleanup(target.close)
        target.saves.set_root(str(self.work / 'incoming'))
        for asset in sorted(assets, key=lambda item: item.kind, reverse=True):
            import_download(target, Path(asset.path), asset.properties('test'))
        self.assertEqual(len(target.games()), 1)
        self.assertEqual(target.games()[0]['id'], game)
        rows = target.saves.backups(game)
        self.assertEqual(len(rows), 2)
        self.assertEqual(len({row['batch_id'] for row in rows}), 1)
        keys = [row['id'] for row in rows]
        roots[1].unlink()
        roots[0].write_bytes(b'existing')
        with self.assertRaises(SaveConflict):
            target.saves.restore(game, keys, lambda _: STOPPED)
        self.assertEqual(roots[0].read_bytes(), b'existing')
        self.assertFalse(roots[1].exists())
        roots[0].unlink()
        self.assertEqual(target.saves.restore(game, keys, lambda _: STOPPED), 2)
        self.assertEqual([path.read_bytes() for path in roots], [b'\x00', b'\x01'])
        self.assertIsNone(target.db.execute('SELECT 1 FROM installed_file').fetchone())

    def test_snapshot_uses_sqlite_backup_and_has_no_cloud_state(self):
        self.manager.import_resource(self.resource(self.work / 'source'))
        queue = Queue(self.manager.data)
        queue.prefs({'automatic': True})
        self.assertFalse(Queue(self.work / 'other').path.exists())
        snapshot = database_snapshot(self.manager.data)
        with closing(read_database(snapshot.path)) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM package').fetchone()[0], 1)
            names = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertFalse({'upload', 'preference', 'identity'} & names)


if __name__ == '__main__':
    unittest.main()

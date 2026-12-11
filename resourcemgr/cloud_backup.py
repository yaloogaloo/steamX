"""Asset inventory, durable upload queue, and verified cloud downloads."""

import hashlib
import json
import re
import sqlite3
from time import monotonic
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from .cloud_auth import CloudAuthRequired, CloudCancelled, CloudError, credentials_for
from .filesystem import ManagerError, check_directories, file_stat, relative_path, target_path
from .google_drive import Drive, RefreshTimeout, RetryUpload, check_cancel, hashes, verify_remote
from .save_backup import validate_bundle


KINDS = {'resource': 'Resources', 'save': 'Saves', 'core': 'Core', 'database': 'Database'}
DEFAULTS = {'resource': True, 'save': True, 'core': False, 'database': False, 'automatic': False}
HEX = re.compile(r'[a-f0-9]{64}')


def read_database(path):
    db = sqlite3.connect(Path(path).absolute().as_uri() + '?mode=ro', uri=True, timeout=4)
    db.row_factory = sqlite3.Row
    return db


@dataclass(frozen=True)
class Asset:
    kind: str
    id: str
    game_id: str
    appid: int
    title: str
    name: str
    path: str
    size: int
    sha: str
    created: str = ''

    @property
    def key(self):
        return asset_key(self.kind, self.sha or self.id)

    def properties(self, namespace):
        values = {'scope': namespace, 'asset': self.key, 'type': self.kind, 'id': self.id,
                  'appid': str(self.appid), 'game': self.game_id, 'size': str(self.size),
                  'sha256': self.sha, 'created': self.created, 'version': '1'}
        return {key: value for key, value in values.items() if value}


def inventory(data, enabled=KINDS):
    with closing(read_database(data / 'manager.sqlite3')) as db:
        db.execute('BEGIN')
        if 'resource' in enabled or 'core' in enabled:
            for row in db.execute('''
                SELECT p.id,p.kind,p.name,p.archive_digest,p.created_at,a.path,a.size,g.id game_id,
                       g.name title,coalesce(s.appid,0) appid
                FROM package p LEFT JOIN original_archive a ON a.package_id=p.id
                LEFT JOIN package_game pg ON pg.package_id=p.id LEFT JOIN game g ON pg.game_id=g.id
                LEFT JOIN game_steam s ON s.game_id=g.id ORDER BY p.id
            '''):
                if row['kind'] not in enabled:
                    continue
                relative = row['path']
                path = target_path(str(data), relative) if relative else None
                yield Asset(row['kind'], row['id'], row['game_id'] or '', row['appid'], row['title'] or '',
                            Path(relative).name if relative else row['name'], str(path) if path else '',
                            row['size'] or 0, row['archive_digest'] or '', row['created_at'])
        if 'save' in enabled:
            for row in db.execute('''
                SELECT b.*,g.name title FROM save_backup b LEFT JOIN game g ON b.game_id=g.id
                ORDER BY b.created,b.id
            '''):
                path = Path(row['path'])
                yield Asset('save', row['id'], row['game_id'] or '', row['appid'], row['title'] or '',
                            path.name, str(path), row['size'], row['digest'], row['created'])


def database_snapshot(data):
    folder = data / 'cloud-snapshots'
    check_directories(folder, create=True)
    with TemporaryDirectory(prefix='snapshot-', dir=folder) as temporary:
        stage = Path(temporary) / 'manager.sqlite3'
        with closing(read_database(data / 'manager.sqlite3')) as source, closing(sqlite3.connect(stage)) as output:
            source.backup(output)
            if output.execute('PRAGMA integrity_check').fetchone() != ('ok',):
                raise CloudError('数据库快照完整性检查失败。')
        size, sha, _ = hashes(stage)
        output = folder / f'{sha}.sqlite3'
        if not output.exists():
            stage.rename(output)
        created = datetime.now(timezone.utc).isoformat(timespec='seconds')
        return Asset('database', sha, '', 0, '', f'steamX-{created[:10]}-{sha[:12]}.sqlite3',
                     str(output), size, sha, created)


class Queue:
    def __init__(self, data):
        self.path = Path(data) / 'cloud-queue.sqlite3'

    def connect(self):
        db = sqlite3.connect(self.path, timeout=4)
        db.row_factory = sqlite3.Row
        db.execute('''CREATE TABLE IF NOT EXISTS upload (
            account TEXT NOT NULL, asset_key TEXT NOT NULL, payload TEXT NOT NULL,
            status TEXT NOT NULL, file_id TEXT DEFAULT '', parent TEXT DEFAULT '',
            progress INTEGER DEFAULT 0, error TEXT DEFAULT '', PRIMARY KEY(account,asset_key)
        )''')
        db.execute('CREATE TABLE IF NOT EXISTS preference (name TEXT PRIMARY KEY, enabled INTEGER NOT NULL)')
        db.execute('CREATE TABLE IF NOT EXISTS identity (id INTEGER PRIMARY KEY CHECK(id=1), account TEXT NOT NULL)')
        return db

    def prefs(self, changes=None):
        with closing(self.connect()) as db, db:
            if changes:
                db.executemany('INSERT OR REPLACE INTO preference VALUES (?,?)',
                               [(key, int(bool(value))) for key, value in changes.items() if key in DEFAULTS])
            return dict(DEFAULTS, **{row['name']: bool(row['enabled']) for row in db.execute('SELECT * FROM preference')})

    def account(self, account=None):
        with closing(self.connect()) as db, db:
            if account is not None:
                db.execute('INSERT OR REPLACE INTO identity VALUES(1,?)', (account,))
            row = db.execute('SELECT account FROM identity WHERE id=1').fetchone()
            return row[0] if row else ''

    def enroll(self, account, asset, *, active=True):
        status = ('queued' if active else 'new') if asset.path else 'unavailable'
        with closing(self.connect()) as db, db:
            db.execute('INSERT OR IGNORE INTO upload (account,asset_key,payload,status) VALUES (?,?,?,?)',
                       (account, asset.key, json.dumps(vars(asset)), status))
            if status == 'queued':
                db.execute("UPDATE upload SET status='queued', payload=? "
                           "WHERE account=? AND asset_key=? AND status IN ('new','unavailable')",
                           (json.dumps(vars(asset)), account, asset.key))

    def status(self, account, asset_key, **changes):
        with closing(self.connect()) as db, db:
            if changes:
                assignments = ','.join(f'{key}=?' for key in changes)
                db.execute(f'UPDATE upload SET {assignments} WHERE account=? AND asset_key=?',
                           (*changes.values(), account, asset_key))
            return db.execute('SELECT * FROM upload WHERE account=? AND asset_key=?',
                              (account, asset_key)).fetchone()

    def rows(self, account):
        with closing(self.connect()) as db:
            return list(db.execute('SELECT * FROM upload WHERE account=? ORDER BY rowid', (account,)))

    def reset(self, account):
        with closing(self.connect()) as db, db:
            db.execute("UPDATE upload SET status='queued' WHERE account=? AND status='uploading'", (account,))


def parse_properties(row, namespace):
    props = row.get('appProperties') or {}
    if (props.get('scope') != namespace or props.get('version') != '1'
            or props.get('type') not in KINDS or not HEX.fullmatch(props.get('asset', ''))
            or not HEX.fullmatch(props.get('sha256', '')) or not props.get('id')
            or not re.fullmatch('[0-9]{1,13}', props.get('size', ''))
            or not re.fullmatch('[0-9]{1,10}', props.get('appid', ''))
            or int(props['appid']) >= 2**32 or not row.get('id')
            or str(row.get('size')) != props['size']
            or (row.get('sha256Checksum') and row['sha256Checksum'].lower() != props['sha256'])):
        raise CloudError('云端资产元数据不完整或校验失败。')
    expected = asset_key(props['type'], props['sha256'])
    if expected != props['asset']:
        raise CloudError('云端资产标识校验失败。')
    return props


def asset_key(kind, digest):
    return hashlib.sha256(f'{kind}:{digest}'.encode()).hexdigest()


class CloudBackup:
    def __init__(self, data, vault, drive, account):
        self.data, self.vault, self.drive, self.account = Path(data), vault, drive, account
        self.queue = Queue(data)

    def publish(self, asset):
        if not asset.path:
            raise CloudError('缺少本地原始 ZIP。')
        self.queue.enroll(self.account, asset)
        task = self.queue.status(self.account, asset.key)
        self.record(asset, status='uploading', error='')
        try:
            props = asset.properties(self.drive.namespace)
            local = Path(asset.path)
            check_directories(local.parent)
            before = file_stat(local)
            if not before or before.st_size != asset.size:
                raise CloudError('本地资产已丢失或变化。')
            if asset.kind == 'save':
                bundle = validate_bundle(local, cancel=self.drive.cancelled)
                if bundle['id'] != asset.id or bundle['appid'] != asset.appid:
                    raise CloudError('存档 ZIP 与本地备份记录不符。')
            size, sha, md5 = hashes(local, self.drive.cancelled)
            if (size, sha) != (asset.size, asset.sha):
                raise CloudError('本地文件大小或 SHA-256 与登记不符。')
            parent = self.drive.folder(self.drive.root(), asset.kind, KINDS[asset.kind])
            if asset.kind in ('resource', 'save'):
                game = str(asset.appid) if asset.appid else 'local-' + (asset.game_id or asset.id)
                title = asset.title[:90].strip()
                parent = self.drive.folder(parent, asset.kind + ':' + game, f'{game}_{title}' if title else game)

            file_id = task['file_id']
            row = self.drive.file(file_id) if file_id else None
            if row and row.get('trashed'):
                row, file_id = None, ''
            if not row:
                found = list(self.drive.list_files(self.drive.property_query('asset', asset.key) + ' and '
                                                   + self.drive.property_query('scope', self.drive.namespace)))
                if len(found) > 1:
                    raise CloudError('发现重复的云端资产标识，请检查云端副本。')
                if found:
                    row = found[0]
            if row:
                # Reassociation never moves or duplicates a previously archived object.
                stored = parse_properties(row, self.drive.namespace)
                if row.get('parents'):
                    parent = row['parents'][0]
                verify_remote(row, stored, parent, md5)
                file_id = row['id']
            else:
                if not file_id or task['status'] in ('missing', 'done'):
                    file_id = self.drive.reserve_id()
                self.record(asset, file_id=file_id, parent=parent)
                session_key = 'upload:' + hashlib.sha256(f'{self.account}:{file_id}'.encode()).hexdigest()
                def persist(url):
                    self.vault.update(session_key, url)

                mime = 'application/x-sqlite3' if asset.kind == 'database' else 'application/zip'
                metadata = {'name': asset.name, 'mimeType': mime, 'parents': [parent], 'appProperties': props}
                for attempt in range(2):
                    session = self.vault.load().get(session_key)
                    try:
                        row = self.drive.upload(local, metadata, file_id, session, persist,
                                                lambda offset: self.record(asset, progress=offset))
                        break
                    except RetryUpload:
                        if attempt:
                            raise
                        check_cancel(self.drive.cancelled)
                if row.get('id') != file_id:
                    raise CloudError('上传返回的云端文件 ID 与预留 ID 不符。')
                verify_remote(row, props, parent, md5)
                persist(None)
            after = file_stat(local)
            if after is None or (after.st_size, after.st_mtime_ns, after.st_ino) != (
                    before.st_size, before.st_mtime_ns, before.st_ino):
                raise CloudError('上传期间本地资产发生变化，本次任务未标为成功。')
            self.record(asset, status='done', file_id=file_id, parent=parent, progress=asset.size)
            return row
        except CloudCancelled:
            self.record(asset, status='queued')
            raise
        except CloudAuthRequired:
            self.record(asset, status='queued')
            raise
        except (CloudError, ManagerError, OSError) as exc:
            message = str(exc) if isinstance(exc, CloudError) else '无法验证或读取本地资产。'
            self.record(asset, status='failed', error=message)
            raise CloudError(message) from None

    def record(self, asset, **changes):
        self.queue.status(self.account, asset.key, **changes)

    def list_assets(self):
        items = []
        for row in self.drive.list_files(self.drive.property_query('scope', self.drive.namespace)):
            try:
                parse_properties(row, self.drive.namespace)
            except CloudError:
                continue
            items.append(row)
        return items

    def fetch(self, file_id, directory, *, progress=None):
        row = self.drive.file(file_id)
        if not row or row.get('trashed'):
            raise CloudError('云端文件已缺失。')
        props = parse_properties(row, self.drive.namespace)
        try:
            name = relative_path(row['name'])
        except (KeyError, ManagerError):
            raise CloudError('云端文件名无效。') from None
        suffix = '.sqlite3' if props['type'] == 'database' else '.zip'
        if len(name.parts) != 1 or name.suffix.lower() != suffix:
            raise CloudError('云端文件类型与扩展名不一致。')
        path = Path(directory) / name
        if progress is None:
            self.drive.download(file_id, path, props)
        else:
            self.drive.download(file_id, path, props, progress)
        return path, props


def open_drive(vault, *, cancelled=lambda: False, namespace='production', deadline=None, persist=True):
    from google.auth.exceptions import RefreshError, TransportError
    from google.auth.transport.requests import AuthorizedSession, Request

    credentials = credentials_for(vault)

    class BoundedRequest(Request):
        def __call__(self, url, method='GET', body=None, headers=None, timeout=12, **kwargs):
            if deadline is not None:
                check_cancel(cancelled)
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise RefreshTimeout('Google Drive 检查已超时。')
                timeout = min(timeout or 12, remaining, 6)
            return super().__call__(url, method, body, headers, timeout=min(timeout or 12, 12), **kwargs)

    request = BoundedRequest()
    if not credentials.valid:
        try:
            credentials.refresh(request)
            if persist:
                vault.update('authorization', json.loads(credentials.to_json()))
        except RefreshError:
            raise CloudAuthRequired('Google Drive 需要重新授权。外部测试应用的刷新凭证可能在七天后到期。') from None
        except TransportError:
            raise CloudError('无法连接 Google 授权服务。') from None
    class PersistentSession(AuthorizedSession):
        def request(self, *args, **kwargs):
            token = credentials.token
            try:
                return super().request(*args, **kwargs)
            except RefreshError:
                raise CloudAuthRequired('Google Drive 需要重新授权。外部测试应用的刷新凭证可能在七天后到期。') from None
            finally:
                if persist and credentials.token and credentials.token != token:
                    vault.update('authorization', json.loads(credentials.to_json()))

    session = PersistentSession(credentials, auth_request=request, max_refresh_attempts=1, refresh_timeout=12)
    return Drive(session, cancelled=cancelled, namespace=namespace, deadline=deadline)


def import_download(manager, path, props):
    """Publish a verified download locally without installing or restoring it."""
    from .steam_metadata import SteamGame

    appid = int(props['appid'])
    kind = props['type']
    origin_game = props.get('game', '')
    game_id = None
    if appid:
        identity = manager.db.execute('SELECT game_id FROM game_steam WHERE appid=?', (appid,)).fetchone()
        game_id = identity[0] if identity else None
    elif re.fullmatch('[a-f0-9]{32}', origin_game):
        row = manager.db.execute(
            'SELECT id FROM game WHERE id=? AND id NOT IN (SELECT game_id FROM game_steam)', (origin_game,)
        ).fetchone()
        game_id = row[0] if row else None

    def new_game(title):
        if not appid and re.fullmatch('[a-f0-9]{32}', origin_game):
            now = datetime.now(timezone.utc).isoformat()
            target = manager._unused_game_name(title)
            with manager.db:
                changed = manager.db.execute('INSERT OR IGNORE INTO game VALUES (?,?,?,?)',
                                             (origin_game, target, now, now)).rowcount
            if changed:
                return origin_game
        with manager.db:
            return manager._assignment(None, title)
    if kind == 'resource':
        prior = manager.db.execute("SELECT id FROM package WHERE kind='resource' AND archive_digest=?",
                                   (props['sha256'],)).fetchone()
        if prior:
            receipt = manager.archives.receipt(prior[0])
            if receipt is None:
                manager.attach_archive(prior[0], path)
                return '已补回本地原始资源 ZIP', []
            if not manager.archives.available(receipt):
                item = {'root': str(manager.data), 'relative': receipt['path'],
                        'digest': props['sha256'], 'size': int(props['size'])}
                with manager.transactions.operation():
                    manager.transactions.publish_new(item, path)
                    with manager.db:
                        manager.transactions.mark_committed()
                return '已补回本地原始资源 ZIP', []
            return '本地已经保管此资源 ZIP', []
        created_local = game_id is None and not appid and re.fullmatch('[a-f0-9]{32}', origin_game)
        if created_local:
            game_id = new_game(path.stem)
        try:
            result = manager.import_resource(path, game_id=game_id, unique_local=True)
            if appid and not game_id:
                manager.link_steam(result.game_id,
                                   SteamGame(appid, en_name=path.stem, source='steamX Drive 备份'))
        except (ManagerError, OSError):
            if created_local:
                manager.delete_game(game_id)
            raise
        return '资源 ZIP 已入库', []
    if kind == 'save':
        if not manager.saves.root():
            raise CloudError('请先在设置中选定独立的存档备份目录。')
        bundle = validate_bundle(path)
        if bundle['appid'] != appid or bundle['id'] != props['id']:
            raise CloudError('下载的存档 ZIP 与备份身份不符。')
        if not game_id:
            title = bundle.get('name')
            if not isinstance(title, str) or not title.strip():
                title = f'Steam {appid}' if appid else '云端存档'
            game_id = new_game(title[:150])
            if appid:
                manager.link_steam(game_id, SteamGame(appid, en_name=title[:150], source='steamX Drive 备份'))
        manager.saves.import_history(game_id, path, bundle, props['sha256'], int(props['size']))
        return '存档 ZIP 已加入历史备份，可在存档管理中选择恢复', []
    raise CloudError('请将此类型的云端资产另存为文件。')

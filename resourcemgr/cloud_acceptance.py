"""Run the real Drive round trip with synthetic assets in an isolated workspace."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4
from zipfile import ZIP_STORED, ZipFile

from .cloud_auth import CloudError, CredentialVault
from .cloud_backup import CloudBackup, import_download, inventory, open_drive
from .google_drive import CHUNK, hashes
from .save_backup import SaveConflict
from .save_paths import SavePath, safe_directory
from .service import Manager
from .steam_process import STOPPED


def verify_drive_fixture(directory):
    work = safe_directory(directory)
    vault = CredentialVault(work)
    report = work / 'drive-fixture-result.json'
    try:
        counts = verify(work, vault)
    except CloudError as exc:
        report.write_text(json.dumps({'status': 'failed', 'reason': str(exc)}, ensure_ascii=False), encoding='utf-8')
        return 2
    except Exception as exc:
        report.write_text(json.dumps({'status': 'failed', 'type': type(exc).__name__}), encoding='utf-8')
        return 2
    report.write_text(json.dumps({'status': 'pass', **counts}), encoding='utf-8')
    return 0


def verify(work, vault):
    namespace = 'stage010-fixture-' + uuid4().hex[:10]
    drive = open_drive(vault, namespace=namespace)
    with drive.session, TemporaryDirectory(prefix='drive-fixture-', dir=work) as temporary:
        directory = Path(temporary)
        original = directory / 'Example-Resource.zip'
        with ZipFile(original, 'w', ZIP_STORED) as zipped:
            zipped.writestr('example.lua', b'-- replaceable fixture')
            zipped.writestr('payload.bin', b'x' * (CHUNK + 531))
        manager = Manager(directory / 'source')
        expected = {}
        try:
            game = manager.import_resource(original, game_name='Drive test fixture').game_id
            manager.saves.set_root(str(directory / 'source-backups'))
            for index in range(2):
                root = directory / f'saves-{index}'
                root.mkdir()
                slot = root / 'slot.fixture'
                slot.write_bytes(bytes([index]) * 500)
                expected[slot] = (slot.read_bytes(), slot.stat().st_mtime_ns)
                manager.saves.add_path(game, SavePath(str(root), 'directory'))
            result = manager.saves.backup(game, lambda _: STOPPED)
            if result.status != 'done':
                raise CloudError('合成存档备份失败。')
            assets = list(inventory(manager.data, ('save', 'resource')))
        finally:
            manager.close()
        service = CloudBackup(directory / 'source', vault, drive, 'synthetic-only')
        uploaded = {asset.kind + asset.id: service.publish(asset)['id'] for asset in assets}
        for asset in assets:
            if service.publish(asset)['id'] != uploaded[asset.kind + asset.id]:
                raise CloudError('重复上传产生了第二份云端资产。')
        reader = Manager(directory / 'reinstalled')
        try:
            reader.saves.set_root(str(directory / 'recovered-backups'))
            recovered = CloudBackup(reader.data, vault, drive, 'fresh-database')
            rows = recovered.list_assets()
            if len(rows) != 3:
                raise CloudError('空库重新发现云端资产数量异常。')
            sizes = []
            for row in rows:
                with TemporaryDirectory(dir=directory) as downloaded:
                    local, props = recovered.fetch(row['id'], downloaded)
                    size, sha, _ = hashes(local)
                    if (size, sha) != (int(props['size']), props['sha256']):
                        raise CloudError('下载 ZIP 与原始摘要不同。')
                    sizes.append(size)
                    import_download(reader, local, props)
            game_id = reader.db.execute('SELECT game_id FROM save_backup LIMIT 1').fetchone()[0]
            keys = [row['id'] for row in reader.saves.backups(game_id)]
            try:
                reader.saves.restore(game_id, keys, lambda _: STOPPED)
            except SaveConflict:
                if any((path.read_bytes(), path.stat().st_mtime_ns) != value for path, value in expected.items()):
                    raise CloudError('恢复拒绝后合成进度发生变化。')
            else:
                raise CloudError('未阻止覆盖已有合成进度。')
            for path in expected:
                path.unlink()
            restored = reader.saves.restore(game_id, keys, lambda _: STOPPED)
            if restored != 2 or any(path.read_bytes() != value[0] for path, value in expected.items()):
                raise CloudError('恢复结果与原始合成存档不同。')
            return {'uploads': len(rows), 'download_bytes': sum(sizes), 'restored_files': restored,
                    'existing_save_protected': True, 'chunked_upload': max(sizes) > CHUNK}
        finally:
            reader.close()

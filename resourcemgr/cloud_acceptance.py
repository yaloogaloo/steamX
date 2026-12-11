"""Run the real Drive round trip with synthetic assets in an isolated workspace."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4
from zipfile import ZIP_STORED, ZipFile

from .cloud_auth import CloudError, CredentialVault
from .cloud_backup import CloudBackup, import_download, inventory, open_drive
from .google_drive import CHUNK, check_cancel, hashes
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


def verify(work, vault, *, cancelled=lambda: False, progress=lambda _: None):
    namespace = 'stage010-fixture-' + uuid4().hex[:10]
    check_cancel(cancelled)
    drive = open_drive(vault, namespace=namespace, cancelled=cancelled)
    with drive.session, TemporaryDirectory(prefix='gd-', dir=work) as temporary:
        before_quota = drive.quota()
        directory = Path(temporary)
        progress('正在生成合成资源 ZIP 和两份合成存档 ZIP…')
        original = directory / 'Example-Resource.zip'
        with ZipFile(original, 'w', ZIP_STORED) as zipped:
            zipped.writestr('example.lua', b'-- replaceable fixture')
            zipped.writestr('payload.bin', b'x' * (CHUNK + 531))
        manager = Manager(directory / 'src')
        expected = {}
        try:
            game = manager.import_resource(original, game_name='Drive test fixture').game_id
            manager.saves.set_root(str(directory / 'b'))
            for index in range(2):
                root = directory / f's{index}'
                root.mkdir()
                slot = root / 'slot.fixture'
                slot.write_bytes(bytes([index]) * 500)
                expected[slot] = (slot.read_bytes(), slot.stat().st_mtime_ns)
                manager.saves.add_path(game, SavePath(str(root), 'directory'))
            result = manager.saves.backup(game, lambda _: STOPPED, cancel=cancelled)
            if result.status != 'done':
                raise CloudError('合成存档备份失败。')
            assets = list(inventory(manager.data, ('save', 'resource')))
        finally:
            manager.close()
        service = CloudBackup(directory / 'src', vault, drive, 'synthetic-only')
        uploaded = {}
        for index, asset in enumerate(assets, 1):
            check_cancel(cancelled)
            progress(f'正在上传并核验合成 ZIP {index}/{len(assets)}…')
            uploaded[service.publish(asset)['id']] = asset
        if len(uploaded) != len(assets):
            raise CloudError('测试 ZIP 与云端文件不是一一对应。')
        after_quota = drive.quota()
        progress('正在检查重复上传去重…')
        for asset in assets:
            check_cancel(cancelled)
            if uploaded.get(service.publish(asset)['id']) != asset:
                raise CloudError('重复上传产生了第二份云端资产。')
        reader = Manager(directory / 'dst')
        try:
            reader.saves.set_root(str(directory / 'r'))
            recovered = CloudBackup(reader.data, vault, drive, 'fresh-database')
            rows = recovered.list_assets()
            if len(rows) != len(assets) or {row['id'] for row in rows} != uploaded.keys():
                raise CloudError('空库重新发现云端资产数量异常。')
            sizes = []
            for index, row in enumerate(rows, 1):
                check_cancel(cancelled)
                progress(f'正在下载合成 ZIP {index}/{len(rows)} 并比对原始 SHA-256…')
                with TemporaryDirectory(dir=directory) as downloaded:
                    local, props = recovered.fetch(row['id'], downloaded)
                    size, sha, _ = hashes(local, cancelled)
                    asset = uploaded[row['id']]
                    if (size, sha) != (asset.size, asset.sha):
                        raise CloudError('下载 ZIP 与原始摘要不同。')
                    sizes.append(size)
                    import_download(reader, local, props)
            check_cancel(cancelled)
            progress('正在用合成存档验证恢复与防覆盖…')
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
                    'existing_save_protected': True, 'chunked_upload': max(sizes) > CHUNK,
                    'quota_before_bytes': before_quota, 'quota_after_bytes': after_quota}
        finally:
            reader.close()

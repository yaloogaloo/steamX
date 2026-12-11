"""Bounded, read-only Drive metadata refresh and queue presentation reconciliation."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from time import monotonic

from .cloud_auth import CloudAuthRequired, CloudCancelled, CloudError
from .cloud_backup import KINDS, open_drive, parse_properties
from .google_drive import FOLDER, RefreshTimeout, _literal


REFRESH_SECONDS = 35
CACHE_SECONDS = 120


@dataclass
class RemoteInventory:
    rows: list
    rejected_ids: set
    rejected_keys: set
    checked_receipts: set | None = None


@dataclass
class RefreshResult:
    quota: dict | None = None
    quota_at: datetime | None = None
    inventory: RemoteInventory | None = None
    quota_error: CloudError | None = None
    inventory_error: CloudError | None = None

    def status(self):
        errors = (self.quota_error, self.inventory_error)
        if any(isinstance(error, CloudAuthRequired) for error in errors):
            return 'Google Drive 授权已失效，可重新连接。'
        if any(isinstance(error, CloudCancelled) for error in errors):
            return '云端检查已取消。'
        if self.quota is not None and self.inventory is not None:
            if self.inventory.rejected_ids:
                return f'云端检查部分成功 · {len(self.inventory.rejected_ids)} 项云端资产核验失败。'
            return '云端检查完成。'
        if self.quota is not None:
            state = '超时' if isinstance(self.inventory_error, RefreshTimeout) else '失败'
            return f'云端检查部分成功 · 容量已更新，资产检查{state}，可重新检查。'
        if self.inventory is not None:
            state = '超时' if isinstance(self.quota_error, RefreshTimeout) else '失败'
            return f'云端检查部分成功 · 资产已更新，容量查询{state}，可重新检查。'
        if any(isinstance(error, RefreshTimeout) for error in errors):
            return '云端检查已超时，可重新检查。'
        return '云端检查失败，可重新检查。'


def discover(drive, root):
    """Accept only scoped assets stored in the marked root's expected folders."""
    folders = f'mimeType = {_literal(FOLDER)}'
    marker = f'steamx:{drive.namespace}:'
    category = {}
    for folder in drive.list_files(f'{_literal(root)} in parents and {folders}'):
        tag = (folder.get('appProperties') or {}).get('folder') or ''
        kind = tag[len(marker):] if isinstance(tag, str) and tag.startswith(marker) else ''
        if kind in KINDS and folder.get('id') and root in folder.get('parents', ()):
            if kind in category:
                raise CloudError('steamX 云端资产分类目录标记重复。')
            category[kind] = folder['id']

    parents = {value: kind for kind, value in category.items() if kind in ('core', 'database')}
    game_roots = {value: kind for kind, value in category.items() if kind in ('resource', 'save')}
    if game_roots:
        expression = ' or '.join(f'{_literal(parent)} in parents' for parent in game_roots)
        for folder in drive.list_files(f'({expression}) and {folders}'):
            tag = (folder.get('appProperties') or {}).get('folder', '')
            for parent in folder.get('parents', ()):
                kind = game_roots.get(parent)
                if kind and isinstance(tag, str) and tag.startswith(f'{marker}{kind}:') and folder.get('id'):
                    parents[folder['id']] = kind

    rows, rejected_ids, rejected_keys = {}, set(), set()
    for row in drive.list_files(drive.property_query('scope', drive.namespace)):
        incoming = row.get('appProperties')
        if not isinstance(incoming, dict) or incoming.get('scope') != drive.namespace:
            continue
        file_id = row.get('id')
        try:
            props = parse_properties(row, drive.namespace)
            if not any(parents.get(parent) == props['type'] for parent in row.get('parents', ())):
                raise CloudError('云端资产位于预期目录之外。')
        except (CloudError, TypeError, AttributeError):
            if isinstance(file_id, str):
                rejected_ids.add(file_id)
            key = incoming.get('asset')
            if isinstance(key, str):
                rejected_keys.add(key)
        else:
            if isinstance(file_id, str):
                rows[file_id] = row
    return RemoteInventory(list(rows.values()), rejected_ids, rejected_keys)


def read_refresh(vault, root, *, cancelled, deadline):
    result = RefreshResult()
    try:
        drive = open_drive(vault, cancelled=cancelled, deadline=deadline, persist=False)
    except CloudError as err:
        return RefreshResult(quota_error=err, inventory_error=err)
    with drive.session:
        try:
            drive.deadline = min(deadline, monotonic() + 9)
            result.quota = drive.quota()
            result.quota_at = datetime.now().astimezone()
        except CloudError as err:
            result.quota_error = err
        except Exception:
            result.quota_error = CloudError('Google Drive 容量数据读取失败。')
        if isinstance(result.quota_error, (CloudAuthRequired, CloudCancelled)):
            result.inventory_error = result.quota_error
        else:
            try:
                drive.deadline = deadline
                result.inventory = discover(drive, root)
            except CloudError as err:
                result.inventory_error = err
            except Exception:
                result.inventory_error = CloudError('Google Drive 资产数据读取失败。')
    return result


def reconcile(queue, remote, *, transferring):
    """Project receipts from a complete snapshot without writing upload records."""
    by_id, by_key = {}, defaultdict(list)
    for row in remote.rows:
        by_id[row['id']] = row
        by_key[row['appProperties']['asset']].append(row)
    result = []
    for entry in queue:
        row = dict(entry)
        if row['status'] == 'uploading' or transferring and row['status'] == 'queued':
            result.append(row)
            continue
        file_id, key = row['file_id'], row['asset_key']
        copies = by_key.get(key, ())
        stored = next((copy for copy in copies if copy['id'] == file_id), None)
        chosen = stored if stored and (row['status'] == 'done' or stored.get('sha256Checksum')) else None
        if chosen is None and len(copies) == 1 and copies[0].get('sha256Checksum'):
            chosen = copies[0]
        if chosen:
            row.update(status='done', file_id=chosen['id'], progress=int(chosen['size']), error='')
        elif file_id in by_id or file_id in remote.rejected_ids or key in remote.rejected_keys or copies:
            row.update(status='failed', error='云端文件 ID、大小、摘要或目录核验失败，或存在多个副本。')
        elif (row['status'] == 'done' and file_id and
              (remote.checked_receipts is None or (key, file_id) in remote.checked_receipts)):
            row.update(status='missing', error='本次完整查询未找到登记的云端资产。')
        result.append(row)
    return result

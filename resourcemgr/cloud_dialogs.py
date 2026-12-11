"""Settings and per-asset actions backed by one independent cloud worker."""

from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic

from PySide6.QtCore import QObject, QTimer, QUrl, Signal, Qt
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QFileDialog, QMenu

from .cloud_auth import CloudAuthRequired, CloudCancelled, CloudError, CredentialVault, authorize
from .cloud_backup import Asset, CloudBackup, KINDS, Queue, database_snapshot, import_download, inventory, open_drive
from .cloud_page import ASSET_STATES, ASSET_TYPES, TASK_STATES, CloudPage, latest_upload, merge_assets
from .cloud_refresh import CACHE_SECONDS, REFRESH_SECONDS, RefreshResult, read_refresh, reconcile
from .dialogs import confirm, show_details
from .filesystem import ManagerError, check_directories, file_stat
from .product_widgets import readable_size


NAMES = {'resource': '原始游戏资源包', 'save': '游戏存档备份', 'core': '原始核心组件包', 'database': '数据库快照'}
STATES = {'queued': '等待上传', 'uploading': '正在上传', 'done': '已上传', 'failed': '上传失败',
          'unavailable': '缺少原始 ZIP', 'missing': '云端文件缺失', 'new': '未上传'}
TRANSFERS = ('upload', 'transfer')
CHECKING = '正在检查云端资产…'


class CloudUi(QObject):
    authorization_browser = Signal(str, object)
    progress = Signal(str)
    download_progress = Signal(str, object)

    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.data = window.data_directory
        self.vault = CredentialVault(self.data)
        self.queue = Queue(self.data)
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix='steamx-drive')
        self.metadata_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix='steamx-drive-check')
        self.refresh_job = None
        self.refresh_epoch = 0
        self.refresh_pending = False
        self.refresh_overdue = False
        self.last_refresh = None
        self.remote_inventory = None
        self.quota = self.quota_at = None
        self.account_name = ''
        self.refresh_needs_auth = False
        self.future = None
        self.abort = Event()
        self.authorizing = False
        self.resume_paused = False
        self.connected = None
        self.prefs = None
        self.root_id = ''
        self.local, self.remote = [], []
        self.downloads = {}
        self.loaded = False
        self.operation = ""
        self.paused_uploads = set()
        self.has_client = False
        self.active_download = None
        self.authorization_browser.connect(self.launch_authorization_browser, Qt.ConnectionType.QueuedConnection)
        self.progress.connect(self.show_progress, Qt.ConnectionType.QueuedConnection)
        self.download_progress.connect(self.track_download, Qt.ConnectionType.QueuedConnection)
        self.poller = QTimer(self, interval=250)
        self.poller.timeout.connect(self.poll)
        self.refresh_poller = QTimer(self, interval=200)
        self.refresh_poller.timeout.connect(self.poll_refresh)
        self.automatic = QTimer(self, interval=20_000)
        self.automatic.timeout.connect(self.tick)

    def settings(self, layout):
        self.view = CloudPage(self)
        layout.addWidget(self.view)
        self.feedback = self.view.feedback
        self.connect_button = self.view.connect_button
        self.pause_button = self.view.cancel_auth
        self.verify_button = self.view.verify_button
        self.verification = self.view.verification
        self.checkboxes = self.view.checkboxes
        self.update_buttons()

    def start(self):
        try:
            incoming = self.vault.load()
            self.prefs = self.queue.prefs()
        except (CloudError, OSError) as exc:
            self.feedback.setText(str(exc))
            return
        self.apply_prefs()
        self.has_client = bool(incoming.get('client'))
        if incoming.get('authorization'):
            self.run('正在恢复 Google Drive 连接…', self.resume_connection, self.connected_to)
        else:
            self.refresh_local()
        self.automatic.start()

    def apply_prefs(self):
        for key, widget in self.checkboxes.items():
            previous = widget.blockSignals(True)
            widget.setChecked(self.prefs[key])
            widget.blockSignals(previous)
        self.update_buttons()

    def preference(self, key, enabled):
        if self.prefs is None:
            return
        self.prefs = self.queue.prefs({key: enabled})
        if enabled and key == 'automatic':
            self.resume_paused = False
            self.tick()
        self.update_buttons()

    def run(self, message, work, completed=None, *, operation=""):
        if self.future or not self.window.ready or self.window.save_ui.relocating or self.window.save_ui.restarting:
            return False
        if operation in TRANSFERS and self.refresh_needs_auth:
            return False
        self.abort.clear()
        if message:
            self.feedback.setText(message)
        self.operation = operation
        self.future = self.worker.submit(work), completed, message
        self.poller.start()
        self.update_buttons()
        return True

    def poll(self):
        future, callback, message = self.future
        if not future.done():
            if self.operation in TRANSFERS:
                self.render_views()
            return
        self.future = None
        operation, self.operation = self.operation, ""
        download, self.active_download = self.active_download, None
        authorizing, self.authorizing = self.authorizing, False
        self.poller.stop()
        refresh_after_upload = False
        try:
            result = future.result()
            refresh_after_upload = operation == 'upload' and bool(result)
            if callback:
                callback(result)
            if isinstance(result, str) and result:
                self.feedback.setText(result)
                if not hasattr(self.window, "page_messages"):
                    self.window.record_feedback(result)
            elif message and self.feedback.text() == message:
                self.feedback.clear()
        except Exception as exc:
            if isinstance(exc, CloudAuthRequired):
                self.invalidate_refresh()
                self.connected = None
                self.root_id = ''
                self.view.connection('需要重新授权')
            elif authorizing:
                self.view.connection('未连接')
            elif not self.connected and message == '正在恢复 Google Drive 连接…':
                self.view.connection('暂时不可用')
                self.connect_button.setText('重新连接 Google Drive')
            if authorizing or isinstance(exc, CloudAuthRequired):
                self.connect_button.setText('重新连接 Google Drive')
            reason = str(exc) if isinstance(exc, CloudError) else '云端任务失败，请检查连接或本地文件权限。'
            if download:
                self.finish_download(download, "cancelled" if isinstance(exc, CloudCancelled) else "failed", reason)
            refresh_after_upload = operation == 'upload' and bool(self.connected)
            self.feedback.setText(reason)
            if not hasattr(self.window, "page_messages"):
                self.window.record_feedback(reason)
        self.update_buttons()
        if refresh_after_upload:
            self.invalidate_refresh()
            self.request_refresh()
        if operation in TRANSFERS or not self.loaded and message == '正在恢复 Google Drive 连接…':
            self.refresh_local()

    def open_browser(self, url):
        if not QDesktopServices.openUrl(QUrl(url)):
            self.feedback.setText('无法打开默认浏览器。')

    def launch_authorization_browser(self, url, result):
        if result.set_running_or_notify_cancel():
            if self.abort.is_set():
                result.set_result(False)
                return
            self.feedback.setText('本机监听已就绪，请在 Windows 默认浏览器完成授权。')
            result.set_result(QDesktopServices.openUrl(QUrl(url)))

    def request_authorization_browser(self, url):
        result = Future()
        self.authorization_browser.emit(url, result)
        try:
            return result.result(timeout=5)
        except TimeoutError:
            result.cancel()
            return False

    def show_progress(self, text):
        if self.future and not self.abort.is_set():
            self.feedback.setText(text)

    def open_folder(self, file_id, *, file=False):
        if file_id:
            base = 'https://drive.google.com/open?id=' if file else 'https://drive.google.com/drive/folders/'
            self.open_browser(base + QUrl.toPercentEncoding(file_id).data().decode('ascii'))

    def choose_client(self, *, connect_after=False):
        path, _ = QFileDialog.getOpenFileName(self.window, '导入 Google OAuth 桌面客户端', '', 'JSON (*.json)')
        if not path:
            return

        def imported(prefs):
            self.invalidate_refresh()
            self.connected = None
            self.root_id = ''
            self.remote = []
            self.downloads.clear()
            self.has_client = True
            self.prefs = prefs
            self.connect_button.setText('连接 Google Drive')
            self.view.connection('未连接')
            self.feedback.setText('授权凭证已保存，可以连接 Google Drive。')
            self.apply_prefs()
            if connect_after:
                self.connect_account()

        self.run('正在核验 OAuth 桌面客户端…', lambda: self.import_client(path), imported)

    def import_client(self, path):
        self.vault.set_client(path)
        self.queue.prefs({'automatic': False})
        self.queue.account('')
        return self.queue.prefs()

    def connect_account(self):
        if not self.has_client:
            self.choose_client(connect_after=True)
            return
        if self.view.connection_state.text() == '暂时不可用':
            self.run('正在恢复 Google Drive 连接…', self.resume_connection, self.connected_to)
            return
        def connect():
            authorize(self.vault, self.request_authorization_browser, self.abort.is_set,
                      callback_received=lambda: self.progress.emit('已收到授权响应，正在换取和安全保存凭证…'))
            self.progress.emit('授权凭证已安全保存，正在确认 Google Drive 连接…')
            return self.resume_connection()

        if self.run('正在启动 steamX 本机授权监听…', connect, self.connected_to):
            self.invalidate_refresh()
            self.authorizing = True
            self.connected = None
            self.root_id = ''
            self.view.connection('正在授权')
            self.update_buttons()

    def resume_connection(self):
        drive = open_drive(self.vault, cancelled=self.abort.is_set)
        with drive.session:
            about = drive.about()
            owner = about.get('user', {})
            permission = owner.get('permissionId')
            if not permission:
                raise CloudError('无法确认 Google Drive 账户范围。')
            client_id = self.vault.load()['client']['installed']['client_id']
            account = sha256(f'{client_id}:{permission}'.encode()).hexdigest()
            previous = self.queue.account()
            root = drive.root()
            if previous != account:
                self.queue.prefs({'automatic': False})
            self.queue.account(account)
            self.queue.reset(account)
            for asset in inventory(self.data, ('resource', 'save', 'core')):
                self.queue.enroll(account, asset, active=False)
            return root, about, account

    def connected_to(self, result):
        self.invalidate_refresh()
        self.root_id, about, account = result
        if self.connected != account:
            self.remote = []
            self.remote_inventory = None
            self.downloads.clear()
            self.paused_uploads.clear()
        self.connected = account
        owner = about.get('user', {})
        self.quota = about.get('storageQuota')
        self.quota_at = None
        self.account_name = owner.get('emailAddress') or owner.get('displayName') or ''
        self.refresh_needs_auth = False
        self.view.connection('已连接', self.account_name, self.quota)
        self.feedback.clear()
        self.connect_button.setText('重新连接 Google Drive')
        self.prefs = self.queue.prefs()
        self.apply_prefs()
        self.request_refresh()
        self.refresh_local(resume=True)

    def disconnect_account(self):
        if not confirm(self.window, '解除 Google Drive 关联', '将清除本机授权。云端文件保留。', '解除关联'):
            return

        def disconnect():
            self.vault.disconnect()
            self.queue.prefs({'automatic': False})
            self.queue.account('')
            return 'Google Drive 关联已解除'

        def finished(_):
            self.invalidate_refresh()
            self.connected = None
            self.root_id = ''
            self.prefs = self.queue.prefs()
            self.view.connection('未连接')
            self.feedback.setText('仅本机解除关联，云端备份仍保留。')
            self.connect_button.setText('连接 Google Drive')
            self.apply_prefs()

        self.run('正在解除关联…', disconnect, finished)

    def pause(self):
        self.paused_uploads.update(row["asset_key"] for row in self.current_rows() if row["status"] == "uploading")
        self.abort.set()
        if self.authorizing:
            self.feedback.setText('正在取消授权…')
            return
        self.resume_paused = True
        self.feedback.setText('正在暂停云端任务…')

    def enabled(self):
        return tuple(kind for kind in KINDS if self.prefs and self.prefs[kind])

    def tick(self):
        if self.connected and self.prefs and self.prefs['automatic'] and not self.resume_paused and not self.refresh_needs_auth:
            self.run('', lambda: self.sync(self.enabled(), automatic=True), operation='upload')

    def resume(self):
        if any(row['status'] == 'queued' for row in self.current_rows()):
            self.run('正在续传上次未完成的资产…', lambda: self.sync(self.enabled(), automatic=True, queued_only=True),
                     operation='upload')

    def backup_now(self):
        if self.prefs['database'] and not confirm(
                self.window, '备份数据库快照', '快照包含游戏库、资源信息和已配置的本地路径。', '备份数据库'):
            return
        self.resume_paused = False
        self.paused_uploads.clear()
        self.run('正在准备增量备份…', lambda: self.sync(self.enabled()), operation='upload')

    def verify_connection(self):
        if not confirm(self.window, '验证 Google Drive',
                       '将新建独立的 Drive 测试文件夹，上传三份合成 ZIP，下载并核对 SHA-256。'
                       '测试文件将留在该文件夹内，正式备份和真实存档不会用于测试。', '开始合成 ZIP 验收'):
            return
        from .cloud_acceptance import verify

        def check():
            with TemporaryDirectory(prefix='sx-verify-') as temporary:
                result = verify(Path(temporary), self.vault, cancelled=self.abort.is_set, progress=self.progress.emit)
            return (f"Google Drive 验收通过 · {result['uploads']} 份合成 ZIP 上传及下载 SHA-256 一致"
                    f" · 恢复 {result['restored_files']} 个合成存档")

        self.run('正在准备独立的 Google Drive 验收…', check, self.verification.setText)

    def cloud(self):
        return CloudBackup(self.data, self.vault, open_drive(self.vault, cancelled=self.abort.is_set), self.connected)

    def sync(self, enabled, *, automatic=False, selection=None, queued_only=False, failed_only=False):
        previous = self.current_rows()
        statuses = {row['asset_key']: row['status'] for row in previous}
        assets = [asset for asset in inventory(self.data, enabled)
                  if not queued_only or statuses.get(asset.key) == 'queued']
        if 'database' in enabled and not automatic and selection is None and not failed_only:
            assets.append(database_snapshot(self.data))
        elif 'database' in enabled:
            assets.extend(Asset(**payload) for row in previous
                          if (failed_only or selection or row['status'] == 'queued') and
                          (payload := json.loads(row['payload']))['kind'] == 'database')
        assets = [asset for asset in assets if (not selection or asset.id == selection) and
                  (not failed_only or statuses.get(asset.key) == 'failed')]
        for asset in assets:
            self.queue.enroll(self.connected, asset)
        if automatic:
            assets = [asset for asset in assets if asset.path and statuses.get(asset.key) not in ('done', 'failed', 'missing')]
            if not assets:
                return ''
        completed = failed = missing = skipped = 0
        cloud = self.cloud()
        with cloud.drive.session:
            for asset in assets:
                if self.abort.is_set():
                    raise CloudCancelled(f'已暂停。已完成 {completed} 项。')
                row = self.queue.status(cloud.account, asset.key)
                if not asset.path:
                    missing += 1
                    continue
                try:
                    if row['status'] == 'done' and not selection:
                        known = cloud.drive.file(row['file_id'])
                        if known and not known.get('trashed'):
                            skipped += 1
                            continue
                        self.queue.status(cloud.account, asset.key, status='missing')
                    cloud.publish(asset)
                    completed += 1
                except (CloudAuthRequired, CloudCancelled):
                    raise
                except CloudError:
                    failed += 1
        if automatic and not (completed or failed):
            return ''
        return f'云端备份 · 完成 {completed} · 已保管 {skipped} · 失败 {failed} · 缺少原始 ZIP {missing}'

    def current_rows(self):
        return self.queue.rows(self.connected) if self.connected else []

    def displayed_rows(self):
        rows = self.current_rows()
        if self.connected and self.remote_inventory is not None:
            return reconcile(rows, self.remote_inventory, transferring=self.operation == 'upload')
        return rows

    def update_buttons(self):
        page = self.view
        busy, connected = self.future is not None, bool(self.connected)
        page.connect_button.setVisible(not connected and not self.authorizing)
        page.connect_button.setEnabled(not busy)
        page.manage.setVisible(connected)
        page.manage.setEnabled(not busy)
        page.drive_button.setVisible(connected)
        page.cancel_auth.setVisible(self.authorizing)
        page.pause_button.setText("取消下载" if self.active_download else "暂停上传")
        page.backup_button.setEnabled(connected and not busy and not self.refresh_needs_auth and bool(self.enabled()))
        page.refresh.setEnabled(connected or not busy)
        page.cancel_refresh.setVisible(bool(self.refresh_job and self.refresh_job[2] == self.refresh_epoch
                                           and not self.refresh_overdue))
        page.verify_button.setEnabled(connected and not busy and not self.refresh_needs_auth)
        for widget in self.checkboxes.values():
            widget.setEnabled(self.prefs is not None and not busy)
        self.render_views()

    def render_views(self):
        queue = self.displayed_rows()
        remote = self.remote if self.connected else ()
        games = getattr(self.window, "snapshot", {}).get("games", ())
        rows = merge_assets(self.local, queue, remote, games=games, paused=self.paused_uploads,
                            reviewed=self.remote_inventory is not None)
        self.view.set_data(rows, queue, list(self.downloads.values()) if self.connected else [],
                           connected=bool(self.connected), busy=self.future is not None or self.refresh_needs_auth,
                           active=self.operation in TRANSFERS, paused=self.paused_uploads,
                           loaded=self.loaded, last=latest_upload(remote))

    def for_asset(self, kind, key):
        return next((row for row in self.displayed_rows()
                     if (item := json.loads(row['payload']))['kind'] == kind and item['id'] == key), None)

    def asset_status(self, kind, key):
        row = self.for_asset(kind, key)
        return STATES.get(row['status'], '未上传') if row else '未上传'

    def asset_menu(self, parent, kind, key):
        menu = QMenu(parent)
        row = self.for_asset(kind, key)
        status = menu.addAction(STATES.get(row['status'], '未上传') if row else '未上传')
        status.setEnabled(False)
        if self.connected and not self.future and not self.refresh_needs_auth:
            command = '重新核验或上传' if row else '上传至 Google Drive'
            menu.addAction(command, lambda: self.run('正在备份资产…',
                                                     lambda: self.sync((kind,), selection=key), operation='upload'))
            if row and row['status'] == 'done':
                menu.addAction('从 Google Drive 下载…', lambda: self.fetch(row['file_id'], kind))
                menu.addAction('打开云端文件', lambda: self.open_folder(row['file_id'], file=True))
        return menu

    def local_inventory(self):
        rows = []
        assets = list(inventory(self.data))
        assets.extend(Asset(**value) for row in self.current_rows()
                      if (value := json.loads(row["payload"]))["kind"] == "database")
        for asset in assets:
            state = "缺少原始 ZIP" if not asset.path else "文件缺失"
            if asset.path:
                try:
                    path = Path(asset.path)
                    check_directories(path.parent)
                    info = file_stat(path)
                    if info:
                        state = "已保管" if info.st_size == asset.size else "大小不符"
                except (OSError, ManagerError):
                    state = "无法读取"
            rows.append((asset, state))
        return rows

    def show_page(self):
        if self.last_refresh is None or monotonic() - self.last_refresh >= CACHE_SECONDS:
            self.request_refresh()
        self.refresh_local()

    def refresh_local(self, *, resume=False):
        def done(local):
            self.local = local
            self.loaded = True
            if resume:
                self.resume()

        return self.run('', self.local_inventory, done)

    def invalidate_refresh(self):
        self.refresh_epoch += 1
        self.refresh_pending = False
        if self.refresh_job:
            self.refresh_job[1].set()

    def request_refresh(self):
        if (not self.connected or not self.root_id or self.authorizing or not self.window.ready
                or self.window.save_ui.relocating or self.window.save_ui.restarting):
            return
        if self.refresh_job:
            if self.refresh_job[2] != self.refresh_epoch or self.refresh_overdue:
                self.refresh_pending = True
            return
        cancel = Event()
        receipts = {(row['asset_key'], row['file_id']) for row in self.current_rows() if row['status'] == 'done'}
        deadline = monotonic() + REFRESH_SECONDS
        future = self.metadata_worker.submit(read_refresh, self.vault, self.root_id,
                                             cancelled=cancel.is_set, deadline=deadline)
        self.refresh_job = future, cancel, self.refresh_epoch, deadline, receipts
        self.last_refresh = monotonic()
        self.refresh_overdue = False
        self.show_refresh_feedback(CHECKING)
        self.refresh_poller.start()
        self.update_buttons()

    def cancel_refresh(self):
        if self.refresh_job:
            self.invalidate_refresh()
            self.show_refresh_feedback('云端检查已取消。')
            self.update_buttons()

    def poll_refresh(self):
        future, cancel, epoch, deadline, receipts = self.refresh_job
        if not future.done():
            if epoch == self.refresh_epoch and monotonic() >= deadline + 2 and not self.refresh_overdue:
                self.refresh_overdue = True
                cancel.set()
                self.show_refresh_feedback('云端检查已超时，可重新检查。')
                self.update_buttons()
            return
        self.refresh_job = None
        self.refresh_poller.stop()
        if epoch == self.refresh_epoch and not self.refresh_overdue:
            try:
                result = future.result()
            except Exception:
                result = RefreshResult()
            if result.inventory is not None:
                result.inventory.checked_receipts = receipts
            self.apply_refresh(result)
        pending, self.refresh_pending = self.refresh_pending, False
        if pending:
            self.request_refresh()
        self.update_buttons()

    def apply_refresh(self, result):
        errors = (result.quota_error, result.inventory_error)
        if any(isinstance(error, CloudAuthRequired) for error in errors):
            self.refresh_needs_auth = True
        elif result.quota is not None or result.inventory is not None:
            self.refresh_needs_auth = False
        if result.quota is not None:
            self.quota, self.quota_at = result.quota, result.quota_at
        if result.inventory is not None:
            self.remote_inventory = result.inventory
            self.remote = result.inventory.rows
        self.view.connection('需要重新授权' if self.refresh_needs_auth else '已连接',
                             self.account_name, self.quota, updated=self.quota_at)
        stamp = f' · 最近容量更新 {self.quota_at:%H:%M:%S}' if self.quota_at else ''
        self.show_refresh_feedback(result.status() + stamp)

    def show_refresh_feedback(self, message):
        if not self.future or (not self.operation and not self.future[2]) or self.feedback.text() == CHECKING:
            self.feedback.setText(message)

    def browse_assets(self):
        if self.connected:
            self.request_refresh()
        self.refresh_local()

    def asset_commands(self, row):
        if not self.connected or self.refresh_needs_auth:
            return []
        commands = []
        if row.identifier and row.local == "已保管" and row.cloud not in ("done", "queued", "uploading"):
            label = {"failed": "重试上传", "paused": "继续上传"}.get(row.cloud, "上传")
            commands.append((label, lambda: self.upload_asset(row.kind, row.identifier)))
        if row.file_id:
            commands.extend((("下载", lambda: self.fetch(row.file_id, row.kind, row.name, row.size)),
                             ("打开云端位置", lambda: self.open_folder(row.file_id, file=True))))
        return commands

    def task_commands(self, row):
        if self.refresh_needs_auth:
            return []
        _, name, direction, size, _, status, _, key, kind = row
        if status not in ("failed", "paused", "cancelled", "queued", "missing"):
            return []
        if direction == "下载":
            return [("重试下载", lambda: self.fetch(key, kind, name, size))]
        return [("重试上传", lambda: self.upload_asset(kind, key))] if any(
            asset.id == key and state == "已保管" for asset, state in self.local) else []

    def upload_asset(self, kind, key):
        self.paused_uploads.difference_update(row["asset_key"] for row in self.current_rows()
                                              if json.loads(row["payload"])["id"] == key)
        self.run("正在核验并上传资产…", lambda: self.sync((kind,), selection=key), operation='upload')

    def retry_failed(self):
        if any(row["status"] == "failed" for row in self.current_rows()):
            self.run("正在重试失败的上传…", lambda: self.sync(tuple(KINDS), failed_only=True),
                     operation='upload')
        else:
            failed = next((row for row in self.downloads.values() if row[5] == "failed"), None)
            if failed:
                self.task_commands(failed)[0][1]()

    def asset_details(self, row):
        show_details(self.window, "备份资产", row.name, [
            *([f"所属游戏：{row.game}"] if row.game else []),
            f"大小：{readable_size(row.size)}", f"本地：{row.local}",
            f"云端：{ASSET_STATES[row.cloud]}" if self.connected else "云端：未连接",
            *([row.error] if row.error else []),
        ])

    def task_details(self, name, status, error):
        show_details(self.window, "传输详情", name, [TASK_STATES[status], *([error] if error else [])])

    def track_download(self, file_id, progress):
        row = self.downloads.get(file_id)
        if row and row[5] == "downloading":
            self.downloads[file_id] = (*row[:4], progress, *row[5:])

    def finish_download(self, file_id, status, error=""):
        row = self.downloads[file_id]
        progress = row[3] if status == "done" else row[4]
        self.downloads[file_id] = (*row[:4], progress, status, error, *row[7:])
        self.render_views()

    def fetch(self, file_id, kind, name=None, size=None):
        if self.future:
            return
        found = next((row for row in self.remote if row["id"] == file_id), {})
        name = name or found.get("name") or "云端资产"
        size = size or int(found.get("size", 0)) or None
        target = None
        if kind in ('database', 'core'):
            target = QFileDialog.getExistingDirectory(self.window, '选择接收下载文件的目录')
            if not target:
                return

        def work():
            cloud = self.cloud()
            stage = TemporaryDirectory(prefix='steamx-drive-')
            try:
                with cloud.drive.session:
                    path, props = cloud.fetch(file_id, stage.name,
                                              progress=lambda count: self.download_progress.emit(file_id, count))
                if props['type'] != kind:
                    raise CloudError('下载的云端文件类型已变化。')
                if target:
                    import shutil
                    destination = Path(target) / path.name
                    check_directories(destination.parent)
                    created = False
                    try:
                        with destination.open('xb') as output, path.open('rb') as source:
                            created = True
                            shutil.copyfileobj(source, output)
                    except OSError:
                        if created:
                            destination.unlink(missing_ok=True)
                        raise CloudError('无法另存下载文件，目标可能已有同名文件。') from None
                    stage.cleanup()
                    return '云端资产已核验并另存'
                return stage, path, props
            except Exception:
                stage.cleanup()
                raise

        def complete(result):
            if isinstance(result, str):
                self.finish_download(file_id, "done")
                return
            stage, path, props = result
            self.finish_download(file_id, "checking")

            def publish(manager):
                if backup_root and not manager.saves.root():
                    manager.saves.set_root(backup_root)
                return import_download(manager, path, props)

            def published(_, error):
                stage.cleanup()
                self.finish_download(file_id, "failed" if error else "done",
                                     str(error) if isinstance(error, ManagerError) else "入库失败" if error else "")
                if error:
                    self.feedback.setText("资产入库失败，查看传输详情以了解原因。")
                else:
                    self.refresh_local()

            self.window.submit('正在保管已下载资产…', publish, completion=published)

        backup_root = None
        if kind == 'save' and not self.window.snapshot.get('save_root'):
            backup_root = QFileDialog.getExistingDirectory(self.window, '选择独立的本地存档备份目录')
            if not backup_root:
                return
        if self.run('正在下载并校验云端文件…', work, complete, operation="transfer"):
            self.active_download = file_id
            self.downloads[file_id] = (file_id, name, "下载", size, 0, "downloading", "", file_id, kind)
            self.update_buttons()

    def close(self):
        self.automatic.stop()
        self.poller.stop()
        self.refresh_poller.stop()
        self.invalidate_refresh()
        self.abort.set()
        self.metadata_worker.shutdown(wait=False, cancel_futures=True)
        self.worker.shutdown(wait=False, cancel_futures=True)

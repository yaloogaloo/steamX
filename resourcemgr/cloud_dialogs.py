"""Settings and per-asset actions backed by one independent cloud worker."""

from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event

from PySide6.QtCore import QObject, QTimer, QUrl, Signal, Qt
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (QCheckBox, QFileDialog, QHBoxLayout, QListWidget,
                               QListWidgetItem, QMenu, QPushButton, QVBoxLayout)

from .cloud_auth import CloudAuthRequired, CloudCancelled, CloudError, CredentialVault, authorize
from .cloud_backup import Asset, CloudBackup, KINDS, Queue, database_snapshot, import_download, inventory, open_drive
from .dialogs import AppDialog, confirm, plain_label, show_details
from .filesystem import check_directories


NAMES = {'resource': '原始游戏资源包', 'save': '游戏存档备份', 'core': '原始核心组件包', 'database': '数据库快照'}
STATES = {'queued': '等待上传', 'uploading': '正在上传', 'done': '已上传', 'failed': '上传失败',
          'unavailable': '缺少原始 ZIP', 'missing': '云端文件缺失', 'new': '未上传'}


def control(text, action):
    button = QPushButton(text)
    button.clicked.connect(action)
    return button


class CloudUi(QObject):
    authorization_browser = Signal(str, object)
    progress = Signal(str)

    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.data = window.data_directory
        self.vault = CredentialVault(self.data)
        self.queue = Queue(self.data)
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix='steamx-drive')
        self.future = None
        self.abort = Event()
        self.authorizing = False
        self.resume_paused = False
        self.connected = None
        self.prefs = None
        self.root_id = ''
        self.authorization_browser.connect(self.launch_authorization_browser, Qt.ConnectionType.QueuedConnection)
        self.progress.connect(self.show_progress, Qt.ConnectionType.QueuedConnection)
        self.poller = QTimer(self, interval=250)
        self.poller.timeout.connect(self.poll)
        self.automatic = QTimer(self, interval=20_000)
        self.automatic.timeout.connect(self.tick)

    def settings(self, layout):
        from .ui import surface

        panel, content = surface()
        content.addWidget(plain_label('云端备份', 'sectionTitle'))
        self.identity = plain_label('Google Drive · 未连接')
        self.feedback = plain_label('', 'muted')
        self.totals = plain_label('', 'muted')
        content.addWidget(self.identity)
        content.addWidget(self.feedback)
        content.addWidget(self.totals)
        connection = QHBoxLayout()
        self.choose = control('导入 OAuth 客户端…', self.choose_client)
        self.connect_button = control('连接 Google Drive', self.connect_account)
        self.disconnect_button = control('解除关联', self.disconnect_account)
        self.drive_button = control('打开云盘', lambda: self.open_folder(self.root_id))
        for button in (self.choose, self.connect_button, self.disconnect_button, self.drive_button):
            connection.addWidget(button)
        connection.addStretch(1)
        content.addLayout(connection)
        self.checkboxes = {}
        for group in (('save', 'resource'), ('core', 'database'), ('automatic',)):
            row = QHBoxLayout()
            for key in group:
                check = QCheckBox(NAMES.get(key, '新增资产后自动上传'))
                check.toggled.connect(lambda checked, field=key: self.preference(field, checked))
                self.checkboxes[key] = check
                row.addWidget(check)
            row.addStretch(1)
            content.addLayout(row)
        actions = QHBoxLayout()
        self.backup_button = control('立即备份', self.backup_now)
        self.status_button = control('查看备份状态', self.show_status)
        self.assets_button = control('浏览云端资产…', self.browse_assets)
        self.pause_button = control('暂停任务', self.pause)
        for button in (self.backup_button, self.status_button, self.assets_button, self.pause_button):
            actions.addWidget(button)
        actions.addStretch(1)
        content.addLayout(actions)
        verification = QHBoxLayout()
        self.verify_button = control('验证 Google Drive…', self.verify_connection)
        verification.addWidget(self.verify_button)
        self.verification = plain_label('上传和下载独立的合成 ZIP，逐份核对 SHA-256。', 'muted')
        verification.addWidget(self.verification, 1)
        content.addLayout(verification)
        layout.addWidget(panel)
        self.update_buttons()

    def start(self):
        try:
            incoming = self.vault.load()
            self.prefs = self.queue.prefs()
        except (CloudError, OSError) as exc:
            self.feedback.setText(str(exc))
            return
        self.apply_prefs()
        if incoming.get('authorization'):
            self.run('正在恢复 Google Drive 连接…', self.resume_connection, self.connected_to)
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

    def run(self, message, work, completed=None):
        if self.future or not self.window.ready or self.window.save_ui.relocating or self.window.save_ui.restarting:
            return False
        self.abort.clear()
        self.feedback.setText(message)
        self.future = self.worker.submit(work), completed, message
        self.poller.start()
        self.update_buttons()
        return True

    def poll(self):
        future, callback, message = self.future
        if not future.done():
            rows = self.current_rows()
            task = next((row for row in rows if row['status'] == 'uploading'), None)
            if task:
                self.feedback.setText(f"正在上传 · 已确认 {task['progress']:,} 字节")
            return
        self.future = None
        authorizing, self.authorizing = self.authorizing, False
        self.poller.stop()
        try:
            result = future.result()
            if callback:
                callback(result)
            if isinstance(result, str):
                self.feedback.setText(result)
                self.window.record_feedback(result)
        except Exception as exc:
            if isinstance(exc, CloudAuthRequired):
                self.connected = None
                self.root_id = ''
                self.identity.setText('Google Drive · 需要重新授权')
            elif authorizing:
                self.identity.setText('Google Drive · 未连接')
            if authorizing or isinstance(exc, CloudAuthRequired):
                self.connect_button.setText('重新连接 Google Drive')
            reason = str(exc) if isinstance(exc, CloudError) else '云端任务失败，请检查连接或本地文件权限。'
            self.feedback.setText(reason)
            self.window.record_feedback(reason)
        self.update_buttons()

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

    def choose_client(self):
        path, _ = QFileDialog.getOpenFileName(self.window, '导入 Google OAuth 桌面客户端', '', 'JSON (*.json)')
        if not path:
            return

        def imported(prefs):
            self.connected = None
            self.root_id = ''
            self.prefs = prefs
            self.connect_button.setText('连接 Google Drive')
            self.identity.setText('已保存 OAuth 客户端 · 请连接 Google Drive')
            self.feedback.clear()
            self.apply_prefs()

        self.run('正在核验 OAuth 桌面客户端…', lambda: self.import_client(path), imported)

    def import_client(self, path):
        self.vault.set_client(path)
        self.queue.prefs({'automatic': False})
        self.queue.account('')
        return self.queue.prefs()

    def connect_account(self):
        def connect():
            authorize(self.vault, self.request_authorization_browser, self.abort.is_set,
                      callback_received=lambda: self.progress.emit('已收到授权响应，正在换取和安全保存凭证…'))
            self.progress.emit('授权凭证已安全保存，正在确认 Google Drive 连接…')
            return self.resume_connection()

        if self.run('正在启动 steamX 本机授权监听…', connect, self.connected_to):
            self.authorizing = True
            self.connected = None
            self.root_id = ''
            self.identity.setText('Google Drive · 正在授权')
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
        self.root_id, about, self.connected = result
        owner = about.get('user', {})
        quota = about.get('storageQuota', {})
        usage = int(quota.get('usage', 0))
        limit = quota.get('limit')
        capacity = f' / {int(limit):,} B' if limit else ''
        name = owner.get('emailAddress') or owner.get('displayName') or ''
        self.identity.setText(f'Google Drive · 已连接 {name}\n我的云端硬盘 / steamX · 已使用 {usage:,} B{capacity}')
        self.feedback.setText('Google Drive 已连接')
        self.connect_button.setText('重新连接 Google Drive')
        self.prefs = self.queue.prefs()
        self.apply_prefs()
        self.resume()

    def disconnect_account(self):
        if not confirm(self.window, '解除 Google Drive 关联', '将清除本机授权。云端文件保留。', '解除关联'):
            return

        def disconnect():
            self.vault.disconnect()
            self.queue.prefs({'automatic': False})
            self.queue.account('')
            return 'Google Drive 关联已解除'

        def finished(_):
            self.connected = None
            self.root_id = ''
            self.prefs = self.queue.prefs()
            self.identity.setText('Google Drive · 未连接')
            self.connect_button.setText('连接 Google Drive')
            self.apply_prefs()

        self.run('正在解除关联…', disconnect, finished)

    def pause(self):
        self.abort.set()
        if self.authorizing:
            self.feedback.setText('正在取消授权…')
            return
        self.resume_paused = True
        self.feedback.setText('正在暂停云端任务…')

    def enabled(self):
        return tuple(kind for kind in KINDS if self.prefs and self.prefs[kind])

    def tick(self):
        if self.connected and self.prefs and self.prefs['automatic'] and not self.resume_paused:
            self.run('正在检查新增云端资产…', lambda: self.sync(self.enabled(), automatic=True))

    def resume(self):
        if any(row['status'] == 'queued' for row in self.current_rows()):
            self.run('正在续传上次未完成的资产…', lambda: self.sync(self.enabled(), automatic=True, queued_only=True))

    def backup_now(self):
        if self.prefs['database'] and not confirm(
                self.window, '备份数据库快照', '快照包含游戏库、资源信息和已配置的本地路径。', '备份数据库'):
            return
        self.resume_paused = False
        self.run('正在准备增量备份…', lambda: self.sync(self.enabled()))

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

    def sync(self, enabled, *, automatic=False, selection=None, queued_only=False):
        cloud = self.cloud()
        completed = failed = missing = skipped = 0
        with cloud.drive.session:
            queued = {row['asset_key']: row for row in self.queue.rows(self.connected) if row['status'] == 'queued'}
            assets = [asset for asset in inventory(self.data, enabled) if not queued_only or asset.key in queued]
            if 'database' in enabled and not automatic and selection is None:
                assets.append(database_snapshot(self.data))
            elif 'database' in enabled and automatic:
                assets.extend(Asset(**payload) for row in queued.values()
                              if (payload := json.loads(row['payload']))['kind'] == 'database')
            for asset in assets:
                if self.abort.is_set():
                    raise CloudCancelled(f'已暂停。已完成 {completed} 项。')
                if selection and asset.id != selection:
                    continue
                self.queue.enroll(self.connected, asset)
                row = self.queue.status(self.connected, asset.key)
                if not asset.path:
                    missing += 1
                    continue
                if row['status'] == 'done' and automatic:
                    skipped += 1
                    continue
                if row['status'] in ('failed', 'missing') and automatic:
                    continue
                try:
                    if row['status'] == 'done' and not selection:
                        remote = cloud.drive.file(row['file_id'])
                        if remote and not remote.get('trashed'):
                            skipped += 1
                            continue
                        self.queue.status(self.connected, asset.key, status='missing')
                    cloud.publish(asset)
                    completed += 1
                except (CloudAuthRequired, CloudCancelled):
                    raise
                except CloudError:
                    failed += 1
        if automatic and not (completed or failed):
            return 'Google Drive 已连接'
        return f'云端备份 · 完成 {completed} · 已保管 {skipped} · 失败 {failed} · 缺少原始 ZIP {missing}'

    def current_rows(self):
        return self.queue.rows(self.connected) if self.connected else []

    def update_buttons(self):
        busy = self.future is not None
        connected = bool(self.connected)
        for widget in (self.choose, self.connect_button):
            widget.setEnabled(not busy)
        for widget in (self.disconnect_button, self.drive_button, self.backup_button, self.assets_button,
                       self.verify_button):
            widget.setEnabled(connected and not busy)
        self.status_button.setEnabled(connected)
        self.pause_button.setEnabled(busy)
        self.pause_button.setText('取消授权' if self.authorizing else '暂停任务')
        for widget in self.checkboxes.values():
            widget.setEnabled(connected and not busy)
        if connected:
            rows = [(json.loads(row['payload'])['kind'], row['status']) for row in self.current_rows()]
            counts = [f'{NAMES[kind]} {sum(item == (kind, "done") for item in rows)} / '
                      f'{sum(item[0] == kind for item in rows)}' for kind in ('resource', 'save')]
            waiting = sum(status in ('new', 'queued', 'uploading', 'failed', 'missing') and self.prefs[kind]
                          for kind, status in rows)
            self.totals.setText(' · '.join([*counts, f'待上传 {waiting}']))
        else:
            self.totals.clear()

    def show_status(self):
        rows = self.current_rows()
        details = []
        for row in rows:
            asset = json.loads(row['payload'])
            details.append(f"{asset['name']} · {STATES.get(row['status'], '未上传')} · "
                           f"{row['progress']:,} / {asset['size']:,} B" +
                           (f" · {row['error']}" if row['error'] else ''))
        show_details(self.window, '云端备份状态', f'{len(rows)} 项已登记资产', details)

    def for_asset(self, kind, key):
        return next((row for row in self.current_rows()
                     if (item := json.loads(row['payload']))['kind'] == kind and item['id'] == key), None)

    def asset_status(self, kind, key):
        row = self.for_asset(kind, key)
        return STATES.get(row['status'], '未上传') if row else '未上传'

    def asset_menu(self, parent, kind, key):
        menu = QMenu(parent)
        row = self.for_asset(kind, key)
        status = menu.addAction(STATES.get(row['status'], '未上传') if row else '未上传')
        status.setEnabled(False)
        if self.connected and not self.future:
            command = '重新核验或上传' if row else '上传至 Google Drive'
            menu.addAction(command, lambda: self.run('正在备份资产…',
                                                     lambda: self.sync((kind,), selection=key)))
            if row and row['status'] == 'done':
                menu.addAction('从 Google Drive 下载…', lambda: self.fetch(row['file_id'], kind))
                menu.addAction('打开云端文件', lambda: self.open_folder(row['file_id'], file=True))
        return menu

    def browse_assets(self):
        def read():
            cloud = self.cloud()
            with cloud.drive.session:
                assets = cloud.list_assets()
                seen = {asset['id'] for asset in assets}
                for row in self.current_rows():
                    if row['status'] == 'done' and row['file_id'] not in seen and not cloud.drive.file(row['file_id']):
                        self.queue.status(self.connected, row['asset_key'], status='missing')
                return assets

        self.run('正在查找 steamX 云端资产…', read, self.show_assets)

    def show_assets(self, rows):
        self.feedback.setText(f'发现 {len(rows)} 项云端资产')
        dialog = AppDialog(self.window)
        dialog.setWindowTitle('Google Drive 云端资产')
        dialog.resize(640, 410)
        items = QListWidget()
        dialog.body.addWidget(items)
        for row in rows:
            props = row['appProperties']
            item = QListWidgetItem(f"{row['name']} · {NAMES[props['type']]} · {int(props['size']):,} B")
            item.setData(Qt.ItemDataRole.UserRole, row)
            items.addItem(item)
        buttons, accept = dialog.actions('下载所选', cancel='关闭')
        accept.setEnabled(False)
        items.currentItemChanged.connect(lambda selected, _: accept.setEnabled(selected is not None))
        dialog.footer(buttons)
        if dialog.exec() and items.currentItem():
            row = items.currentItem().data(Qt.ItemDataRole.UserRole)
            self.fetch(row['id'], row['appProperties']['type'])

    def fetch(self, file_id, kind):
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
                    path, props = cloud.fetch(file_id, stage.name)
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
                return
            stage, path, props = result
            def publish(manager):
                if backup_root and not manager.saves.root():
                    manager.saves.set_root(backup_root)
                return import_download(manager, path, props)

            self.window.submit('正在保管已下载资产…', publish,
                               completion=lambda _, error: stage.cleanup())

        backup_root = None
        if kind == 'save' and not self.window.snapshot.get('save_root'):
            backup_root = QFileDialog.getExistingDirectory(self.window, '选择独立的本地存档备份目录')
            if not backup_root:
                return
        self.run('正在下载并校验云端文件…', work, complete)

    def close(self):
        self.automatic.stop()
        self.poller.stop()
        self.abort.set()
        self.worker.shutdown(wait=False, cancel_futures=True)

"""Drive v3 transport. Resumable-upload session URLs stay in the DPAPI vault."""

import hashlib
import time
from pathlib import Path
from urllib.parse import quote, urlsplit

from .cloud_auth import CloudAuthRequired, CloudCancelled, CloudError


API = 'https://www.googleapis.com/drive/v3'
UPLOAD = 'https://www.googleapis.com/upload/drive/v3'
FOLDER = 'application/vnd.google-apps.folder'
FIELDS = 'id,name,mimeType,size,sha256Checksum,md5Checksum,parents,appProperties,trashed,createdTime'
CHUNK = 4 * 1024 * 1024


class RetryUpload(CloudError):
    pass


class RefreshTimeout(CloudError):
    pass


def check_cancel(cancelled):
    if cancelled():
        raise CloudCancelled('已暂停云端任务。')


def hashes(path, cancelled=lambda: False):
    sha = hashlib.sha256()
    md5 = hashlib.md5(usedforsecurity=False)
    size = 0
    with Path(path).open('rb') as stream:
        while block := stream.read(CHUNK):
            check_cancel(cancelled)
            sha.update(block)
            md5.update(block)
            size += len(block)
    return size, sha.hexdigest(), md5.hexdigest()


def verify_remote(row, props, parent, md5):
    if (not row.get('id') or row.get('trashed') or parent not in row.get('parents', ())
            or row.get('appProperties') != props or str(row.get('size')) != props['size']):
        raise CloudError('云端文件的大小、目录或资产元数据核验失败。')
    if row.get('sha256Checksum'):
        valid = row['sha256Checksum'].lower() == props['sha256']
    else:
        valid = bool(md5) and row.get('md5Checksum', '').lower() == md5
    if not valid:
        raise CloudError('云端文件摘要与本地 ZIP 不一致。')
    return row


def _literal(text):
    return "'" + text.replace('\\', '\\\\').replace("'", "\\'") + "'"


class Drive:
    def __init__(self, session, *, cancelled=lambda: False, namespace='production', deadline=None):
        self.session = session
        self.cancelled = cancelled
        self.namespace = namespace
        self.folders = {}
        self.deadline = deadline

    def remaining(self):
        check_cancel(self.cancelled)
        if self.deadline is None:
            return None
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise RefreshTimeout('Google Drive 检查已超时。')
        return remaining

    def request(self, method, url, *, allowed=(), retry=True, **kwargs):
        from requests import RequestException, Timeout

        attempts = (2 if self.deadline is not None else 3) if retry else 1
        for attempt in range(attempts):
            remaining = self.remaining()
            options = {} if remaining is None else {'max_allowed_time': remaining}
            timeout = (5, 18) if remaining is None else (min(3, remaining), min(6, remaining))
            try:
                response = self.session.request(method, url, timeout=timeout, allow_redirects=False, **options, **kwargs)
            except RequestException as exc:
                self.remaining()
                if attempt + 1 == attempts:
                    if self.deadline is not None and isinstance(exc, Timeout):
                        raise RefreshTimeout('Google Drive 请求已超时。') from None
                    raise RetryUpload('Google Drive 网络连接中断或超时。') from None
            else:
                try:
                    self.remaining()
                except CloudError:
                    response.close()
                    raise
                code = response.status_code
                if 200 <= code < 300 or code in allowed:
                    return response
                try:
                    reasons = {item.get('reason') for item in response.json()['error'].get('errors', ())}
                except (ValueError, TypeError, KeyError, AttributeError):
                    reasons = set()
                response.close()
                if code == 401:
                    raise CloudAuthRequired('Google Drive 授权已失效，请重新连接。')
                if code == 403 and 'storageQuotaExceeded' in reasons:
                    raise CloudError('Google Drive 存储空间不足。')
                throttled = code == 429 or bool(reasons & {'rateLimitExceeded', 'userRateLimitExceeded'})
                if not (throttled or 500 <= code < 600):
                    raise CloudError(f'Google Drive 请求失败（HTTP {code}）。')
                if attempt + 1 == attempts:
                    raise RetryUpload(f'Google Drive 暂时无法处理请求（HTTP {code}）。')
            for _ in range(4 * (attempt + 1)):
                self.remaining()
                time.sleep(0.25)
        raise CloudError('Google Drive 请求失败。')

    @staticmethod
    def body(response):
        try:
            value = response.json()
            if not isinstance(value, dict):
                raise ValueError
            return value
        except ValueError:
            raise CloudError('Google Drive 返回了无效的数据。') from None

    def about(self):
        with self.request('GET', API + '/about', params={
                'fields': 'user(displayName,emailAddress,permissionId),storageQuota'}) as response:
            return self.body(response)

    def quota(self):
        with self.request('GET', API + '/about', params={'fields': 'storageQuota'}) as response:
            quota = self.body(response).get('storageQuota')
        if not isinstance(quota, dict) or not str(quota.get('usage')).isascii() or not str(quota.get('usage')).isdigit():
            raise CloudError('Google Drive 未返回有效的账号容量。')
        return {field: quota[field] for field in ('limit', 'usage', 'usageInDrive', 'usageInDriveTrash')
                if str(quota.get(field)).isascii() and str(quota.get(field)).isdigit()}

    def file(self, file_id):
        with self.request('GET', API + '/files/' + quote(file_id, safe=''),
                          params={'fields': FIELDS}, allowed=(404,)) as response:
            return None if response.status_code == 404 else self.body(response)

    def list_files(self, expression):
        token = None
        seen = set()
        for _ in range(1000):
            params = {'q': 'trashed = false and ' + expression, 'spaces': 'drive',
                      'pageSize': 100, 'fields': 'nextPageToken,incompleteSearch,files(' + FIELDS + ')'}
            if token:
                params['pageToken'] = token
            with self.request('GET', API + '/files', params=params) as response:
                page = self.body(response)
            if page.get('incompleteSearch'):
                raise CloudError('Google Drive 搜索结果不完整，请重试。')
            token = page.get('nextPageToken')
            if token and (not isinstance(token, str) or token in seen):
                raise CloudError('Google Drive 返回了重复或无效的分页标记。')
            files = page.get('files', [])
            if not isinstance(files, list) or any(not isinstance(row, dict) for row in files):
                raise CloudError('Google Drive 返回了无效的文件列表。')
            yield from files
            if not token:
                return
            seen.add(token)
        raise CloudError('Google Drive 文件查询超过分页上限。')

    @staticmethod
    def property_query(key, value):
        return 'appProperties has { key=' + _literal(key) + ' and value=' + _literal(value) + ' }'

    def folder(self, parent, key, name):
        marker = f'steamx:{self.namespace}:{key}'
        cache_key = (parent, marker)
        if cache_key in self.folders:
            return self.folders[cache_key]
        rows = list(self.list_files(f'{_literal(parent)} in parents and mimeType = {_literal(FOLDER)} and '
                                    + self.property_query('folder', marker)))
        if len(rows) > 1:
            raise CloudError('发现多个带相同 steamX 标记的云端目录，请检查云端目录。')
        if rows:
            row = rows[0]
        else:
            row = self.body(self.request('POST', API + '/files', retry=False, params={'fields': FIELDS}, json={
                'name': name, 'mimeType': FOLDER, 'parents': [parent], 'appProperties': {'folder': marker}}))
        self.folders[cache_key] = row['id']
        return row['id']

    def root(self):
        return self.folder('root', 'root', 'steamX' if self.namespace == 'production' else 'steamX-' + self.namespace)

    def reserve_id(self):
        result = self.body(self.request('GET', API + '/files/generateIds', params={'count': 1, 'space': 'drive'}))
        return result['ids'][0]

    @staticmethod
    def validate_session(url):
        parsed = urlsplit(url or '')
        if (parsed.scheme != 'https' or parsed.netloc not in {'www.googleapis.com', 'upload.googleapis.com'}
                or parsed.path != '/upload/drive/v3/files' or not parsed.query or parsed.fragment):
            raise CloudError('Google Drive 返回了无效的续传会话。')
        return url

    @staticmethod
    def offset(response, size):
        value = response.headers.get('Range', '')
        if not value:
            return 0
        if value.startswith('bytes=0-') and value[8:].isascii() and value[8:].isdigit():
            offset = int(value[8:]) + 1
            if 0 < offset < size:
                return offset
        raise CloudError('Google Drive 返回了异常的续传偏移。')

    def upload(self, path, metadata, file_id, url, persist_url, progress):
        size = int(metadata['appProperties']['size'])
        if size <= 0:
            raise CloudError('空文件无法作为云端备份。')
        offset = 0
        if url:
            url = self.validate_session(url)
            with self.request('PUT', url, allowed=(308, 404, 410), data=b'',
                              headers={'Content-Range': f'bytes */{size}'}) as response:
                if response.status_code in (404, 410):
                    url = None
                    persist_url(None)
                elif response.status_code == 308:
                    offset = self.offset(response, size)
                else:
                    return self.body(response)
        if not url:
            with self.request('POST', UPLOAD + '/files', retry=False, allowed=(409,),
                              params={'uploadType': 'resumable', 'fields': FIELDS},
                              json=dict(metadata, id=file_id), headers={
                                  'X-Upload-Content-Type': metadata['mimeType'],
                                  'X-Upload-Content-Length': str(size)}) as response:
                if response.status_code == 409:
                    row = self.file(file_id)
                    if row:
                        return row
                    raise CloudError('云端预留文件 ID 冲突，请稍后重试。')
                url = self.validate_session(response.headers.get('Location'))
                persist_url(url)
        progress(offset)
        with Path(path).open('rb') as stream:
            while offset < size:
                check_cancel(self.cancelled)
                stream.seek(offset)
                block = stream.read(min(CHUNK, size - offset))
                if not block:
                    raise CloudError('上传期间本地资产发生变化。')
                with self.request('PUT', url, retry=False, allowed=(308, 404, 410), data=block, headers={
                    'Content-Type': metadata['mimeType'],
                    'Content-Range': f'bytes {offset}-{offset + len(block) - 1}/{size}',
                }) as response:
                    if response.status_code in (404, 410):
                        persist_url(None)
                        raise RetryUpload('续传会话已过期，重试时会创建新的会话。')
                    if response.status_code != 308:
                        progress(size)
                        return self.body(response)
                    confirmed = self.offset(response, size)
                    if not offset < confirmed <= offset + len(block):
                        raise CloudError('Google Drive 未确认本次上传分块，请重试。')
                    offset = confirmed
                    progress(offset)
        raise CloudError('Google Drive 未确认上传完成。')

    def download(self, file_id, path, props, progress=lambda size: None):
        from requests import RequestException

        expected = int(props['size'])
        digest = hashlib.sha256()
        size = 0
        try:
            with self.request('GET', API + '/files/' + quote(file_id, safe=''),
                              stream=True, params={'alt': 'media'}) as response, Path(path).open('xb') as output:
                for data in response.iter_content(CHUNK):
                    check_cancel(self.cancelled)
                    size += len(data)
                    if size > expected:
                        raise CloudError('云端下载超过已登记的大小。')
                    output.write(data)
                    digest.update(data)
                    progress(size)
        except RequestException:
            raise CloudError('Google Drive 下载中断，请重试。') from None
        if size != expected or digest.hexdigest() != props['sha256']:
            raise CloudError('下载文件的大小或 SHA-256 校验失败。')

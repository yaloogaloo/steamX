"""Small, atomically written derivatives of public Steam capsule images."""

from hashlib import sha256
from pathlib import Path
import re
from tempfile import NamedTemporaryFile

from PySide6.QtCore import QByteArray, QBuffer, QIODevice, QSize, Qt
from PySide6.QtGui import QImageReader

from .filesystem import ManagerError, check_directories, target_path


class CoverCache:
    def __init__(self, data):
        self.directory = data.resolve() / "game-covers"

    def store(self, game, download):
        key = f"{game.appid}-{sha256(game.cover_url.encode()).hexdigest()[:16]}.jpg"
        check_directories(self.directory, create=True)
        destination = target_path(str(self.directory), key)
        if destination.is_file() and QImageReader(str(destination)).size() == QSize(240, 112):
            return key
        raw = download()
        buffer = QBuffer()
        buffer.setData(QByteArray(raw))
        buffer.open(QIODevice.OpenModeFlag.ReadOnly)
        reader = QImageReader(buffer)
        size = reader.size()
        if not size.isValid() or max(size.width(), size.height()) > 4096:
            raise ValueError("无效的 Steam 封面尺寸。")
        image = reader.read()
        if image.isNull():
            raise ValueError("无法解码 Steam 封面。")
        width = min(image.width(), max(1, image.height() * 240 // 112))
        height = min(image.height(), max(1, image.width() * 112 // 240))
        crop = image.copy((image.width() - width) // 2, (image.height() - height) // 2, width, height)
        thumbnail = crop.scaled(QSize(240, 112), Qt.AspectRatioMode.IgnoreAspectRatio,
                                Qt.TransformationMode.SmoothTransformation)
        with NamedTemporaryFile(dir=self.directory, suffix=".jpg", delete=False) as file:
            pending = Path(file.name)
        try:
            if not thumbnail.save(str(pending), "JPEG", 88):
                raise OSError("无法写入 Steam 封面缓存。")
            pending.replace(destination)
        finally:
            pending.unlink(missing_ok=True)
        return key

    def path(self, key):
        if not key or not re.fullmatch(r"[1-9][0-9]{0,9}-[a-f0-9]{16}\.jpg", key):
            return ""
        try:
            return str(target_path(str(self.directory), key))
        except (OSError, ManagerError):
            return ""

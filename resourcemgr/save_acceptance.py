"""Isolated executable acceptance for save backup and restore."""
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from .filesystem import ManagerError
from .save_backup import SaveConflict
from .save_paths import SavePath, safe_directory
from .service import Manager
from .steam_process import STOPPED


def verify_restore_fixture(workspace):
    workspace = safe_directory(workspace)
    workspace.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="steamx-restore-check-", dir=workspace) as area:
        root = Path(area)
        fixture = root / "fixture.zip"
        with ZipFile(fixture, "w") as archive:
            archive.writestr("fixture.lua", b"-- inert")
        manager = Manager(root / "data")
        try:
            game_id = manager.import_resource(fixture, game_name="Restore fixture").game_id
            saves = root / "saves"
            saves.mkdir()
            expected = b"steamx restore verification"
            slot = saves / "slot.sav"
            slot.write_bytes(expected)
            alternate = root / "migration-saves"
            alternate.mkdir()
            second = alternate / "other.sav"
            second.write_bytes(expected[::-1])
            store = manager.saves
            store.add_path(game_id, SavePath(str(saves), "directory"))
            store.add_path(game_id, SavePath(str(alternate), "directory", "historic"))
            store.set_root(str(root / "backups"))
            result = store.backup(game_id, lambda _: STOPPED)
            rows = store.backups(game_id)
            if len(rows) != 2 or result.status != "done" or {row["batch_id"] for row in rows} != {result.id}:
                return 1
            receipt = [row["id"] for row in rows]
            slot.write_bytes(b"existing player progress")
            second.unlink()
            before = slot.stat()
            try:
                store.restore(game_id, receipt, lambda _: STOPPED)
            except SaveConflict:
                if slot.read_bytes() != b"existing player progress" or second.exists():
                    return 1
                if slot.stat().st_mtime_ns != before.st_mtime_ns:
                    return 1
            else:
                return 1
            slot.unlink()
            restored = store.restore(game_id, receipt, lambda _: STOPPED)
            chosen = next(row["id"] for row in rows if row["origin"] == str(alternate))
            store.restore(game_id, chosen, lambda _: STOPPED, target=root / "explicit-target")
            return int(restored != 2 or (root / "explicit-target/other.sav").read_bytes() != expected[::-1] or slot.read_bytes() != expected or second.read_bytes() != expected[::-1]
                       or not store.backups(game_id)[0]["available"])
        finally:
            manager.close()

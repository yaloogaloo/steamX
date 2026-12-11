from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from zipfile import ZipFile

from resourcemgr.save_backup import SaveConflict, validate_bundle
from resourcemgr.save_engine import LudusaviProvider, classify_rule
from resourcemgr.save_paths import WindowsSavePaths
from resourcemgr.service import Manager
from resourcemgr.steam_metadata import SteamGame
from resourcemgr.steam_process import STOPPED


def interrupt_second_publication(data, game, discovery):
    import os
    manager = Manager(data)
    publish = manager.transactions.publish_new
    count = 0
    def interrupted(item, source):
        nonlocal count
        owner = publish(item, source)
        count += 1
        if count == 2:
            os._exit(73)
        return owner
    manager.transactions.publish_new = interrupted
    manager.saves.backup(game, lambda _: STOPPED, discovery=discovery, rescan=lambda: discovery)


class ScopeIsolationTest(unittest.TestCase):
    def setUp(self):
        work = Path.cwd() / '_tmp' / 'stage013'
        work.mkdir(parents=True, exist_ok=True)
        folder = TemporaryDirectory(dir=work)
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.documents = self.root / 'Documents'
        self.provider = LudusaviProvider(None, system=WindowsSavePaths(
            folders={'windocuments': self.documents}, steam_roots=[]))

    def test_taiko_slot_scope_and_negative_cases(self):
        from resourcemgr.save_engine import TAIKO_RULE, TAIKO_SLOTS
        folder = self.documents / "KoeiTecmo/Taiko5DX/SaveData"
        folder.mkdir(parents=True)
        blob = b"Taikoku5" + bytes(549250 - 8)
        outside = folder.parent / "data_sc0.bin"
        files = {}
        def add(path, content):
            path.write_bytes(content)
            files[str(path)] = {"bytes": len(content), "change": "New"}
        for name in TAIKO_SLOTS:
            add(folder / name, blob)
        add(folder / "data_sys_sc.bin", blob[:28404])
        add(folder / "unknown.bin", blob)
        add(outside, blob)
        def scan(appid=1842810, template=TAIKO_RULE):
            context = ("Taiko Risshiden V DX", ("Taiko5DX",),
                       {template: {"when": [{"os":"windows","store":"steam"}]}}, {})
            return self.provider._finish_game(appid, context, {"decision":"Processed","files":files},
                                              None, (), {}, {}, ())
        result = scan()
        self.assertEqual({Path(x.path).name for x in result.files}, TAIKO_SLOTS)
        self.assertEqual(sum(x.status == "REVIEW" for x in result.decisions), 3)
        self.assertFalse(scan(appid=123).files)
        self.assertFalse(scan(template=TAIKO_RULE.replace("**/", "")).files)
        add(folder / "data_sc0.bin", blob[:-1])
        add(folder / "auto_data_sc0.bin", b"X" + blob[1:])
        (folder / "auto_data_sc1.bin").unlink()
        self.assertEqual(len(scan().files),18)

    def independent_volumes(self):
        appid = 910204
        parent = self.documents / "Fixture"
        files = {}
        rules = {}
        for scope in ("A", "B", "C"):
            root = parent / scope
            root.mkdir(parents=True)
            slot = root / "slot.sav"
            slot.write_bytes(scope.encode())
            files[str(slot)] = {"bytes": 1, "change": "New"}
            rules[f"<winDocuments>/Fixture/{scope}/slot.sav"] = {"tags": ["save"]}
        def scan():
            return self.provider._finish_game(appid, ("Fixture", ("Fixture",), rules, {}),
                {"decision": "Processed", "files": files}, None, (), {}, {}, ())
        archive = self.root / "fixture.zip"
        with ZipFile(archive, "w") as payload:
            payload.writestr("demo.lua", b"-- fixture")
        manager = Manager(self.root / "data")
        self.addCleanup(manager.close)
        game = manager.import_resource(archive, game_name="Fixture").game_id
        manager.link_steam(game, SteamGame(appid, en_name="Fixture"))
        store = manager.saves
        store.set_root(str(self.root / "backups"))
        result = scan()
        store.apply_discovery(game, appid, result, result.paths)
        return parent, files, rules, scan, store, game, result

    def assert_two_volumes(self, store, game, result):
        self.assertEqual(result.status, "partial")
        records = store.backups(game)
        self.assertEqual(len(records), 2)
        self.assertEqual({Path(r["origin"]).name for r in records}, {"A", "C"})
        self.assertEqual({Path(r["path"]) for r in records}, set((self.root / "backups").rglob("*.zip")))
        for r in records:
            self.assertEqual(validate_bundle(Path(r["path"]))["roots"][0]["origin"], r["origin"])

    def test_new_unknown_in_shared_directory_blocks_only_that_volume(self):
        parent, files, rules, scan, store, game, initial = self.independent_volumes()
        unknown = parent / "B" / "unknown.bin"
        unknown.write_bytes(b"?")
        files[str(unknown)] = {"bytes": 1, "change": "New"}
        rules["<winDocuments>/Fixture/B/**/*.*"] = {}
        outcome = store.backup(game, lambda _: STOPPED, discovery=initial, rescan=scan)
        self.assert_two_volumes(store, game, outcome)

    def test_same_size_content_change_blocks_only_that_volume(self):
        parent, _, _, scan, store, game, initial = self.independent_volumes()
        (parent / "B/slot.sav").write_bytes(b"X")
        outcome = store.backup(game, lambda _: STOPPED, discovery=initial, rescan=scan)
        self.assert_two_volumes(store, game, outcome)

    def test_index_insert_failure_rolls_back_published_volume(self):
        parent, _, _, scan, store, game, initial = self.independent_volumes()
        store.db.execute("""CREATE TRIGGER fail_one BEFORE INSERT ON save_batch_volume
            WHEN substr(NEW.origin,-1)='B' BEGIN SELECT RAISE(ABORT,'fixture failure'); END""")
        outcome = store.backup(game, lambda _: STOPPED, discovery=initial, rescan=scan)
        self.assert_two_volumes(store, game, outcome)

    def test_zip_failure_isolated_before_publication(self):
        from unittest.mock import patch
        _, _, _, scan, store, game, initial = self.independent_volumes()
        original = store._stage_volume
        def stage(archive, root, *args):
            if Path(root.path).name == "B":
                raise OSError("fixture write failed")
            return original(archive, root, *args)
        with patch.object(store, "_stage_volume", side_effect=stage):
            outcome = store.backup(game, lambda _: STOPPED, discovery=initial, rescan=scan)
        self.assert_two_volumes(store, game, outcome)

    def test_process_exit_during_publish_recovers_one_committed_volume(self):
        from multiprocessing import get_context
        _, _, _, _, _, game, initial = self.independent_volumes()
        data = self.root / "data"
        worker = get_context("spawn").Process(target=interrupt_second_publication, args=(data, game, initial))
        worker.start()
        worker.join(30)
        if worker.is_alive():
            worker.terminate()
            worker.join()
            self.fail("interruption fixture timed out")
        self.assertEqual(worker.exitcode, 73)
        manager = Manager(data)
        self.addCleanup(manager.close)
        rows = manager.saves.backups(game)
        self.assertEqual(len(rows), 1)
        self.assertEqual(set((self.root / "backups").rglob("*.zip")), {Path(rows[0]["path"])})
        self.assertEqual(validate_bundle(Path(rows[0]["path"]))["id"], rows[0]["id"])
        self.assertEqual(manager.db.execute("SELECT status FROM save_batch").fetchone()[0], "interrupted")

    def test_excluded_config_and_repeated_batches_preserve_history(self):
        parent, files, rules, scan, store, game, _ = self.independent_volumes()
        config = parent / "B" / "settings.cfg"
        config.write_bytes(b"preferences")
        rules["<winDocuments>/Fixture/B/settings.cfg"] = {"tags": ["config"]}
        files[str(config)] = {"bytes": 11, "change": "New"}
        initial = scan()
        self.assertEqual([v.status for v in initial.decisions if v.physical_path == str(config)], ["EXCLUDED"])
        for expected in (3, 6):
            result = store.backup(game, lambda _: STOPPED, discovery=initial, rescan=scan)
            self.assertEqual(result.status, "done")
            rows = store.backups(game)
            self.assertEqual(len({r["id"] for r in rows}), expected)
            self.assertEqual({Path(r["path"]) for r in rows}, set((self.root / "backups").rglob("*.zip")))
        from resourcemgr.filesystem import ManagerError
        with store.db:
            store.db.execute("UPDATE save_batch_volume SET origin=? WHERE backup_id=?",
                             (str(parent / "wrong"), rows[0]["id"]))
        target = self.root / "isolated-restore"
        with self.assertRaises(ManagerError):
            store.restore(game, rows[0]["id"], lambda _: STOPPED, target=target)
        self.assertFalse(target.exists())

    def test_public_taiko_pattern_stays_in_review_without_content_evidence(self):
        template = '<winDocuments>/KoeiTecmo/Taiko5DX/SaveData/**/*.*'
        role, _ = classify_rule(template, {'when': [{'os': 'windows', 'store': 'steam'}]},
                                ('Taiko5DX',), 'Taiko Risshiden V DX')
        self.assertEqual(role, 'review')

    def test_verified_root_commits_partial_zip_without_unreviewed_sibling(self):
        appid = 910204
        saves = self.documents / 'Fixture' / 'Saves'
        other = self.documents / 'Fixture' / 'Workspace'
        saves.mkdir(parents=True)
        other.mkdir()
        save = saves / 'slot01.sav'
        unknown = other / 'content.bin'
        save.write_bytes(b'isolated save')
        unknown.write_bytes(b'unclassified content')
        files = {'<winDocuments>/Fixture/Saves': {'tags': ['save']},
                 '<winDocuments>/Fixture/Workspace/**/*.*': {}}
        raw = {'decision': 'Processed', 'files': {
            str(path): {'bytes': path.stat().st_size, 'change': 'New'} for path in (save, unknown)}}
        result = self.provider._finish_game(appid, ('Fixture', ('Fixture',), files, {}), raw,
                                            None, (), {}, {}, ())
        self.assertEqual(result.state, 'found')
        self.assertTrue(result.review)
        self.assertEqual((result.native_count, result.unresolved_count), (2, 1))
        self.assertEqual([file.path for file in result.files], [str(save)])
        archive = self.root / 'fixture.zip'
        with ZipFile(archive, 'w') as payload:
            payload.writestr('demo.lua', b'-- evidence')
        manager = Manager(self.root / 'data')
        self.addCleanup(manager.close)
        game = manager.import_resource(archive, game_name='Fixture').game_id
        manager.link_steam(game, SteamGame(appid, en_name='Fixture'))
        manager.saves.set_root(str(self.root / 'backups'))
        manager.saves.apply_discovery(game, appid, result, result.paths)
        backup = manager.saves.backup(game, lambda _: STOPPED, discovery=result, rescan=lambda: result)
        self.assertEqual(backup.status, 'partial')
        self.assertEqual(len(backup.paths), 1)
        bundle = validate_bundle(Path(backup.paths[0]))
        self.assertEqual([item['relative'] for item in bundle['files']], ['slot01.sav'])
        self.assertEqual(manager.saves.backups(game)[0]['file_count'], 1)
        with self.assertRaises(SaveConflict):
            manager.saves.restore(game, bundle['id'], lambda _: STOPPED)
        save.unlink()
        self.assertEqual(manager.saves.restore(game, bundle['id'], lambda _: STOPPED), 1)
        self.assertEqual(save.read_bytes(), b'isolated save')
        self.assertEqual(unknown.read_bytes(), b'unclassified content')


if __name__ == '__main__':
    unittest.main()

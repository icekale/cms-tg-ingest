from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.config import MoveConfig
from app.media import strm


class InvalidShareStrmCleanupTests(unittest.TestCase):
    FACTS = {"own_share_code": "current", "own_share_receive_code": "abcd"}

    def _remove(self, dest: Path, facts: dict | None = None) -> int:
        return strm.remove_invalid_share_strms(
            dest,
            {**self.FACTS, "dest_path": str(dest), **(facts or {})},
            library_roots=[dest.parent],
        )

    def test_removes_only_current_share_strms_and_preserves_everything_else(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "Show"
            season = dest / "Season 01"
            season.mkdir(parents=True)
            (season / "current.strm").write_text("https://cms/s/current_abcd_episode.mkv", encoding="utf-8")
            (season / "other-extract.strm").write_text("https://cms/s/current_efgh_episode.mkv", encoding="utf-8")
            (season / "other-share.strm").write_text("https://cms/s/another_abcd_episode.mkv", encoding="utf-8")
            poster = season / "poster.jpg"
            poster.write_bytes(b"poster")
            link_target = season / "current.strm"
            link = dest / "current-link.strm"
            if hasattr(os, "symlink"):
                os.symlink(link_target, link)

            removed = self._remove(dest)

            self.assertEqual(removed, 1)
            self.assertFalse((season / "current.strm").exists())
            self.assertTrue((season / "other-extract.strm").is_file())
            self.assertTrue((season / "other-share.strm").is_file())
            self.assertEqual(poster.read_bytes(), b"poster")
            self.assertTrue(dest.is_dir())
            if hasattr(os, "symlink"):
                self.assertTrue(link.is_symlink())

    def test_removes_empty_season_but_keeps_media_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "Show"
            season = dest / "Season 01"
            season.mkdir(parents=True)
            (season / "episode.strm").write_text("https://cms/s/current_abcd_episode.mkv", encoding="utf-8")

            self.assertEqual(self._remove(dest), 1)
            self.assertTrue(dest.is_dir())
            self.assertFalse(season.exists())

    def test_requires_complete_identity_and_rejects_destination_fact_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "Show"
            dest.mkdir()
            with self.assertRaises(ValueError):
                strm.remove_invalid_share_strms(dest, {"own_share_code": "current"})
            with self.assertRaises(strm.UnsafeMediaPathError):
                strm.remove_invalid_share_strms(dest, {**self.FACTS, "dest_path": str(dest / "other")})
            self.assertTrue(dest.is_dir())

    def test_rejects_filesystem_root_and_destination_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            library = root / "library"
            library.mkdir()
            own = library / "own.strm"
            own.write_text("https://cms/s/current_abcd_episode.mkv", encoding="utf-8")
            filesystem_root = Path(library.anchor)
            with self.assertRaises(strm.UnsafeMediaPathError):
                strm.remove_invalid_share_strms(
                    filesystem_root,
                    {**self.FACTS, "dest_path": str(filesystem_root)},
                )
            if hasattr(os, "symlink"):
                outside = root / "outside"
                outside.mkdir()
                (outside / "own.strm").write_text("https://cms/s/current_abcd_episode.mkv", encoding="utf-8")
                link = root / "linked-library"
                os.symlink(outside, link, target_is_directory=True)
                with self.assertRaises(strm.UnsafeMediaPathError):
                    self._remove(link)
                self.assertTrue((outside / "own.strm").exists())

    def test_library_root_is_rejected_but_its_strict_child_is_allowed(self):
        with tempfile.TemporaryDirectory() as tmp:
            library = Path(tmp) / "library"
            media = library / "Show"
            media.mkdir(parents=True)
            (media / "episode.strm").write_text("https://cms/s/current_abcd_episode.mkv", encoding="utf-8")
            facts = {**self.FACTS, "dest_path": str(library)}
            with self.assertRaises(strm.UnsafeMediaPathError):
                strm.remove_invalid_share_strms(library, facts, library_roots=[library])

            self.assertEqual(
                strm.remove_invalid_share_strms(media, {**facts, "dest_path": str(media)}, library_roots=[library]),
                1,
            )
            self.assertTrue(library.is_dir())

    def test_marker_outside_playback_route_does_not_prove_ownership(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "Show"
            dest.mkdir()
            fixtures = {
                "query.strm": "https://cms/s/another_zz_other.mkv?note=/s/current_abcd_fake.mkv",
                "direct.strm": "https://cms/d/current_abcd_fake.mkv",
                "playlist.strm": "https://cms/s/current_abcd_first.mkv\nhttps://cms/s/current_abcd_second.mkv",
            }
            for name, text in fixtures.items():
                (dest / name).write_text(text, encoding="utf-8")

            self.assertEqual(self._remove(dest), 0)
            self.assertEqual({path.name for path in dest.iterdir()}, set(fixtures))

    def test_walk_and_read_errors_are_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "Show"
            dest.mkdir()
            (dest / "episode.strm").write_text("https://cms/s/current_abcd_episode.mkv", encoding="utf-8")
            with patch("app.media.strm.os.fwalk", side_effect=PermissionError("walk denied")):
                with self.assertRaisesRegex(PermissionError, "walk denied"):
                    self._remove(dest)
            with patch("app.media.strm.os.open", side_effect=PermissionError("read denied")):
                with self.assertRaisesRegex(PermissionError, "read denied"):
                    self._remove(dest)
            self.assertTrue((dest / "episode.strm").exists())


class MaintenanceCommandGenerationTests(unittest.TestCase):
    def test_missing_destination_restore_can_be_queued_again_after_task_update(self):
        class Store:
            def __init__(self, dest: Path):
                self.dest = dest
                self.updated_at = 10.0
                self.commands: dict[str, dict] = {}

            def missing_self_share_library_candidates(self, limit=50, offset=0):
                return [{
                    "id": 7,
                    "dest_path": str(self.dest),
                    "updated_at": self.updated_at,
                }]

            def enqueue_command(self, task_id, command_type, payload, *, idempotency_key, **kwargs):
                self.commands.setdefault(idempotency_key, payload)

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "library" / "Show"
            store = Store(dest)

            self.assertEqual(strm.enqueue_missing_self_share_restores(store), 1)
            first_keys = set(store.commands)
            store.updated_at = 20.0
            self.assertEqual(strm.enqueue_missing_self_share_restores(store), 1)

            self.assertEqual(len(store.commands), 2)
            self.assertNotEqual(first_keys, set(store.commands))

    def test_stranded_move_repair_can_be_queued_again_after_task_update(self):
        class Store:
            def __init__(self):
                self.updated_at = 10.0
                self.commands: dict[str, dict] = {}

            def list_self_share_move_candidates(self, limit=50):
                return [{
                    "id": 8,
                    "own_share_file_name": "Show",
                    "category_final": "TV",
                    "move_status": "pending",
                    "updated_at": self.updated_at,
                }]

            def enqueue_command(self, task_id, command_type, payload, *, idempotency_key, **kwargs):
                self.commands.setdefault(idempotency_key, payload)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_root = root / "share"
            source = source_root / "Show"
            source.mkdir(parents=True)
            (source / "episode.strm").write_text("https://cms/s/current_abcd_episode.mkv", encoding="utf-8")
            store = Store()
            config = MoveConfig(source_roots=[source_root], library_roots={"TV": root / "library"})

            self.assertEqual(strm.enqueue_stranded_self_share_repairs(store, config), 1)
            first_keys = set(store.commands)
            store.updated_at = 20.0
            self.assertEqual(strm.enqueue_stranded_self_share_repairs(store, config), 1)

            self.assertEqual(len(store.commands), 2)
            self.assertNotEqual(first_keys, set(store.commands))


class RestoreSyncWaitTests(unittest.TestCase):
    def test_restore_claim_timestamp_takes_precedence_with_legacy_fallback(self):
        row = {"workflow_phase": "restore_share_sync_submitted", "updated_at": 1, "restore_sync_claimed_at": 95}

        self.assertTrue(strm._restore_sync_is_waiting(row, now=100))
        self.assertFalse(strm._restore_sync_is_waiting(row, now=200))
        legacy = {"workflow_phase": row["workflow_phase"], "updated_at": 95}
        self.assertTrue(strm._restore_sync_is_waiting(legacy, now=100))
        self.assertTrue(
            strm._restore_sync_is_waiting({**row, "updated_at": 95, "restore_sync_claimed_at": 0}, now=100)
        )


class StrmDirectoryRegressionTests(unittest.TestCase):
    def test_mixed_direct_and_share_source_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "Show-[tmdb=123]"
            source.mkdir()
            (source / "episode.strm").write_text("https://cms/s/current_abcd_episode.mkv", encoding="utf-8")
            (source / "trailer.strm").write_text("https://cms/d/direct/trailer.mkv", encoding="utf-8")
            row = {
                "workflow_mode": "self_share_sync",
                "own_share_code": "current",
                "own_share_receive_code": "abcd",
                "recognition_json": '{"tmdb_id":"123"}',
            }

            issue = strm.validate_self_share_strm_source(source, row)

            self.assertIn("发现直链 STRM", issue)

    def test_required_single_file_semantics_ignore_other_direct_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "Show-[tmdb=123]"
            dest.mkdir()
            (dest / "episode.strm").write_text("https://cms/s/current_abcd_episode.mkv", encoding="utf-8")
            (dest / "trailer.strm").write_text("https://cms/d/direct/trailer.mkv", encoding="utf-8")
            row = {
                "workflow_mode": "self_share_sync",
                "own_share_code": "current",
                "own_share_receive_code": "abcd",
                "recognition_json": '{"tmdb_id":"123"}',
            }

            self.assertEqual(strm.validate_self_share_strm_destination(dest, row, "episode.strm"), "")
            self.assertIn("发现直链 STRM", strm.validate_self_share_strm_destination(dest, row))

    def test_finds_show_root_for_multiple_season_directories(self):
        with tempfile.TemporaryDirectory() as tmp:
            source_root = Path(tmp) / "source"
            show = source_root / "Example Show-[tmdb=123]"
            for season in ("Season 01", "Season 12"):
                directory = show / season
                directory.mkdir(parents=True)
                (directory / f"{season}.strm").write_text("https://cms/s/x", encoding="utf-8")
            config = MoveConfig(source_roots=[source_root], library_roots={})

            found = strm.find_strm_source_dir(config, {"title": "Example Show", "tmdb_id": "123"})

            self.assertEqual(found, show.resolve())

    def test_recent_library_scan_walks_once_and_groups_all_seasons_at_show_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            library = Path(tmp) / "library"
            show = library / "Example Show-[tmdb=123]"
            for season in ("Season 01", "Season 12"):
                directory = show / season
                directory.mkdir(parents=True)
                (directory / f"{season}.strm").write_text("x", encoding="utf-8")
            config = MoveConfig(source_roots=[], library_roots={"TV": library})
            real_walk = os.walk
            walks = []

            def counted_walk(path, *args, **kwargs):
                walks.append(Path(path))
                yield from real_walk(path, *args, **kwargs)

            with patch("app.media.strm.os.walk", side_effect=counted_walk):
                found = strm.find_recent_library_strm_source_dir(
                    config,
                    {"created_at": 0},
                    {"title": "Example Show", "tmdb_id": "123"},
                )

            self.assertEqual(found, (show.resolve(), "TV"))
            self.assertEqual(walks, [library.resolve()])


if __name__ == "__main__":
    unittest.main()

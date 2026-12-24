from __future__ import annotations

import contextlib
import copy
import dataclasses
import hashlib
import importlib.util
import io
import itertools
import json
import os
import re
import sys
import tempfile
import unittest
from collections.abc import Callable
from pathlib import Path
from unittest import mock


MODULE_PATH = Path(__file__).parents[1] / "scripts" / "backup-storage.py"
SPEC = importlib.util.spec_from_file_location("backup_storage", MODULE_PATH)
if SPEC is None or SPEC.loader is None:
    raise RuntimeError("Could not load backup-storage.py")
backup_storage = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = backup_storage
SPEC.loader.exec_module(backup_storage)


SUPABASE = backup_storage.Provider(
    "Supabase", "supabase", {"documents": "documents", "imports": "imports"}
)
S3 = backup_storage.Provider(
    "S3", "aws", {"documents": "s3-documents", "imports": "s3-imports"}
)
BUCKETS = (
    "documents",
    "imports",
    "import-uploads",
    "public_assets",
    "agip-padron-archives",
)


def settings() -> backup_storage.Settings:
    return backup_storage.Settings(
        rclone="rclone",
        providers=(SUPABASE,),
        destination_remote="r2",
        destination_bucket="private-bucket",
        destination_prefix="storage/v1",
        buckets=("documents",),
        temp_dir=Path("/tmp"),
        batch_size=2,
        transfers=32,
        checkers=64,
    )


def backup_key(bucket: str, seed: str) -> str:
    path_hash = seed[0] * 64
    content_hash = seed[1] * 64
    return f"storage/v1/objects/{bucket}/{path_hash[:2]}/{path_hash}/{content_hash}"


def source_item(path: str, md5: str, size: int = 10) -> dict[str, object]:
    return {
        "Path": path,
        "Size": size,
        "ModTime": "2026-07-18T12:00:00Z",
        "MimeType": "application/pdf",
        "Hashes": {"md5": md5},
    }


def manifest_item(path: str, md5: str, key: str, size: int = 10) -> dict[str, object]:
    return {
        "path": path,
        "size": size,
        "mod_time": "2026-07-18T12:00:00Z",
        "source_md5": md5,
        "mime_type": "application/pdf",
        "backup_key": key,
    }


class BackupStorageTests(unittest.TestCase):
    def setUp(self) -> None:
        # These tests fake rclone. TwoProviderTests covers the check itself.
        verify = mock.patch.object(backup_storage, "verify_backup")
        verify.start()
        self.addCleanup(verify.stop)

    def test_valid_backup_key_accepts_only_hashed_private_keys(self) -> None:
        config = settings()
        valid = backup_key("documents", "ab")

        self.assertTrue(
            backup_storage.is_valid_backup_key(config, "documents", valid)
        )
        self.assertFalse(
            backup_storage.is_valid_backup_key(
                config,
                "documents",
                "storage/v1/objects/documents/org/customer/invoice.pdf",
            )
        )

    def test_execute_reuses_unchanged_and_versions_changed_objects(self) -> None:
        config = settings()
        unchanged_key = backup_key("documents", "ab")
        changed_key = backup_key("documents", "cd")
        new_key = backup_key("documents", "ef")
        previous_manifest = {
            "version": 1,
            "buckets": {
                "documents": {
                    "objects": [
                        manifest_item("org/one/invoice.pdf", "same", unchanged_key),
                        manifest_item("org/two/invoice.pdf", "old", backup_key("documents", "ac")),
                        manifest_item("org/deleted/invoice.pdf", "gone", backup_key("documents", "bd")),
                    ]
                }
            },
        }
        source = [
            source_item("org/one/invoice.pdf", "same"),
            source_item("org/two/invoice.pdf", "changed"),
            source_item("org/new/invoice.pdf", "new"),
        ]
        uploaded_manifest: dict[str, object] = {}

        def capture_manifest(
            _settings: backup_storage.Settings, manifest: dict[str, object]
        ) -> str:
            uploaded_manifest.update(manifest)
            return "digest"

        with (
            mock.patch.object(
                backup_storage, "load_latest_manifest", return_value=previous_manifest
            ),
            mock.patch.object(
                backup_storage,
                "list_destination_objects",
                return_value={unchanged_key},
            ),
            mock.patch.object(
                backup_storage,
                "run_rclone",
                return_value=json.dumps(source).encode("utf-8"),
            ),
            mock.patch.object(
                backup_storage,
                "backup_changed_objects",
                return_value={
                    "org/two/invoice.pdf": (changed_key, 10),
                    "org/new/invoice.pdf": (new_key, 20),
                },
            ) as changed,
            mock.patch.object(
                backup_storage, "upload_manifest", side_effect=capture_manifest
            ),
        ):
            summary = backup_storage.execute(config)

        self.assertEqual(changed.call_count, 1)
        self.assertEqual(
            summary["documents"],
            {
                "scanned": 3,
                "reused": 1,
                "uploaded": 2,
                "uploaded_bytes": 30,
                "deleted_since_previous": 1,
            },
        )
        entries = uploaded_manifest["buckets"]["documents"]["objects"]
        self.assertEqual(len(entries), 3)
        self.assertEqual(
            {entry["backup_key"] for entry in entries},
            {unchanged_key, changed_key, new_key},
        )

    def test_execute_checkpoints_every_completed_batch(self) -> None:
        config = settings()
        source = [
            source_item(f"org/private-{index}.pdf", f"md5-{index}")
            for index in range(5)
        ]
        keys = {
            item["Path"]: backup_key("documents", seed)
            for item, seed in zip(source, ("ab", "cd", "ef", "01", "23"))
        }
        checkpoints: list[dict[str, object]] = []

        def back_up_batch(
            _settings: backup_storage.Settings,
            _provider: backup_storage.Provider,
            _bucket: str,
            batch: list[dict[str, object]],
            _destination_objects: set[str],
        ) -> dict[str, tuple[str, int]]:
            return {item["Path"]: (keys[item["Path"]], 10) for item in batch}

        def capture_checkpoint(
            _settings: backup_storage.Settings, manifest: dict[str, object]
        ) -> str:
            checkpoints.append(copy.deepcopy(manifest))
            return "digest"

        with (
            mock.patch.object(backup_storage, "load_latest_manifest", return_value=None),
            mock.patch.object(
                backup_storage, "list_destination_objects", return_value=set()
            ),
            mock.patch.object(
                backup_storage,
                "run_rclone",
                return_value=json.dumps(source).encode("utf-8"),
            ),
            mock.patch.object(
                backup_storage,
                "backup_changed_objects",
                side_effect=back_up_batch,
            ) as changed,
            mock.patch.object(
                backup_storage, "upload_manifest", side_effect=capture_checkpoint
            ),
            contextlib.redirect_stdout(io.StringIO()) as stdout,
        ):
            backup_storage.execute(config)

        self.assertEqual(
            [len(call.args[3]) for call in changed.call_args_list],
            [2, 2, 1],
        )
        self.assertEqual(
            [checkpoint["complete"] for checkpoint in checkpoints],
            [False, False, False, True],
        )
        self.assertEqual(
            [
                len(checkpoint["buckets"]["documents"]["objects"])
                for checkpoint in checkpoints
            ],
            [2, 4, 5, 5],
        )
        self.assertIn("documents 100%", stdout.getvalue())
        for item in source:
            self.assertNotIn(item["Path"], stdout.getvalue())

    def test_interrupted_run_resumes_from_last_checkpoint(self) -> None:
        config = settings()
        source = [
            source_item(f"org/private-{index}.pdf", f"md5-{index}")
            for index in range(4)
        ]
        keys = {
            item["Path"]: backup_key("documents", seed)
            for item, seed in zip(source, ("ab", "cd", "ef", "01"))
        }
        checkpoints: list[dict[str, object]] = []
        first_run_batches = 0

        def interrupt_second_batch(
            _settings: backup_storage.Settings,
            _provider: backup_storage.Provider,
            _bucket: str,
            batch: list[dict[str, object]],
            _destination_objects: set[str],
        ) -> dict[str, tuple[str, int]]:
            nonlocal first_run_batches
            first_run_batches += 1
            if first_run_batches == 2:
                raise backup_storage.BackupError("interrupted")
            return {item["Path"]: (keys[item["Path"]], 10) for item in batch}

        def capture_checkpoint(
            _settings: backup_storage.Settings, manifest: dict[str, object]
        ) -> str:
            checkpoints.append(copy.deepcopy(manifest))
            return "digest"

        with (
            mock.patch.object(backup_storage, "load_latest_manifest", return_value=None),
            mock.patch.object(
                backup_storage, "list_destination_objects", return_value=set()
            ),
            mock.patch.object(
                backup_storage,
                "run_rclone",
                return_value=json.dumps(source).encode("utf-8"),
            ),
            mock.patch.object(
                backup_storage,
                "backup_changed_objects",
                side_effect=interrupt_second_batch,
            ),
            mock.patch.object(
                backup_storage, "upload_manifest", side_effect=capture_checkpoint
            ),
        ):
            with self.assertRaises(backup_storage.BackupError):
                backup_storage.execute(config)

        self.assertEqual(len(checkpoints), 1)
        self.assertFalse(checkpoints[0]["complete"])
        checkpoint_keys = {
            entry["backup_key"]
            for entry in checkpoints[0]["buckets"]["documents"]["objects"]
        }
        self.assertEqual(
            checkpoint_keys,
            {keys[source[0]["Path"]], keys[source[1]["Path"]]},
        )

        resumed_batches: list[list[str]] = []

        def back_up_remaining(
            _settings: backup_storage.Settings,
            _provider: backup_storage.Provider,
            _bucket: str,
            batch: list[dict[str, object]],
            _destination_objects: set[str],
        ) -> dict[str, tuple[str, int]]:
            resumed_batches.append([item["Path"] for item in batch])
            return {item["Path"]: (keys[item["Path"]], 10) for item in batch}

        with (
            mock.patch.object(
                backup_storage,
                "load_latest_manifest",
                return_value=checkpoints[0],
            ),
            mock.patch.object(
                backup_storage,
                "list_destination_objects",
                return_value=set(checkpoint_keys),
            ),
            mock.patch.object(
                backup_storage,
                "run_rclone",
                return_value=json.dumps(source).encode("utf-8"),
            ),
            mock.patch.object(
                backup_storage,
                "backup_changed_objects",
                side_effect=back_up_remaining,
            ),
            mock.patch.object(backup_storage, "upload_manifest", return_value="digest"),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            summary = backup_storage.execute(config)

        self.assertEqual(
            resumed_batches,
            [[source[2]["Path"], source[3]["Path"]]],
        )
        self.assertEqual(summary["documents"]["reused"], 2)
        self.assertEqual(summary["documents"]["uploaded"], 2)

    def test_checkpoint_manifests_use_unique_immutable_keys(self) -> None:
        config = settings()
        manifest = {
            "version": 1,
            "created_at": "20260720T120000000000Z",
            "complete": False,
            "buckets": {},
        }
        first = backup_storage.datetime(
            2026,
            7,
            20,
            12,
            0,
            0,
            1,
            tzinfo=backup_storage.timezone.utc,
        )
        second = first.replace(microsecond=2)

        with mock.patch.object(backup_storage, "datetime") as current_datetime:
            current_datetime.now.side_effect = (first, second)
            with mock.patch.object(
                backup_storage, "run_rclone", return_value=b""
            ) as run:
                backup_storage.upload_manifest(config, manifest)
                backup_storage.upload_manifest(config, manifest)

        first_arguments = run.call_args_list[0].args[1]
        second_arguments = run.call_args_list[1].args[1]
        self.assertIn("--immutable", first_arguments)
        self.assertNotEqual(first_arguments[-1], second_arguments[-1])
        self.assertIn("storage-manifest_20260720T120000000001Z_", first_arguments[-1])
        self.assertIn("storage-manifest_20260720T120000000002Z_", second_arguments[-1])

    def test_source_inventory_avoids_per_object_requests(self) -> None:
        config = settings()
        key = backup_key("documents", "ab")
        previous_manifest = {
            "version": 1,
            "buckets": {
                "documents": {
                    "objects": [manifest_item("org/one/invoice.pdf", "same", key)]
                }
            },
        }
        listed = source_item("org/one/invoice.pdf", "same")
        del listed["MimeType"]
        uploaded_manifest: dict[str, object] = {}

        def capture_manifest(
            _settings: backup_storage.Settings, manifest: dict[str, object]
        ) -> str:
            uploaded_manifest.update(manifest)
            return "digest"

        with (
            mock.patch.object(
                backup_storage, "load_latest_manifest", return_value=previous_manifest
            ),
            mock.patch.object(
                backup_storage, "list_destination_objects", return_value={key}
            ),
            mock.patch.object(
                backup_storage,
                "run_rclone",
                return_value=json.dumps([listed]).encode("utf-8"),
            ) as run,
            mock.patch.object(
                backup_storage, "upload_manifest", side_effect=capture_manifest
            ),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            backup_storage.execute(config)

        listing_arguments = run.call_args_list[0].args[1]
        self.assertEqual(listing_arguments[0], "lsjson")
        for flag in ("--hash", "--fast-list", "--no-mimetype", "--use-server-modtime"):
            self.assertIn(flag, listing_arguments)
        entries = uploaded_manifest["buckets"]["documents"]["objects"]
        self.assertEqual(entries[0]["mime_type"], "application/pdf")

    def test_public_error_output_never_contains_customer_path(self) -> None:
        sensitive_path = "org/customer-name/private-import.xlsx"
        stderr = io.StringIO()

        with (
            mock.patch.object(
                backup_storage.Settings, "from_environment", return_value=settings()
            ),
            mock.patch.object(
                backup_storage, "execute", side_effect=RuntimeError(sensitive_path)
            ),
            contextlib.redirect_stderr(stderr),
        ):
            result = backup_storage.main()

        self.assertEqual(result, 1)
        self.assertNotIn(sensitive_path, stderr.getvalue())
        self.assertIn("Reference:", stderr.getvalue())

    def test_settings_rejects_untrusted_bucket_names(self) -> None:
        environment = {
            "R2_BUCKET": "private-bucket",
            "RUNNER_TEMP": "/tmp",
            "AWS_STORAGE_BUCKETS": "{}",
            "STORAGE_BUCKETS": "documents,$(unsafe)",
        }
        with mock.patch.dict(os.environ, environment, clear=True):
            with self.assertRaises(backup_storage.BackupError):
                backup_storage.Settings.from_environment()

    def test_settings_rejects_invalid_parallelism(self) -> None:
        environment = {
            "R2_BUCKET": "private-bucket",
            "RUNNER_TEMP": "/tmp",
            "AWS_STORAGE_BUCKETS": json.dumps(
                {name: f"s3-{index}" for index, name in enumerate(BUCKETS)}
            ),
            "STORAGE_BATCH_SIZE": "0",
            "STORAGE_TRANSFERS": "32",
            "STORAGE_CHECKERS": "64",
        }
        with mock.patch.dict(os.environ, environment, clear=True):
            with self.assertRaises(backup_storage.BackupError):
                backup_storage.Settings.from_environment()

    def test_source_paths_cannot_escape_the_private_temp_directory(self) -> None:
        for unsafe_path in (
            "../customer.pdf",
            "/absolute/customer.pdf",
            "org//customer.pdf",
            "org/./customer.pdf",
            "org/customer\nname.pdf",
        ):
            with self.subTest(path=unsafe_path):
                with self.assertRaises(backup_storage.BackupError):
                    backup_storage.validate_source_item(
                        source_item(unsafe_path, "hash")
                    )


class FakeRclone:
    """Keeps files in memory and answers the rclone commands that we use."""

    def __init__(self, files: dict[str, dict[str, bytes]]) -> None:
        # Remote and bucket, such as "aws:s3-documents", to its files.
        self.files = files
        self.unreadable: set[str] = set()
        self.uploads: list[str] = []
        self.downloads: list[str] = []
        self.mod_time = "2026-12-23T12:00:00Z"
        self.after_copy: Callable[[], None] = lambda: None

    def find(self, location: str) -> tuple[str, str]:
        root = next(name for name in self.files if f"{location}/".startswith(f"{name}/"))
        return root, location.removeprefix(root).strip("/")

    def item(self, path: str, content: bytes) -> dict[str, object]:
        return {
            "Path": path,
            "Name": path.rsplit("/", 1)[-1],
            "Size": len(content),
            "ModTime": self.mod_time,
            "Hashes": {"md5": hashlib.md5(content).hexdigest()},
        }

    def __call__(
        self,
        _settings: backup_storage.Settings,
        arguments: list[str],
        *,
        allow_missing: bool = False,
    ) -> bytes:
        command, target = arguments[0], arguments[-1]
        if command in ("lsjson", "lsf"):
            root, prefix = self.find(target)
            if root in self.unreadable:
                raise backup_storage.BackupError("unreadable")
            found = {
                path.removeprefix(prefix).lstrip("/") or path.rsplit("/", 1)[-1]: content
                for path, content in self.files[root].items()
                if f"{path}/".startswith(f"{prefix}/" if prefix else "")
            }
            if command == "lsf":
                return "\n".join(found).encode()
            return json.dumps([self.item(*entry) for entry in found.items()]).encode()

        source = arguments[-2]
        if command == "copyto" and ":" in source:
            root, path = self.find(source)
            if path in self.files[root]:
                Path(target).write_bytes(self.files[root][path])
            elif not allow_missing:
                raise backup_storage.BackupError("missing")
        elif command == "copyto":
            root, path = self.find(target)
            self.files[root][path] = Path(source).read_bytes()
        elif ":" in source:
            root, _ = self.find(source)
            names = Path(arguments[arguments.index("--files-from-raw") + 1])
            for path in names.read_text().splitlines():
                local = Path(target) / path
                local.parent.mkdir(parents=True, exist_ok=True)
                local.write_bytes(self.files[root][path])
                self.downloads.append(path)
        else:
            root, prefix = self.find(target)
            for local in sorted(Path(source).rglob("*")):
                if local.is_file():
                    key = f"{prefix}/{local.relative_to(source)}"
                    self.uploads.append(key)
                    self.files[root][key] = local.read_bytes()
            self.after_copy()
        return b""


class TwoProviderTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.config = dataclasses.replace(
            settings(),
            providers=(SUPABASE, S3),
            buckets=("documents", "imports"),
            temp_dir=Path(directory.name),
        )
        self.supabase: dict[str, bytes] = {}
        self.s3: dict[str, bytes] = {}
        self.imports: dict[str, bytes] = {}
        self.s3_imports: dict[str, bytes] = {}
        self.r2: dict[str, bytes] = {}
        self.rclone = FakeRclone(
            {
                "supabase:documents": self.supabase,
                "supabase:imports": self.imports,
                "aws:s3-documents": self.s3,
                "aws:s3-imports": self.s3_imports,
                "r2:private-bucket": self.r2,
            }
        )

    def run_backup(self) -> str:
        self.rclone.uploads.clear()
        self.rclone.downloads.clear()
        with (
            mock.patch.object(backup_storage, "run_rclone", self.rclone),
            contextlib.redirect_stdout(io.StringIO()) as stdout,
        ):
            backup_storage.execute(self.config)
        return stdout.getvalue()

    def restored(self, bucket: str) -> dict[str, bytes]:
        with mock.patch.object(backup_storage, "run_rclone", self.rclone):
            manifest = backup_storage.load_latest_manifest(self.config)
        assert manifest is not None
        self.assertTrue(manifest["complete"])
        return {
            entry["path"]: self.r2[entry["backup_key"]]
            for entry in manifest["buckets"][bucket]["objects"]
        }

    def test_backs_up_both_providers_and_prefers_s3(self) -> None:
        self.supabase.update({"org/old.pdf": b"old", "org/both.pdf": b"stale"})
        self.s3.update({"org/new.pdf": b"new", "org/both.pdf": b"current"})

        output = self.run_backup()

        self.assertEqual(
            self.restored("documents"),
            {"org/old.pdf": b"old", "org/new.pdf": b"new", "org/both.pdf": b"current"},
        )
        self.assertNotIn(b"stale", self.r2.values())
        for private in ("org/", "s3-documents"):
            self.assertNotIn(private, output)
            self.assertFalse([key for key in self.r2 if private in key])
        # The empty bucket passes too.
        for bucket in self.config.buckets:
            self.assertIn(f"Storage backup verified: {bucket}.", output)

    def test_log_does_not_depend_on_the_number_or_size_of_files(self) -> None:
        def log() -> str:
            # Durations are the only numbers that may differ between runs.
            return re.sub(r" in \d+s\.", " in Ns.", self.run_backup())

        self.config = dataclasses.replace(self.config, batch_size=100)
        self.supabase["org/0.pdf"] = b"a"
        self.s3["org/s0.pdf"] = b"a"
        few = log()
        for index in range(1, 38):
            self.supabase[f"org/{index}.pdf"] = b"larger content"
            self.s3[f"org/s{index}.pdf"] = b"larger content"
        self.assertEqual(log(), few)

    def test_does_not_copy_a_file_again_when_it_moves_to_s3(self) -> None:
        self.supabase["org/file.pdf"] = b"same"
        self.run_backup()
        self.assertEqual(len(self.rclone.uploads), 1)

        self.s3["org/file.pdf"] = b"same"
        self.rclone.mod_time = "2026-12-24T12:00:00Z"
        self.run_backup()
        self.assertEqual(self.rclone.downloads, [])
        self.assertEqual(self.rclone.uploads, [])

        del self.supabase["org/file.pdf"]
        self.run_backup()
        self.assertEqual(self.rclone.uploads, [])
        self.assertEqual(self.restored("documents"), {"org/file.pdf": b"same"})

    def test_entries_without_an_md5_are_reused_by_date_and_gain_one(self) -> None:
        # Every manifest written before the MD5 was read correctly.
        source = source_item("org/file.pdf", "abc")
        entry = manifest_item("org/file.pdf", "", backup_key("documents", "ab"))
        self.assertTrue(backup_storage.is_unchanged(source, entry))
        self.assertFalse(
            backup_storage.is_unchanged({**source, "ModTime": "later"}, entry)
        )
        updated = backup_storage.create_manifest_entry(source, entry["backup_key"])
        self.assertTrue(
            backup_storage.is_unchanged({**source, "ModTime": "later"}, updated)
        )

    def test_skips_temporary_copies_in_their_bucket_only(self) -> None:
        for files in (self.supabase, self.s3, self.imports, self.s3_imports):
            files.update({"pending-uploads/a": b"a", "_storage-copy/b": b"b"})
        self.run_backup()
        self.assertEqual(set(self.restored("documents")), {"_storage-copy/b"})
        self.assertEqual(set(self.restored("imports")), {"pending-uploads/a"})

    def test_fails_when_either_provider_cannot_be_read(self) -> None:
        for root in ("supabase:documents", "aws:s3-documents"):
            with self.subTest(root=root):
                self.rclone.unreadable = {root}
                with self.assertRaises(backup_storage.BackupError):
                    self.run_backup()

    def test_fails_when_the_copy_in_r2_is_missing_or_corrupt(self) -> None:
        def corrupt() -> None:
            self.r2[self.rclone.uploads[-1]] = b"garbage"

        def lose() -> None:
            del self.r2[self.rclone.uploads[-1]]

        for damage, files in itertools.product(
            (corrupt, lose), (self.supabase, self.s3)
        ):
            with self.subTest(damage=damage.__name__, in_s3=files is self.s3):
                self.r2.clear()
                self.supabase.clear()
                self.s3.clear()
                files["org/file.pdf"] = b"content"
                self.rclone.after_copy = damage
                with self.assertRaises(backup_storage.BackupError):
                    self.run_backup()

    def verify(self, entry: dict[str, object]) -> None:
        with mock.patch.object(backup_storage, "run_rclone", self.rclone):
            backup_storage.verify_backup(self.config, S3, "documents", [entry])

    def test_fails_when_the_copy_in_r2_differs_from_its_source(self) -> None:
        # The listing reports the hash of the file that the provider has now, so
        # the entry says that the wrong bytes in R2 came from this same file.
        self.s3["org/file.pdf"] = b"right"
        content_hash = hashlib.sha256(b"wrong").hexdigest()
        key = f"storage/v1/objects/documents/aa/{'a' * 64}/{content_hash}"
        self.r2[key] = b"wrong"
        entry = manifest_item(
            "org/file.pdf", hashlib.md5(b"right").hexdigest(), key, size=5
        )
        with self.assertRaisesRegex(backup_storage.BackupError, "differs"):
            self.verify(entry)

    def test_checks_another_file_when_one_changes_after_the_listing(self) -> None:
        for change in ("replaced", "deleted"):
            with self.subTest(change=change):
                self.r2.clear()
                self.s3.clear()
                self.s3.update({"org/a.pdf": b"first", "org/b.pdf": b"stable"})

                def change_source() -> None:
                    if change == "replaced":
                        self.s3["org/a.pdf"] = b"other"
                    else:
                        del self.s3["org/a.pdf"]

                self.rclone.after_copy = change_source
                with mock.patch.object(
                    backup_storage.random, "sample", side_effect=lambda items, _: items
                ):
                    self.run_backup()

    def test_goes_on_when_the_only_file_is_deleted_during_the_run(self) -> None:
        self.s3["org/file.pdf"] = b"content"
        self.imports["org/import.csv"] = b"import"
        self.rclone.after_copy = self.s3.clear

        output = self.run_backup()

        self.assertIn("::warning::Every S3 file sampled in documents changed", output)
        self.assertNotIn("org/", output)
        self.assertEqual(self.restored("imports"), {"org/import.csv": b"import"})

    def test_settings_require_an_s3_bucket_for_every_bucket(self) -> None:
        names = {name: f"s3-{index}" for index, name in enumerate(BUCKETS)}
        environment = {"R2_BUCKET": "private-bucket", "RUNNER_TEMP": "/tmp"}

        with mock.patch.dict(
            os.environ,
            {**environment, "AWS_STORAGE_BUCKETS": json.dumps(names)},
            clear=True,
        ):
            loaded = backup_storage.Settings.from_environment()
        self.assertEqual(loaded.buckets, BUCKETS)
        self.assertEqual(
            [provider.location("documents", "a/b") for provider in loaded.providers],
            ["supabase:documents/a/b", "aws:s3-0/a/b"],
        )

        for invalid in (
            "",
            "not json",
            "[]",
            json.dumps({**names, "documents": ""}),
            json.dumps({**names, "documents": names["imports"]}),
            json.dumps({"documents": "s3-0"}),
        ):
            with self.subTest(value=invalid), mock.patch.dict(
                os.environ,
                {**environment, "AWS_STORAGE_BUCKETS": invalid},
                clear=True,
            ):
                with self.assertRaises(backup_storage.BackupError):
                    backup_storage.Settings.from_environment()


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Create a privacy-safe, incremental backup of Supabase Storage and S3 in R2.

Each bucket is read from both providers and stored under one name, so its
backup stays in the same place while its files move from Supabase to S3.

Object paths can contain customer identifiers and original filenames. They are
kept only inside an R2-hosted manifest; public workflow logs and R2 object keys
contain counts and cryptographic hashes only.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import random
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

MANIFEST_VERSION = 1
MANIFEST_PATTERN = re.compile(
    r"^storage-manifest_(\d{8}T\d{6}(?:\d{6})?Z)_([0-9a-f]{64})\.json\.gz$"
)

# S3 object listings carry size, ETag and LastModified but not rclone's mtime
# metadata or the content type. Without these flags rclone issues one HEAD
# request per object to read them, which made the documents inventory alone
# exceed the job timeout.
SOURCE_LISTING_FLAGS = ("--fast-list", "--no-mimetype", "--use-server-modtime")


DEFAULT_BUCKETS = "documents,imports,import-uploads,public_assets,agip-padron-archives"

# Temporary copies that the app makes. It also deletes them, so they are not
# customer files that a restore would need.
SKIPPED_PREFIXES = {
    "documents": "pending-uploads/",
    "imports": "_storage-copy/",
}

# A file can change between the listing and the check. Try up to this many.
VERIFY_CANDIDATES = 5


class BackupError(RuntimeError):
    """An intentionally redacted backup failure."""


@dataclass(frozen=True)
class Provider:
    """A place that files are read from."""

    label: str
    remote: str
    # Our bucket name to the provider's own name.
    bucket_names: dict[str, str]

    def location(self, bucket: str, path: str = "") -> str:
        suffix = f"/{path}" if path else ""
        return f"{self.remote}:{self.bucket_names[bucket]}{suffix}"


def parse_s3_bucket_names(raw: str, buckets: tuple[str, ...]) -> dict[str, str]:
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as error:
        raise BackupError("S3 bucket configuration is invalid") from error
    if (
        not isinstance(value, dict)
        or set(value) != set(buckets)
        or any(
            not isinstance(name, str)
            or not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", name)
            for name in value.values()
        )
        or len(set(value.values())) != len(value)
    ):
        raise BackupError("S3 bucket configuration is invalid")
    return value


@dataclass(frozen=True)
class Settings:
    rclone: str
    # In order of preference, lowest first: the last provider wins a path that
    # more than one has. The app also reads S3 first.
    providers: tuple[Provider, ...]
    destination_remote: str
    destination_bucket: str
    destination_prefix: str
    buckets: tuple[str, ...]
    temp_dir: Path
    batch_size: int
    transfers: int
    checkers: int

    @classmethod
    def from_environment(cls) -> "Settings":
        required = {
            "R2_BUCKET": os.environ.get("R2_BUCKET", ""),
            "RUNNER_TEMP": os.environ.get("RUNNER_TEMP", ""),
            "AWS_STORAGE_BUCKETS": os.environ.get("AWS_STORAGE_BUCKETS", ""),
        }
        missing = [name for name, value in required.items() if not value]
        if missing:
            raise BackupError("Required backup configuration is missing")

        buckets = tuple(
            bucket.strip()
            for bucket in os.environ.get("STORAGE_BUCKETS", DEFAULT_BUCKETS).split(",")
            if bucket.strip()
        )
        if not buckets or any(not re.fullmatch(r"[a-z0-9_-]+", item) for item in buckets):
            raise BackupError("Storage bucket configuration is invalid")

        prefix = os.environ.get("R2_STORAGE_PREFIX", "storage/v1").strip("/")
        if not prefix or not re.fullmatch(r"[a-zA-Z0-9/_-]+", prefix):
            raise BackupError("R2 storage prefix is invalid")

        def bounded_integer(name: str, default: int, maximum: int) -> int:
            raw = os.environ.get(name, str(default))
            try:
                value = int(raw)
            except ValueError as error:
                raise BackupError("Storage concurrency configuration is invalid") from error
            if value < 1 or value > maximum:
                raise BackupError("Storage concurrency configuration is invalid")
            return value

        return cls(
            rclone=os.environ.get("RCLONE_BIN", "rclone"),
            providers=(
                Provider("Supabase", "supabase", {name: name for name in buckets}),
                Provider(
                    "S3",
                    "aws",
                    parse_s3_bucket_names(required["AWS_STORAGE_BUCKETS"], buckets),
                ),
            ),
            destination_remote=os.environ.get("DESTINATION_REMOTE", "r2"),
            destination_bucket=required["R2_BUCKET"],
            destination_prefix=prefix,
            buckets=buckets,
            temp_dir=Path(required["RUNNER_TEMP"]),
            batch_size=bounded_integer("STORAGE_BATCH_SIZE", 2000, 10_000),
            transfers=bounded_integer("STORAGE_TRANSFERS", 32, 128),
            checkers=bounded_integer("STORAGE_CHECKERS", 64, 256),
        )

    def destination(self, path: str = "") -> str:
        suffix = f"/{path}" if path else ""
        return f"{self.destination_remote}:{self.destination_bucket}{suffix}"


def error_reference(error: BaseException) -> str:
    del error
    return secrets.token_hex(6)


def run_rclone(
    settings: Settings,
    arguments: list[str],
    *,
    allow_missing: bool = False,
) -> bytes:
    result = subprocess.run(
        [settings.rclone, *arguments],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if result.returncode == 0:
        return result.stdout
    if allow_missing and result.returncode == 3:
        return b""

    reference = hashlib.sha256(result.stderr).hexdigest()[:12]
    raise BackupError(f"rclone operation failed with reference {reference}")


def safe_json_list(raw: bytes) -> list[dict[str, Any]]:
    value = json.loads(raw.decode("utf-8"))
    if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
        raise BackupError("Unexpected object inventory format")
    return value


def source_md5(item: dict[str, Any]) -> str:
    hashes = item.get("Hashes")
    if not isinstance(hashes, dict):
        return ""
    # rclone names it "md5". It is absent for files uploaded in parts.
    md5 = hashes.get("md5", "")
    return md5.lower() if isinstance(md5, str) else ""


def is_unchanged(source: dict[str, Any], entry: dict[str, Any]) -> bool:
    """Compare a listed file with its manifest entry.

    A file that moves to another provider gets a new date, so the MD5 decides
    when both have one. Entries written before the manifest stored it have only
    the size and date.
    """
    if source["Size"] != entry["size"]:
        return False
    md5 = source_md5(source)
    entry_md5 = entry.get("source_md5")
    if md5 and entry_md5:
        return md5 == entry_md5
    return source["ModTime"] == entry["mod_time"]


def is_safe_source_path(path: Any) -> bool:
    return bool(
        isinstance(path, str)
        and path
        and "\0" not in path
        and "\n" not in path
        and "\r" not in path
        and not path.startswith("/")
        and all(part not in ("", ".", "..") for part in path.split("/"))
    )


def validate_source_item(item: dict[str, Any]) -> str:
    path = item.get("Path")
    if not is_safe_source_path(path):
        raise BackupError("Unexpected object path")
    if not isinstance(path, str):
        # Narrow the type for static analyzers; is_safe_source_path already
        # rejects every non-string value.
        raise BackupError("Unexpected object path")
    size = item.get("Size")
    if (
        not isinstance(size, int)
        or size < 0
        or not isinstance(item.get("ModTime"), str)
    ):
        raise BackupError("Unexpected object metadata")
    return path


def is_valid_backup_key(settings: Settings, bucket: str, value: Any) -> bool:
    if not isinstance(value, str):
        return False
    prefix = re.escape(f"{settings.destination_prefix}/objects/{bucket}/")
    return bool(
        re.fullmatch(
            rf"{prefix}[0-9a-f]{{2}}/[0-9a-f]{{64}}/[0-9a-f]{{64}}", value
        )
    )


def list_destination_objects(settings: Settings) -> set[str]:
    root = f"{settings.destination_prefix}/objects"
    raw = run_rclone(
        settings,
        ["lsf", "--recursive", "--files-only", "--fast-list", settings.destination(root)],
        allow_missing=True,
    )
    return {
        f"{root}/{line}"
        for line in raw.decode("utf-8").splitlines()
        if line
    }


def load_latest_manifest(settings: Settings) -> dict[str, Any] | None:
    manifest_root = f"{settings.destination_prefix}/manifests"
    raw = run_rclone(
        settings,
        ["lsjson", "--files-only", settings.destination(manifest_root)],
        allow_missing=True,
    )
    listed = safe_json_list(raw) if raw else []
    candidates: list[tuple[str, str]] = []
    for item in listed:
        name = item.get("Name")
        if not isinstance(name, str):
            continue
        match = MANIFEST_PATTERN.fullmatch(name)
        if match is None:
            continue
        timestamp = match.group(1).removesuffix("Z")
        base = timestamp[:15]
        fraction = timestamp[15:].ljust(6, "0")
        candidates.append((f"{base}{fraction}", name))
    candidates.sort()
    if not candidates:
        return None

    _, name = candidates[-1]
    match = MANIFEST_PATTERN.fullmatch(name)
    if match is None:
        raise BackupError("Manifest name validation failed")

    with tempfile.NamedTemporaryFile(
        prefix="storage-manifest-",
        suffix=".json.gz",
        dir=settings.temp_dir,
        delete=False,
    ) as temporary:
        local_path = Path(temporary.name)

    try:
        run_rclone(
            settings,
            ["copyto", settings.destination(f"{manifest_root}/{name}"), str(local_path)],
        )
        compressed = local_path.read_bytes()
        if hashlib.sha256(compressed).hexdigest() != match.group(2):
            raise BackupError("Manifest checksum validation failed")
        manifest = json.loads(gzip.decompress(compressed).decode("utf-8"))
    finally:
        local_path.unlink(missing_ok=True)

    if not isinstance(manifest, dict) or manifest.get("version") != MANIFEST_VERSION:
        raise BackupError("Unsupported storage manifest")
    return manifest


def previous_bucket_map(
    settings: Settings,
    manifest: dict[str, Any] | None,
    bucket: str,
) -> dict[str, dict[str, Any]]:
    if manifest is None:
        return {}
    buckets = manifest.get("buckets")
    if not isinstance(buckets, dict):
        raise BackupError("Invalid storage manifest buckets")
    bucket_value = buckets.get(bucket, {})
    if not isinstance(bucket_value, dict):
        raise BackupError("Invalid storage manifest bucket")
    objects = bucket_value.get("objects", [])
    if not isinstance(objects, list):
        raise BackupError("Invalid storage manifest objects")

    result: dict[str, dict[str, Any]] = {}
    for item in objects:
        if not isinstance(item, dict):
            raise BackupError("Invalid storage manifest object")
        path = item.get("path")
        key = item.get("backup_key")
        if (
            not is_safe_source_path(path)
            or not is_valid_backup_key(settings, bucket, key)
            or not isinstance(item.get("size"), int)
            or item["size"] < 0
            or not isinstance(item.get("mod_time"), str)
            or not isinstance(item.get("source_md5", ""), str)
            or not isinstance(item.get("mime_type", ""), str)
        ):
            raise BackupError("Invalid storage manifest entry")
        if path in result:
            raise BackupError("Duplicate storage manifest entry")
        result[path] = item
    return result


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def list_provider_objects(
    settings: Settings, provider: Provider, bucket: str
) -> dict[str, dict[str, Any]]:
    raw = run_rclone(
        settings,
        [
            "lsjson",
            "--recursive",
            "--files-only",
            "--hash",
            *SOURCE_LISTING_FLAGS,
            provider.location(bucket),
        ],
    )
    # Skip here and not with an rclone filter: a directory filter makes rclone
    # list folder by folder instead of the whole bucket at once.
    skipped = SKIPPED_PREFIXES.get(bucket)
    objects: dict[str, dict[str, Any]] = {}
    for item in safe_json_list(raw):
        path = validate_source_item(item)
        if skipped and path.startswith(skipped):
            continue
        if path in objects:
            raise BackupError("Duplicate object path in source inventory")
        objects[path] = item
    return objects


def download_if_present(settings: Settings, location: str, local_path: Path) -> bool:
    run_rclone(
        settings, ["copyto", "--quiet", location, str(local_path)], allow_missing=True
    )
    return local_path.is_file()


def verify_backup(
    settings: Settings,
    provider: Provider,
    bucket: str,
    entries: list[dict[str, Any]],
) -> None:
    """Compare one random file in R2 with the provider that it came from."""
    if not entries:
        return
    candidates = random.sample(entries, min(VERIFY_CANDIDATES, len(entries)))
    for entry in candidates:
        with tempfile.TemporaryDirectory(
            prefix="storage-verify-", dir=settings.temp_dir
        ) as directory:
            backup_path = Path(directory) / "backup"
            source_path = Path(directory) / "source"
            if not download_if_present(
                settings, settings.destination(entry["backup_key"]), backup_path
            ):
                raise BackupError("Backed up object is missing")
            backup_hash = file_sha256(backup_path)
            if backup_hash != entry["backup_key"].rsplit("/", 1)[-1]:
                raise BackupError("Backed up object is corrupt")

            location = provider.location(bucket, entry["path"])
            if not download_if_present(settings, location, source_path):
                continue  # Deleted after the listing.
            if file_sha256(source_path) == backup_hash:
                return

            raw = run_rclone(
                settings,
                ["lsjson", "--files-only", "--hash", *SOURCE_LISTING_FLAGS, location],
                allow_missing=True,
            )
            current = safe_json_list(raw) if raw else []
            if current and is_unchanged(current[0], entry):
                raise BackupError("Backed up object differs from its source")
            # Otherwise it was replaced or deleted after the listing.
    # A provider with few files can lose all of them during a run, such as the
    # last one that moves. The copies in R2 matched their hashes, so go on.
    print(
        f"::warning::Every {provider.label} file sampled in {bucket} changed during "
        "the run, so none was compared with its source.",
        flush=True,
    )


def backup_changed_objects(
    settings: Settings,
    provider: Provider,
    bucket: str,
    sources: list[dict[str, Any]],
    destination_objects: set[str],
) -> dict[str, tuple[str, int]]:
    if not sources:
        return {}

    work_root = Path(
        tempfile.mkdtemp(
            prefix=f"storage-{bucket}-",
            dir=settings.temp_dir,
        )
    )
    source_root = work_root / "source"
    staging_root = work_root / "staging"
    files_from = work_root / "files-from-raw.txt"
    source_root.mkdir()
    staging_root.mkdir()

    try:
        source_paths = [validate_source_item(source) for source in sources]
        files_from.write_text("\n".join(source_paths) + "\n", encoding="utf-8")

        # One rclone process downloads all changed objects concurrently. Raw
        # customer paths stay in the private runner temp directory and captured
        # subprocess output only.
        run_rclone(
            settings,
            [
                "copy",
                "--quiet",
                "--use-server-modtime",
                "--files-from-raw",
                str(files_from),
                "--transfers",
                str(settings.transfers),
                "--checkers",
                str(settings.checkers),
                provider.location(bucket),
                str(source_root),
            ],
        )

        results: dict[str, tuple[str, int]] = {}
        new_keys: set[str] = set()
        for source, source_path in zip(sources, source_paths):
            local_path = source_root.joinpath(*source_path.split("/"))
            if not local_path.is_file() or local_path.stat().st_size != source["Size"]:
                raise BackupError("Downloaded object failed local validation")

            content_hash = file_sha256(local_path)
            path_hash = hashlib.sha256(source_path.encode("utf-8")).hexdigest()
            backup_key = (
                f"{settings.destination_prefix}/objects/{bucket}/"
                f"{path_hash[:2]}/{path_hash}/{content_hash}"
            )
            uploaded_bytes = 0
            if backup_key not in destination_objects and backup_key not in new_keys:
                relative_key = backup_key.removeprefix(
                    f"{settings.destination_prefix}/objects/"
                )
                staged_path = staging_root.joinpath(*relative_key.split("/"))
                staged_path.parent.mkdir(parents=True, exist_ok=True)
                os.link(local_path, staged_path)
                new_keys.add(backup_key)
                uploaded_bytes = local_path.stat().st_size
            results[source_path] = (backup_key, uploaded_bytes)

        if new_keys:
            run_rclone(
                settings,
                [
                    "copy",
                    "--quiet",
                    "--immutable",
                    "--no-traverse",
                    "--transfers",
                    str(settings.transfers),
                    "--checkers",
                    str(settings.checkers),
                    str(staging_root),
                    settings.destination(f"{settings.destination_prefix}/objects"),
                ],
            )
            destination_objects.update(new_keys)
        return results
    finally:
        shutil.rmtree(work_root, ignore_errors=True)


def create_manifest_entry(
    source: dict[str, Any],
    backup_key: str,
    prior: dict[str, Any] | None = None,
) -> dict[str, Any]:
    mime_type = source.get("MimeType")
    if not isinstance(mime_type, str) or not mime_type:
        # Listings skip the content type; keep the value an earlier run saw.
        mime_type = prior.get("mime_type") if prior else ""
    return {
        "path": source["Path"],
        "size": source["Size"],
        "mod_time": source["ModTime"],
        "source_md5": source_md5(source),
        "mime_type": mime_type if isinstance(mime_type, str) else "",
        "backup_key": backup_key,
    }


def upload_manifest(settings: Settings, manifest: dict[str, Any]) -> str:
    written_at = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    payload = {**manifest, "written_at": written_at}
    serialized = json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    compressed = gzip.compress(serialized, compresslevel=9, mtime=0)
    digest = hashlib.sha256(compressed).hexdigest()
    name = f"storage-manifest_{written_at}_{digest}.json.gz"

    with tempfile.NamedTemporaryFile(
        prefix="storage-manifest-",
        suffix=".json.gz",
        dir=settings.temp_dir,
        delete=False,
    ) as temporary:
        temporary.write(compressed)
        local_path = Path(temporary.name)

    try:
        remote_path = f"{settings.destination_prefix}/manifests/{name}"
        run_rclone(
            settings,
            [
                "copyto",
                "--quiet",
                "--immutable",
                "--no-traverse",
                str(local_path),
                settings.destination(remote_path),
            ],
        )
    finally:
        local_path.unlink(missing_ok=True)
    return digest


def report_phase(label: str, started: float) -> None:
    print(
        f"Storage backup phase finished: {label} in {time.monotonic() - started:.0f}s.",
        flush=True,
    )


def execute(settings: Settings) -> dict[str, dict[str, int]]:
    started = time.monotonic()
    previous_manifest = load_latest_manifest(settings)
    report_phase("previous manifest load", started)
    started = time.monotonic()
    destination_objects = list_destination_objects(settings)
    report_phase(f"backup inventory ({len(destination_objects)} objects)", started)
    previous_by_bucket = {
        bucket: previous_bucket_map(settings, previous_manifest, bucket)
        for bucket in settings.buckets
    }
    manifest: dict[str, Any] = {
        "version": MANIFEST_VERSION,
        "created_at": datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ"),
        "complete": False,
        "buckets": {
            bucket: {
                "objects": sorted(
                    (dict(item) for item in previous.values()),
                    key=lambda item: item["path"],
                )
            }
            for bucket, previous in previous_by_bucket.items()
            if previous
        },
    }
    summaries: dict[str, dict[str, int]] = {}

    for bucket in settings.buckets:
        started = time.monotonic()
        # A failed listing stops the run, so a provider that cannot be read is
        # never taken for an empty one.
        source_objects: dict[str, tuple[Provider, dict[str, Any]]] = {}
        for provider in settings.providers:
            listed = list_provider_objects(settings, provider, bucket)
            report_phase(
                f"{bucket} inventory in {provider.label} ({len(listed)} objects)",
                started,
            )
            started = time.monotonic()
            for source_path, source in listed.items():
                source_objects[source_path] = (provider, source)
        previous = previous_by_bucket[bucket]
        entries: list[dict[str, Any]] = []
        changed_sources: dict[str, list[dict[str, Any]]] = {
            provider.label: [] for provider in settings.providers
        }
        reused = 0
        uploaded = 0
        uploaded_bytes = 0

        for source_path, (provider, source) in source_objects.items():
            prior = previous.get(source_path)
            prior_key = prior.get("backup_key") if prior else None
            if (
                prior is not None
                and is_unchanged(source, prior)
                and is_valid_backup_key(settings, bucket, prior_key)
                and prior_key in destination_objects
            ):
                backup_key = prior_key
                reused += 1
                entries.append(create_manifest_entry(source, backup_key, prior))
            else:
                changed_sources[provider.label].append(source)

        entries.sort(key=lambda item: item["path"])
        manifest["buckets"][bucket] = {"objects": entries}

        batches = [
            (provider, changed_sources[provider.label][index : index + settings.batch_size])
            for provider in settings.providers
            for index in range(
                0, len(changed_sources[provider.label]), settings.batch_size
            )
        ]
        for batch_index, (provider, batch) in enumerate(batches, start=1):
            changed_results = backup_changed_objects(
                settings,
                provider,
                bucket,
                batch,
                destination_objects,
            )
            for source in batch:
                source_path = source["Path"]
                result = changed_results.get(source_path)
                if result is None:
                    raise BackupError("Changed object backup result is incomplete")
                backup_key, copied_bytes = result
                uploaded += 1 if copied_bytes else 0
                uploaded_bytes += copied_bytes
                entries.append(
                    create_manifest_entry(source, backup_key, previous.get(source_path))
                )

            entries.sort(key=lambda item: item["path"])
            manifest["buckets"][bucket] = {"objects": entries}
            upload_manifest(settings, manifest)
            percentage = round(batch_index * 100 / len(batches))
            print(
                f"Storage backup checkpoint committed: {bucket} {percentage}%.",
                flush=True,
            )

        if not batches:
            upload_manifest(settings, manifest)
            print(
                f"Storage backup checkpoint committed: {bucket} 100%.",
                flush=True,
            )

        for provider in settings.providers:
            verify_backup(
                settings,
                provider,
                bucket,
                [
                    entry
                    for entry in entries
                    if source_objects[entry["path"]][0] is provider
                ],
            )
        print(f"Storage backup verified: {bucket}.", flush=True)

        summaries[bucket] = {
            "scanned": len(entries),
            "reused": reused,
            "uploaded": uploaded,
            "uploaded_bytes": uploaded_bytes,
            "deleted_since_previous": len(set(previous) - set(source_objects)),
        }

    manifest["complete"] = True
    upload_manifest(settings, manifest)
    return summaries


def main() -> int:
    try:
        settings = Settings.from_environment()
        summaries = execute(settings)
    except Exception as error:  # The public log must never include object paths.
        print(
            "::error::Storage backup failed; customer object details were suppressed. "
            f"Reference: {error_reference(error)}",
            file=sys.stderr,
        )
        return 1

    print("Storage backup completed; production inventory details were kept private.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Runs the restore check on a Supabase dump and on a PlanetScale dump, with Docker."""

import hashlib
import os
import pathlib
import re
import subprocess
import tempfile
import time
import unittest

from test_workflows import WORKFLOWS, step_script

DOWNLOAD_STEP = "Download and verify a backup"
RESTORE_STEP = "Restore into a disposable database"
RESTORE_CONTAINER = "lapyme-restore-check"
SOURCE_CONTAINER = "lapyme-restore-check-source"
IMAGES = dict(
    re.findall(
        r"^  (POSTGRES_IMAGE|SUPABASE_IMAGE): (.+)$",
        (WORKFLOWS / "restore-check.yml").read_text(encoding="utf-8"),
        re.MULTILINE,
    )
)

SCHEMA = """
create role only_in_production;
create extension if not exists pg_trgm schema public;
create table public.organizations (id int primary key, name text);
create index on public.organizations using gin (name public.gin_trgm_ops);
alter table public.organizations enable row level security;
create policy production on public.organizations to only_in_production using (true);
create table public.iibb_padron_rates (id int);
"""
ROW = "insert into public.organizations values (1, 'private-customer-name');"

# The same options as the backup of each database.
SUPABASE_DUMP = ["--compress=9"]
PLANETSCALE_DUMP = [
    "--compress=zstd",
    "--extension=pg_trgm",
    "--extension=pg_stat_statements",
    "--extension=pgcrypto",
    "--extension=uuid-ossp",
    "--exclude-schema=pscale_*",
]


def docker(*arguments: str, **options) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *arguments], capture_output=True, **options)


def remove_containers() -> None:
    docker("rm", "--force", "--volumes", SOURCE_CONTAINER, RESTORE_CONTAINER)


class RestoreCheckTest(unittest.TestCase):
    def setUp(self) -> None:
        remove_containers()
        self.addCleanup(remove_containers)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = pathlib.Path(directory.name)

    def dump(self, image: str, user: str, database: str, sql: str, options: list[str]) -> pathlib.Path:
        docker(
            "run", "--detach", "--name", SOURCE_CONTAINER,
            "--env", "POSTGRES_PASSWORD=source", "--env", f"POSTGRES_DB={database}",
            IMAGES[image], check=True,
        )  # fmt: skip
        client = ["exec", "--interactive", "--env", "PGPASSWORD=source", SOURCE_CONTAINER]
        address = ["--host=127.0.0.1", f"--username={user}", f"--dbname={database}"]
        deadline = time.monotonic() + 120
        # Over TCP, which the images open only once they are ready.
        while docker(*client, "psql", *address, "--command=select 1").returncode != 0:
            self.assertLess(time.monotonic(), deadline, "the source database did not start")
            time.sleep(1)
        docker(
            *client, "psql", *address, "--set=ON_ERROR_STOP=1", input=sql.encode(), check=True
        )
        result = docker(
            *client, "pg_dump", *address, "--format=custom",
            "--exclude-table-data=public.iibb_padron_rates", *options, check=True,
        )  # fmt: skip
        path = self.root / "source.dump"
        path.write_bytes(result.stdout)
        docker("rm", "--force", "--volumes", SOURCE_CONTAINER, check=True)
        return path

    def restore(self, dump: pathlib.Path) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", "-e", "-c", step_script("restore-check.yml", RESTORE_STEP)],
            env={
                **IMAGES,
                "PATH": os.environ["PATH"],
                "HOME": os.environ.get("HOME", "/"),
                "RUNNER_TEMP": str(self.root),
                "RESTORE_BACKUP_PATH": str(dump),
            },
            capture_output=True,
            text=True,
            timeout=300,
        )

    def assert_restores(self, dump: pathlib.Path, database: str) -> None:
        result = self.restore(dump)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"Restoring the {database} database.", result.stdout)
        self.assertIn("structural validation succeeded", result.stdout)

    def test_restores_a_supabase_dump(self) -> None:
        dump = self.dump(
            "SUPABASE_IMAGE", "supabase_admin", "postgres", SCHEMA + ROW, SUPABASE_DUMP
        )
        self.assert_restores(dump, "postgres")

    def test_restores_a_planetscale_dump(self) -> None:
        extensions = """
create schema extensions;
create extension pg_stat_statements schema extensions;
create schema pscale_internal;
create table pscale_internal.state (id int);
"""
        dump = self.dump(
            "POSTGRES_IMAGE", "postgres", "lapyme", extensions + SCHEMA + ROW, PLANETSCALE_DUMP
        )
        self.assert_restores(dump, "lapyme")

    def test_refuses_a_dump_without_customers_and_one_of_another_database(self) -> None:
        empty = self.dump("POSTGRES_IMAGE", "postgres", "lapyme", SCHEMA, PLANETSCALE_DUMP)
        result = self.restore(empty)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("failed structural validation", result.stdout)

        remove_containers()
        other = self.dump("POSTGRES_IMAGE", "postgres", "other", SCHEMA + ROW, PLANETSCALE_DUMP)
        for content in (other.read_bytes(), b"not a dump"):
            other.write_bytes(content)
            result = self.restore(other)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("cannot be read, or it holds neither", result.stdout)


class DownloadTest(unittest.TestCase):
    def download(self, key: str) -> tuple[subprocess.CompletedProcess[str], list[str]]:
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            aws = root / "aws"
            aws.write_text(
                "#!/bin/bash\n"
                'echo "$3" >> downloads.log\n'
                'case "$3" in\n'
                f'  *.sha256) echo "{hashlib.sha256(b"dump").hexdigest()}  name" > "$4" ;;\n'
                '  *) printf dump > "$4" ;;\n'
                "esac\n",
                encoding="utf-8",
            )
            aws.chmod(0o755)
            log = root / "downloads.log"
            log.touch()
            result = subprocess.run(
                ["bash", "-e", "-c", step_script("restore-check.yml", DOWNLOAD_STEP)],
                cwd=root,
                env={
                    "PATH": f"{root}{os.pathsep}{os.environ['PATH']}",
                    "REQUESTED_BACKUP_KEY": key,
                    "DAILY_BACKUP_PREFIX": "db/daily",
                    "R2_BUCKET": "bucket",
                    "R2_ENDPOINT": "https://r2.invalid",
                    "RUNNER_TEMP": directory,
                    "GITHUB_ENV": str(root / "env"),
                },
                capture_output=True,
                text=True,
                timeout=30,
            )
            return result, log.read_text().splitlines()

    def test_reads_the_requested_folder(self) -> None:
        name = "backup_20261221T062607Z.dump"
        for key, stored in (
            (name, f"db/daily/{name}"),
            (f"db/daily/{name}", f"db/daily/{name}"),
            (f"db/monthly/{name}", f"db/monthly/{name}"),
            (f"db/rehearsal/{name}", f"db/rehearsal/{name}"),
        ):
            with self.subTest(key=key):
                result, downloads = self.download(key)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(
                    downloads, [f"s3://bucket/{stored}", f"s3://bucket/{stored}.sha256"]
                )

    def test_refuses_any_other_key(self) -> None:
        name = "backup_20261221T062607Z.dump"
        for key in (f"db/4h/{name}", f"storage/v1/{name}", f"db/daily/../{name}", f"{name}.sha256"):
            with self.subTest(key=key):
                result, downloads = self.download(key)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(downloads, [])


if __name__ == "__main__":
    unittest.main()

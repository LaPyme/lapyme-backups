import os
import pathlib
import re
import subprocess
import tempfile
import textwrap
import unittest

WORKFLOWS = pathlib.Path(__file__).resolve().parents[1] / ".github" / "workflows"


class R2RegionTest(unittest.TestCase):
    def test_workflows_that_call_aws_s3_sign_for_the_r2_region(self) -> None:
        callers = [
            path
            for path in sorted(WORKFLOWS.glob("*.yml"))
            if re.search(r"\baws s3\b", path.read_text(encoding="utf-8"))
        ]
        self.assertTrue(callers)

        for path in callers:
            with self.subTest(workflow=path.name):
                # Two spaces: the workflow-level env block, so every step gets it.
                self.assertIn(
                    "  AWS_REGION: auto",
                    path.read_text(encoding="utf-8").splitlines(),
                    "set AWS_REGION: auto in the workflow-level env",
                )


UPLOAD_STEP = "Upload daily and monthly backup artifacts to R2"
DUMP = "backup_20261221T062607Z.dump"
CHECKSUM = f"{DUMP}.sha256"

# Records each upload and fails the first FAILURES uploads of FAILING_FILE.
# The monthly listing is empty, so the step also makes the monthly copy.
FAKE_AWS = """#!/bin/bash
if [ "$2" = "ls" ]; then exit 0; fi
echo "$4" >> uploads.log
if [ "$3" = "$FAILING_FILE" ] &&
  [ "$(grep -c "/$3\\$" uploads.log)" -le "$FAILURES" ]; then
  echo "An error occurred (InvalidPart)" >&2
  exit 1
fi
"""


def step_script(workflow: str, step: str) -> str:
    text = (WORKFLOWS / workflow).read_text(encoding="utf-8")
    body = text.split(f"      - name: {step}\n", 1)[1]
    body = body.split("\n      - name: ", 1)[0]
    return textwrap.dedent(body.split("        run: |\n", 1)[1])


class R2UploadRetryTest(unittest.TestCase):
    def run_upload(
        self, failing_file: str, failures: int
    ) -> tuple[int, list[str], list[str]]:
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            commands = {
                "aws": FAKE_AWS,
                "sleep": '#!/bin/bash\necho "$1" >> sleeps.log\n',
            }
            for name, content in commands.items():
                command = root / name
                command.write_text(content, encoding="utf-8")
                command.chmod(0o755)
            for name in ("uploads.log", "sleeps.log"):
                (root / name).touch()

            result = subprocess.run(
                ["bash", "-e", "-c", step_script("main.yml", UPLOAD_STEP)],
                cwd=root,
                env={
                    "PATH": f"{root}{os.pathsep}{os.environ['PATH']}",
                    "FAILING_FILE": failing_file,
                    "FAILURES": str(failures),
                    "BACKUP_FILE": DUMP,
                    "CHECKSUM_FILE": CHECKSUM,
                    "DAILY_BACKUP_PREFIX": "db/daily",
                    "MONTHLY_BACKUP_PREFIX": "db/monthly",
                    "R2_BUCKET": "bucket",
                    "R2_ENDPOINT": "https://r2.invalid",
                },
                capture_output=True,
                text=True,
                timeout=30,
            )
            return (
                result.returncode,
                (root / "uploads.log").read_text().splitlines(),
                (root / "sleeps.log").read_text().splitlines(),
            )

    def test_uploads_each_file_once_when_nothing_fails(self) -> None:
        code, uploads, sleeps = self.run_upload(DUMP, 0)
        self.assertEqual(code, 0)
        self.assertEqual(
            uploads,
            [
                f"s3://bucket/db/daily/{DUMP}",
                f"s3://bucket/db/daily/{CHECKSUM}",
                f"s3://bucket/db/monthly/{DUMP}",
                f"s3://bucket/db/monthly/{CHECKSUM}",
            ],
        )
        self.assertEqual(sleeps, [])

    def test_retries_a_failed_dump_upload(self) -> None:
        code, uploads, sleeps = self.run_upload(DUMP, 3)
        self.assertEqual(code, 0)
        self.assertEqual(uploads.count(f"s3://bucket/db/daily/{DUMP}"), 4)
        self.assertEqual(uploads.count(f"s3://bucket/db/daily/{CHECKSUM}"), 1)
        self.assertEqual(sleeps, ["30", "60", "90"])

    def test_does_not_upload_the_dump_again_when_the_checksum_fails(self) -> None:
        code, uploads, _ = self.run_upload(CHECKSUM, 1)
        self.assertEqual(code, 0)
        self.assertEqual(uploads.count(f"s3://bucket/db/daily/{DUMP}"), 1)
        self.assertEqual(uploads.count(f"s3://bucket/db/daily/{CHECKSUM}"), 2)

    def test_fails_the_job_when_every_attempt_fails(self) -> None:
        code, uploads, _ = self.run_upload(DUMP, 99)
        self.assertNotEqual(code, 0)
        self.assertEqual(uploads, [f"s3://bucket/db/daily/{DUMP}"] * 4)


if __name__ == "__main__":
    unittest.main()

import pathlib
import re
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


if __name__ == "__main__":
    unittest.main()

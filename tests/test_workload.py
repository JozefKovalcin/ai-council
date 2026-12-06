from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from ai_council.providers import ProviderError
from ai_council.sessions import DATABASE
from ai_council.workload import LOCK_PATH, local_workload


class WorkloadTests(unittest.TestCase):
    def test_excludes_a_second_workload_and_releases_lock_after_error(self):
        with TemporaryDirectory(dir=Path.cwd()) as scratch:
            with patch("ai_council.workload.LOCK_PATH", Path(scratch) / "test.lock"):
                with self.assertRaisesRegex(RuntimeError, "end first workload"):
                    with local_workload():
                        with self.assertRaisesRegex(ProviderError, "already holds"):
                            with local_workload():
                                self.fail("A concurrent workload acquired the lock.")
                        raise RuntimeError("end first workload")
                with local_workload():
                    pass

    def test_clients_with_distinct_temporary_directories_share_the_database_lock(self):
        self.assertEqual(LOCK_PATH.parent, DATABASE.parent)
        with TemporaryDirectory(dir=Path.cwd()) as scratch:
            with patch("ai_council.workload.LOCK_PATH", Path(scratch) / "test.lock"):
                with patch("tempfile.tempdir", str(Path(scratch) / "one")), local_workload():
                    with patch("tempfile.tempdir", str(Path(scratch) / "two")):
                        with self.assertRaisesRegex(ProviderError, "already holds"):
                            with local_workload():
                                self.fail("A changed temporary directory bypassed the database lock.")

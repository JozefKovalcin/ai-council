from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from ai_council.providers import ProviderError
from ai_council.workload import local_workload


class WorkloadTests(unittest.TestCase):
    def test_excludes_a_second_workload_and_releases_lock_after_error(self):
        with TemporaryDirectory(dir=Path.cwd()) as scratch:
            with patch("ai_council.workload.gettempdir", return_value=scratch):
                with self.assertRaisesRegex(RuntimeError, "end first workload"):
                    with local_workload():
                        with self.assertRaisesRegex(ProviderError, "already holds"):
                            with local_workload():
                                self.fail("A concurrent workload acquired the lock.")
                        raise RuntimeError("end first workload")
                with local_workload():
                    pass

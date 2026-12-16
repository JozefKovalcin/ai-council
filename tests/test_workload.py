import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from ai_council import workload
from ai_council.providers import ProviderError
from ai_council.sessions import DATABASE
from ai_council.workload import LOCK_PATH, WorkloadBusy, local_workload, workspace_workload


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


@unittest.skipUnless(os.name == "nt", "Windows host-wide workload lock")
class WindowsHostWorkloadTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(dir=Path.cwd())))
        self.mutex_name = rf"Global\AI Council Test {uuid4()}"
        self.enterContext(patch.object(workload, "_HOST_MUTEX_NAME", self.mutex_name))

    def test_rejects_reentrant_workloads_in_different_workspaces(self):
        with local_workload(self.root / "one" / "test.lock"):
            with self.assertRaises(WorkloadBusy):
                with local_workload(self.root / "two" / "test.lock"):
                    self.fail("A nested workload acquired the Windows host slot.")
        with local_workload(self.root / "two" / "test.lock"):
            pass

    def test_workspace_recovery_does_not_require_the_host_workload_slot(self):
        owner = self.root / "one" / "test.lock"
        other_workspace = self.root / "two" / "test.lock"
        with local_workload(owner):
            with workspace_workload(other_workspace):
                self.assertTrue(other_workspace.is_file())
            with self.assertRaises(WorkloadBusy):
                with workspace_workload(owner):
                    self.fail("Recovery acquired a workspace with a live workload.")

    def test_open_failure_does_not_fall_back_to_workspace_lock(self):
        lock_path = self.root / "test.lock"
        with patch.object(workload._kernel32, "CreateMutexExW", return_value=None):
            with self.assertRaisesRegex(WorkloadBusy, "could not be opened"):
                with local_workload(lock_path):
                    self.fail("A workload ran without the Windows host slot.")
        self.assertFalse(lock_path.exists())
        with local_workload(lock_path):
            pass

    def test_workspace_file_lock_remains_compatible_with_older_clients(self):
        import msvcrt

        lock_path = self.root / "test.lock"
        with lock_path.open("a+b") as legacy:
            legacy.seek(0)
            msvcrt.locking(legacy.fileno(), msvcrt.LK_NBLCK, 1)
            with self.assertRaises(WorkloadBusy):
                with local_workload(lock_path):
                    self.fail("An older client already owns this workspace.")
        with local_workload(lock_path):
            pass

    def test_excludes_another_process_and_recovers_after_owner_exits(self):
        owner_dir = self.root / "owner"
        owner_dir.mkdir()
        ready = owner_dir / "ready"
        exit_now = owner_dir / "exit"
        cmd = [
            sys.executable, "-c", """
import os
from pathlib import Path
import sys
import time

sys.path.insert(0, sys.argv[1])
from ai_council import workload

workload._HOST_MUTEX_NAME = sys.argv[2]
with workload.local_workload(Path("test.lock")):
    Path("ready").touch()
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if Path("exit").exists():
            os._exit(42)
        time.sleep(0.02)
""", str(Path(workload.__file__).resolve().parents[1]), self.mutex_name,
        ]
        contender = self.root / "contender" / "test.lock"
        with subprocess.Popen(cmd, cwd=owner_dir) as child:
            try:
                deadline = time.monotonic() + 5
                while not ready.exists() and child.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue(ready.exists(), "The child never acquired its workspace lock.")
                with self.assertRaisesRegex(WorkloadBusy, "already holds"):
                    with local_workload(contender):
                        self.fail("A competing process acquired the Windows host slot.")

                # Keep the kernel object alive across the abrupt exit so the
                # next acquisition must handle WAIT_ABANDONED.
                handle = workload._kernel32.CreateMutexExW(
                    None, self.mutex_name, 0, workload._SYNCHRONIZE,
                )
                self.assertTrue(handle)
                try:
                    exit_now.touch()
                    self.assertEqual(child.wait(timeout=5), 42)
                    with local_workload(contender):
                        self.assertTrue(contender.is_file())
                    with local_workload(owner_dir / "test.lock"):
                        pass
                finally:
                    workload._kernel32.CloseHandle(handle)
            finally:
                if child.poll() is None:
                    exit_now.touch()

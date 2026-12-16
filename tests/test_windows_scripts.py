import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


POWERSHELL = shutil.which("pwsh") if os.name == "nt" else None
SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


@unittest.skipUnless(POWERSHELL, "Requires PowerShell 7 on Windows")
class WindowsLifecycleTests(unittest.TestCase):
    def test_stop_reports_the_owned_process_exit_code(self):
        root = Path(self.enterContext(TemporaryDirectory(dir=Path.cwd())))
        scripts = root / "scripts"
        runtime = root / ".council-local" / "windows"
        scripts.mkdir()
        runtime.mkdir(parents=True)
        for name in ("_windows.ps1", "stop.ps1"):
            shutil.copyfile(SCRIPTS / name, scripts / name)

        token = "1" * 32
        stop_file = runtime / f"{token}.stop"
        child_code = "\n".join((
            "from pathlib import Path",
            "import sys, time",
            "stop_file = Path(sys.argv[1])",
            "while not stop_file.is_file():",
            "    time.sleep(0.05)",
        ))
        with subprocess.Popen([sys.executable, "-c", child_code, str(stop_file)]) as child:
            try:
                # Generate the same process identity record as start.ps1.
                result = subprocess.run(
                    [POWERSHELL, "-NoProfile", "-Command", f"""
                        $ErrorActionPreference = 'Stop'
                        $process = Get-Process -Id {child.pid}
                        @{{
                            token = '{token}'
                            process_id = $process.Id
                            started_ticks = $process.StartTime.ToUniversalTime().Ticks
                        }} | ConvertTo-Json | Set-Content -LiteralPath 'launch.json'
                        & '../../scripts/stop.ps1' -TimeoutSeconds 5
                    """],
                    cwd=runtime,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("AI Council stopped.", result.stdout)
                self.assertEqual(child.wait(timeout=5), 0)
                self.assertFalse((runtime / "launch.json").exists())
            finally:
                stop_file.touch()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    child.kill()

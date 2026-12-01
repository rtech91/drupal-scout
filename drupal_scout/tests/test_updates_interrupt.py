import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest


@pytest.mark.skipif(os.name != "posix", reason="POSIX SIGINT and process groups")
@pytest.mark.parametrize(
    ("command", "stage", "output_format", "include"),
    [
        ("updates", "outdated", "json", None),
        ("updates", "audit", "json", "security"),
        ("module-status", "outdated", "terminal", None),
        ("module-status", "update", "terminal", "install"),
    ],
)
def test_sigint_interrupts_check_without_traceback(
    update_project, tmp_path, command, stage, output_format, include
):
    import pty

    root = Path(__file__).resolve().parents[2]
    marker = tmp_path / "started"
    composer = tmp_path / "fake-composer"
    composer.write_text(
        f"""#!{sys.executable}
import json, os, sys, time
args = sys.argv[3:]
if args and args[0] == {stage!r}:
    with open({str(marker)!r}, "w") as stream:
        stream.write(str(os.getpid()))
    time.sleep(60)
if args == ["--version"]:
    print("Composer version 2.8.0")
elif args[0] == "help":
    print("--locked --format --all --no-dev --dry-run --with-all-dependencies")
elif args[0] == "show":
    print(json.dumps({{"platform": [{{"name": "php", "version": "8.3"}}]}}))
elif args[0] == "outdated":
    print(json.dumps({{"locked": [
        {{"name": "drupal/core", "version": "10.3.0", "latest": "10.3.1"}},
        {{"name": "drupal/core-recommended", "version": "10.3.0", "latest": "10.3.1"}},
        {{"name": "drupal/example", "version": "1.0.0", "latest": "1.1.0"}},
        {{"name": "custom/theme", "version": "2.0.0", "latest": "2.1.0"}}
    ]}}))
elif args[0] == "audit":
    print(json.dumps({{"advisories": []}}))
"""
    )
    composer.chmod(0o755)
    args = [sys.executable, str(root / "bin" / "drupal-scout"), command]
    if command == "module-status":
        args.append("core")
    args.extend(["-d", str(update_project), "--composer-path", str(composer)])
    if include:
        args.extend(["--include", include])
    if output_format == "json":
        args.extend(["-f", "json"])
        master = slave = None
        stdout, stderr = subprocess.PIPE, subprocess.PIPE
    else:
        master, slave = pty.openpty()
        stdout = stderr = slave
    process = subprocess.Popen(
        args,
        cwd=root,
        stdout=stdout,
        stderr=stderr,
        env={**os.environ, "PYTHONPATH": str(root), "TERM": "xterm"},
    )
    if slave is not None:
        os.close(slave)
    try:
        deadline = time.monotonic() + 15
        while (
            not marker.exists()
            and process.poll() is None
            and time.monotonic() < deadline
        ):
            time.sleep(0.01)
        assert marker.exists(), "controlled Composer stage did not start"
        child_pid = int(marker.read_text())
        os.kill(process.pid, signal.SIGINT)
        stdout_data, stderr_data = process.communicate(timeout=10)
        assert process.returncode == 130
        with pytest.raises(ProcessLookupError):
            os.kill(child_pid, 0)
        if master is not None:
            chunks = []
            while True:
                try:
                    chunk = os.read(master, 65536)
                except OSError:
                    break
                if not chunk:
                    break
                chunks.append(chunk)
            text = b"".join(chunks).decode(errors="replace")
            assert "\x1b[2K" in text
        else:
            assert stdout_data == b""
            text = stderr_data.decode(errors="replace")
        assert "Interrupted" in text
        assert "Traceback" not in text
        assert "Drupal Scout update report" not in text
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        if master is not None:
            os.close(master)

import json
import os
import select
import subprocess
import sys
from argparse import ArgumentParser
from io import StringIO
from pathlib import Path

import pytest

from drupal_scout.application import Application
from drupal_scout.output import ConsoleOutputHandler
from drupal_scout.tests.test_output_progress import Stream
from drupal_scout.tests.test_updates import FakeRunner, result


def test_update_parser_separates_existing_and_subcommand_options():
    parser = Application().get_argparser_configuration(ArgumentParser())
    args = parser.parse_args(["-d", "/project", "updates", "--modules", "-f", "json"])
    assert args.directory == "/project"
    assert args.update_scope == "modules"
    assert args.format == "json"
    old = parser.parse_args(["--core", "11.0", "--modules", "drupal/example"])
    assert old.core == "11.0" and old.modules == ["drupal/example"]


def test_update_parser_rejects_conflicting_selectors():
    parser = Application().get_argparser_configuration(ArgumentParser())
    with pytest.raises(SystemExit) as exc:
        parser.parse_args(["updates", "--core", "--all"])
    assert exc.value.code == 2


def test_update_parser_new_commands_and_removed_options():
    parser = Application().get_argparser_configuration(ArgumentParser())
    assert parser.parse_args(["module-status", "drupal/ex*"]).package == "drupal/ex*"
    assert parser.parse_args(["updates", "--no-fallback-network"]).no_fallback_network
    for args in (
        ["updates", "--full"],
        ["updates", "--check-security"],
        ["updates", "--check-installability"],
        ["update-details", "example"],
    ):
        with pytest.raises(SystemExit):
            parser.parse_args(args)


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["updates", "module-status"])
@pytest.mark.parametrize(
    ("stdout_tty", "stderr_tty", "fmt", "visible"),
    [
        (True, True, "table", True),
        (False, True, "table", False),
        (True, False, "table", False),
        (True, True, "json", False),
    ],
)
async def test_progress_only_on_interactive_table(
    update_project, monkeypatch, command, stdout_tty, stderr_tty, fmt, visible
):
    out, err = Stream(stdout_tty), Stream(stderr_tty)
    runner = FakeRunner(False)
    monkeypatch.setattr("drupal_scout.composer.ComposerRunner", lambda *a, **k: runner)
    args = ["drupal-scout", command]
    if command == "module-status":
        args.append("core")
    args.extend(["-d", str(update_project), "-f", fmt])
    monkeypatch.setattr(sys, "argv", args)
    with pytest.raises(SystemExit) as exc:
        await Application(ConsoleOutputHandler(out_stream=out, err_stream=err)).run()
    assert exc.value.code == 1
    assert ("Preparing project" in err.getvalue()) is visible
    assert "Preparing project" not in out.getvalue()
    if fmt == "json":
        assert json.loads(out.getvalue())["status"] == "incomplete"
        assert err.getvalue() == ""


@pytest.mark.skipif(sys.platform != "linux", reason="POSIX pseudo-terminal test")
@pytest.mark.parametrize("command", ["updates", "module-status"])
def test_real_terminal_displays_and_clears_progress(update_project, command):
    import pty

    root = Path(__file__).resolve().parents[2]
    master, slave = pty.openpty()
    args = [sys.executable, str(root / "bin" / "drupal-scout"), command]
    if command == "module-status":
        args.append("core")
    args.extend(
        ["-d", str(update_project), "--composer-path", "/nonexistent/scout-composer"]
    )
    process = subprocess.Popen(
        args,
        cwd=root,
        stdout=slave,
        stderr=slave,
        env={**os.environ, "PYTHONPATH": str(root), "TERM": "xterm"},
    )
    os.close(slave)
    chunks = []
    try:
        while True:
            ready, _, _ = select.select([master], [], [], 10)
            assert ready, "CLI did not complete in time"
            try:
                data = os.read(master, 65536)
            except OSError:
                break
            if not data:
                break
            chunks.append(data)
        assert process.wait(timeout=10) == 1
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        os.close(master)
    output = b"".join(chunks).decode("utf-8", errors="replace")
    assert "Preparing project" in output
    assert "\x1b[2K" in output
    assert "Drupal Scout update report" in output
    assert output.index("Preparing project") < output.index(
        "Drupal Scout update report"
    )


@pytest.mark.asyncio
async def test_cli_rejects_ddev_and_explicit_composer_path(monkeypatch):
    app = Application()
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "drupal-scout",
            "updates",
            "--composer-runner",
            "ddev",
            "--composer-path",
            "/tmp/composer",
        ],
    )
    with pytest.raises(SystemExit) as exc:
        await app.run()
    assert exc.value.code == 2


@pytest.mark.asyncio
async def test_cli_fallback_json_is_pure(tmp_path, monkeypatch):
    (tmp_path / "composer.json").write_text('{"require": {}}')
    (tmp_path / "composer.lock").write_text(
        json.dumps({"packages": [{"name": "drupal/core", "version": "10.0.0"}]})
    )
    out, err = StringIO(), StringIO()
    app = Application(ConsoleOutputHandler(out_stream=out, err_stream=err))
    monkeypatch.setattr(
        "sys.argv",
        [
            "drupal-scout",
            "updates",
            "-d",
            str(tmp_path),
            "--composer-path",
            "/nonexistent/scout-composer",
            "-f",
            "json",
        ],
    )
    with pytest.raises(SystemExit) as exc:
        await app.run()
    assert exc.value.code == 1
    data = json.loads(out.getvalue())
    assert data["status"] == "incomplete"
    assert data["results"][0]["security"]["status"] == "unknown"


@pytest.mark.asyncio
async def test_cli_table_includes_automatic_check_columns(update_project, monkeypatch):
    out, err = StringIO(), StringIO()
    app = Application(ConsoleOutputHandler(out_stream=out, err_stream=err))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "drupal-scout",
            "updates",
            "-d",
            str(update_project),
            "--composer-path",
            "/nonexistent/scout-composer",
        ],
    )
    with pytest.raises(SystemExit) as exc:
        await app.run()
    assert exc.value.code == 1
    assert "Advisories" in out.getvalue()
    assert "OK = installable" in out.getvalue()


@pytest.mark.asyncio
async def test_cli_uses_real_subprocess_boundary(update_project, tmp_path, monkeypatch):
    before = {
        name: (update_project / name).read_bytes()
        for name in ("composer.json", "composer.lock")
    }
    composer = tmp_path / "fake-composer"
    composer.write_text(
        f"""#!{sys.executable}
import json, sys
args = sys.argv[3:]
if args == ["--version"]:
    print("Composer version 2.8.0")
elif args[0] == "help":
    print("--locked --format --all --no-dev --dry-run --with-all-dependencies")
elif args[0] == "show":
    print(json.dumps({{"platform": [{{"name": "php", "version": "8.3.0"}}]}}))
elif args[0] == "validate":
    print("valid")
elif args[0] == "outdated":
    print(json.dumps({{"locked": [
        {{"name": "drupal/example", "version": "1.0.0", "latest": "1.1.0"}},
        {{"name": "custom/theme", "version": "2.0.0", "latest": "2.0.0"}}
    ]}}))
elif args[0] == "audit":
    print(json.dumps({{"advisories": []}}))
elif args[0] == "update":
    print("Upgrading drupal/example (1.0.0 => 1.1.0)", file=sys.stderr)
"""
    )
    composer.chmod(0o755)
    out, err = StringIO(), StringIO()
    app = Application(ConsoleOutputHandler(out_stream=out, err_stream=err))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "drupal-scout",
            "updates",
            "-d",
            str(update_project),
            "--modules",
            "--composer-path",
            str(composer),
            "-f",
            "json",
        ],
    )
    await app.run()
    report = json.loads(out.getvalue())
    assert report["status"] == "complete"
    assert report["context"]["php_version"] == "8.3.0"
    assert report["results"][0]["installability"]["status"] == "installable"
    assert all(row["security"]["status"] == "none_found" for row in report["results"])
    assert before == {
        name: (update_project / name).read_bytes()
        for name in ("composer.json", "composer.lock")
    }


@pytest.mark.asyncio
async def test_automatic_checks_summary(update_project, monkeypatch):
    outdated = {
        "locked": [
            {"name": "drupal/core", "version": "10.3.0", "latest": "10.3.1"},
            {
                "name": "drupal/core-recommended",
                "version": "10.3.0",
                "latest": "10.3.1",
            },
            {"name": "drupal/example", "version": "1.0.0", "latest": "1.1.0"},
            {"name": "custom/theme", "version": "2.0.0", "latest": "2.0.0"},
        ]
    }
    audit = {
        "advisories": {"drupal/example": [{"advisoryId": "A-1", "title": "Issue"}]}
    }
    runner = FakeRunner(
        responses={
            "outdated": result(json.dumps(outdated)),
            "audit": result(json.dumps(audit), code=1),
            "update": result(stderr="Your requirements could not be resolved", code=2),
        }
    )
    monkeypatch.setattr("drupal_scout.composer.ComposerRunner", lambda *a, **k: runner)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "drupal-scout",
            "updates",
            "-d",
            str(update_project),
        ],
    )
    output = StringIO()
    app = Application(ConsoleOutputHandler(out_stream=output, err_stream=StringIO()))
    await app.run()
    text = output.getvalue()
    assert any(call[0] == "audit" for call in runner.calls)
    assert any(call[0] == "update" for call in runner.calls)
    assert "OK = installable" in text
    assert "Advisories" in text
    assert "A-1" not in text
    assert "BLOCKED" in text


@pytest.mark.asyncio
async def test_update_details_checks_only_the_requested_package(
    update_project, monkeypatch
):
    outdated = {
        "locked": [
            {"name": "drupal/example", "version": "1.0.0", "latest": "1.1.0"},
            {"name": "custom/theme", "version": "2.0.0", "latest": "2.1.0"},
        ]
    }
    audit = {
        "advisories": {"drupal/example": [{"advisoryId": "A-1", "title": "Issue"}]}
    }
    runner = FakeRunner(
        responses={
            "outdated": result(json.dumps(outdated)),
            "audit": result(json.dumps(audit), code=1),
            "update": result(stderr="Your requirements could not be resolved", code=2),
        }
    )
    monkeypatch.setattr("drupal_scout.composer.ComposerRunner", lambda *a, **k: runner)
    monkeypatch.setattr(
        sys,
        "argv",
        ["drupal-scout", "module-status", "example", "-d", str(update_project)],
    )
    output = StringIO()
    app = Application(ConsoleOutputHandler(out_stream=output, err_stream=StringIO()))
    await app.run()
    text = output.getvalue()
    assert "A-1" in text
    assert "drupal/example" in text
    assert "custom/theme" not in text
    assert sum(call[0] == "update" for call in runner.calls) == 1
    assert any(
        call[0] == "outdated" and "drupal/example*" in call for call in runner.calls
    )


@pytest.mark.asyncio
async def test_update_details_json_keeps_full_findings(update_project, monkeypatch):
    outdated = {
        "locked": [{"name": "drupal/example", "version": "1.0.0", "latest": "1.0.0"}]
    }
    audit = {
        "advisories": {"drupal/example": [{"advisoryId": "A-1", "title": "Issue"}]}
    }
    runner = FakeRunner(
        responses={
            "outdated": result(json.dumps(outdated)),
            "audit": result(json.dumps(audit), code=1),
        }
    )
    monkeypatch.setattr("drupal_scout.composer.ComposerRunner", lambda *a, **k: runner)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "drupal-scout",
            "module-status",
            "drupal/example",
            "-d",
            str(update_project),
            "-f",
            "json",
        ],
    )
    output = StringIO()
    await Application(
        ConsoleOutputHandler(out_stream=output, err_stream=StringIO())
    ).run()
    report = json.loads(output.getvalue())
    assert report["context"]["target_package"] == "drupal/example"
    assert report["results"][0]["security"]["advisories"][0]["id"] == "A-1"
    assert not any(call[0] == "update" for call in runner.calls)


@pytest.mark.asyncio
async def test_details_missing_package_is_error(update_project, monkeypatch, capsys):
    runner = FakeRunner()
    monkeypatch.setattr("drupal_scout.composer.ComposerRunner", lambda *a, **k: runner)
    monkeypatch.setattr(
        sys,
        "argv",
        ["drupal-scout", "module-status", "missing", "-d", str(update_project)],
    )
    with pytest.raises(SystemExit) as exc:
        await Application().run()
    assert exc.value.code == 1
    assert "not found" in capsys.readouterr().err
    assert runner.calls == []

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
    for conflicting in (
        ["updates", "--core", "--all"],
        ["updates", "--modules", "--themes"],
    ):
        with pytest.raises(SystemExit) as exc:
            parser.parse_args(conflicting)
        assert exc.value.code == 2
    assert parser.parse_args(["updates", "--themes"]).update_scope == "themes"


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ([], []),
        (["--kind", "major"], [{"major"}]),
        (["--kind", "minor, patch"], [{"minor", "patch"}]),
        (["--kind", "major", "--kind", "all"], [{"major"}, {"all"}]),
    ],
)
def test_kind_parser_accumulates_values(options, expected):
    parser = Application().get_argparser_configuration(ArgumentParser())
    parsed = parser.parse_args(["updates", *options])
    assert parsed.kind == expected


@pytest.mark.parametrize(
    "value", ["", "  ", "major,", ",minor", "major,,patch", "security"]
)
def test_kind_parser_rejects_invalid_values(value):
    parser = Application().get_argparser_configuration(ArgumentParser())
    with pytest.raises(SystemExit) as exc:
        parser.parse_args(["updates", "--kind", value])
    assert exc.value.code == 2


def test_module_status_does_not_accept_kind_or_themes():
    parser = Application().get_argparser_configuration(ArgumentParser())
    for args in (
        ["module-status", "core", "--kind", "minor"],
        ["module-status", "core", "--themes"],
    ):
        with pytest.raises(SystemExit) as exc:
            parser.parse_args(args)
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


@pytest.mark.parametrize("command", ["updates", "module-status"])
def test_with_dev_replaces_include_dev(command):
    parser = Application().get_argparser_configuration(ArgumentParser())
    prefix = [command, *(["custom/dev"] if command == "module-status" else [])]
    args = parser.parse_args([*prefix, "--with-dev", "--include", "security"])
    assert args.include_dev
    assert set().union(*args.include) == {"security"}
    with pytest.raises(SystemExit) as exc:
        parser.parse_args([*prefix, "--include-dev"])
    assert exc.value.code == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["updates", "module-status"])
async def test_with_dev_includes_dev_packages(update_project, monkeypatch, command):
    runner = FakeRunner(False)
    monkeypatch.setattr("drupal_scout.composer.ComposerRunner", lambda *a, **k: runner)
    args = ["drupal-scout", command]
    if command == "module-status":
        args.append("custom/dev")
    args.extend(["-d", str(update_project), "--with-dev", "-f", "json"])
    monkeypatch.setattr(sys, "argv", args)
    output = StringIO()
    with pytest.raises(SystemExit) as exc:
        await Application(
            ConsoleOutputHandler(out_stream=output, err_stream=StringIO())
        ).run()
    assert exc.value.code == 1
    report = json.loads(output.getvalue())
    assert report["context"]["include_dev"] is True
    assert "custom/dev" in [row["name"] for row in report["results"]]
    assert all(row["security"]["status"] == "not_checked" for row in report["results"])


@pytest.mark.parametrize("command", ["updates", "module-status"])
@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ([], set()),
        (["--include", "install"], {"install"}),
        (["--include", "security"], {"security"}),
        (["--include", "install, security"], {"install", "security"}),
        (
            ["--include", "security", "--include", "install,security"],
            {"install", "security"},
        ),
    ],
)
def test_include_parser_accumulates_checks(command, options, expected):
    parser = Application().get_argparser_configuration(ArgumentParser())
    args = [command, *(["core"] if command == "module-status" else []), *options]
    parsed = parser.parse_args(args)
    assert set().union(*parsed.include) == expected


@pytest.mark.parametrize("command", ["updates", "module-status"])
@pytest.mark.parametrize(
    "value", ["", "  ", "install,", ",security", "install,,security", "other"]
)
def test_include_parser_rejects_invalid_values(command, value):
    parser = Application().get_argparser_configuration(ArgumentParser())
    args = [
        command,
        *(["core"] if command == "module-status" else []),
        "--include",
        value,
    ]
    with pytest.raises(SystemExit) as exc:
        parser.parse_args(args)
    assert exc.value.code == 2


@pytest.mark.asyncio
async def test_invalid_include_is_rejected_before_runner_access(monkeypatch):
    monkeypatch.setattr(
        "drupal_scout.composer.ComposerRunner",
        lambda *args, **kwargs: pytest.fail("runner should not be constructed"),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["drupal-scout", "updates", "-d", "/nonexistent", "--include", "install,bad"],
    )
    with pytest.raises(SystemExit) as exc:
        await Application().run()
    assert exc.value.code == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["updates", "module-status"])
@pytest.mark.parametrize(
    ("include", "install", "security"),
    [
        ([], False, False),
        (["--include", "install"], True, False),
        (["--include", "security"], False, True),
        (["--include", "install,security"], True, True),
    ],
)
async def test_cli_executes_only_included_checks(
    update_project, monkeypatch, command, include, install, security
):
    outdated = {
        "locked": [
            {"name": "drupal/core", "version": "10.3.0", "latest": "10.3.1"},
            {
                "name": "drupal/core-recommended",
                "version": "10.3.0",
                "latest": "10.3.1",
            },
            {"name": "drupal/example", "version": "1.0.0", "latest": "1.1.0"},
            {"name": "custom/theme", "version": "2.0.0", "latest": "2.1.0"},
        ]
    }
    runner = FakeRunner(
        responses={
            "outdated": result(json.dumps(outdated)),
            "audit": result('{"advisories": []}'),
            "update": result(stderr="Your requirements could not be resolved", code=2),
        }
    )
    monkeypatch.setattr("drupal_scout.composer.ComposerRunner", lambda *a, **k: runner)
    args = [
        "drupal-scout",
        command,
        *(["core"] if command == "module-status" else []),
        "-d",
        str(update_project),
        "-f",
        "json",
        *include,
    ]
    monkeypatch.setattr(sys, "argv", args)
    output = StringIO()
    await Application(
        ConsoleOutputHandler(out_stream=output, err_stream=StringIO())
    ).run()
    report = json.loads(output.getvalue())
    assert any(call[0] == "update" for call in runner.calls) is install
    assert any(call[0] == "audit" for call in runner.calls) is security
    assert all(
        row["installability"]["status"] == ("blocked" if install else "not_checked")
        for row in report["results"]
    )
    assert all(
        row["security"]["status"] == ("none_found" if security else "not_checked")
        for row in report["results"]
    )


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
    assert ("Loading project inventory" in err.getvalue()) is visible
    assert "Loading project inventory" not in out.getvalue()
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
    assert "Loading project inventory" in output
    assert "\x1b[2K" in output
    assert "Drupal Scout update report" in output
    assert output.index("Loading project inventory") < output.index(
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
    assert data["results"][0]["security"]["status"] == "not_checked"


@pytest.mark.asyncio
async def test_cli_table_includes_requested_check_columns(update_project, monkeypatch):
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
            "--include",
            "install,security",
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
            "--include",
            "install,security",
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
@pytest.mark.parametrize(
    ("include", "expected_help"),
    [
        (None, {"outdated", "validate"}),
        ("install", {"outdated", "validate", "update", "prohibits"}),
        ("security", {"outdated", "validate", "audit"}),
        ("install,security", {"outdated", "validate", "update", "prohibits", "audit"}),
    ],
)
async def test_cli_real_runner_only_probes_selected_capabilities(
    update_project, tmp_path, monkeypatch, include, expected_help
):
    log = tmp_path / "calls"
    composer = tmp_path / "fake-composer"
    composer.write_text(
        f"""#!{sys.executable}
import json, sys
args = sys.argv[3:]
with open({str(log)!r}, "a") as stream:
    stream.write(json.dumps(args) + "\\n")
if args == ["--version"]:
    print("Composer version 2.8.0")
elif args[0] == "help":
    print("--locked --format --all --no-dev --dry-run --with-all-dependencies")
elif args[0] == "show":
    print(json.dumps({{"platform": [{{"name": "php", "version": "8.3"}}]}}))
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
    args = [
        "drupal-scout",
        "updates",
        "-d",
        str(update_project),
        "--modules",
        "--composer-path",
        str(composer),
        "-f",
        "json",
    ]
    if include:
        args.extend(["--include", include])
    monkeypatch.setattr(sys, "argv", args)
    output = StringIO()
    await Application(
        ConsoleOutputHandler(out_stream=output, err_stream=StringIO())
    ).run()
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    assert {call[1] for call in calls if call[0] == "help"} == expected_help
    assert any(call[0] == "update" for call in calls) is ("update" in expected_help)
    assert any(call[0] == "audit" for call in calls) is ("audit" in expected_help)
    assert json.loads(output.getvalue())["status"] == "complete"


@pytest.mark.asyncio
async def test_requested_checks_summary(update_project, monkeypatch):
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
    monkeypatch.setenv("COLUMNS", "200")
    monkeypatch.setattr("drupal_scout.composer.ComposerRunner", lambda *a, **k: runner)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "drupal-scout",
            "updates",
            "-d",
            str(update_project),
            "--include",
            "install,security",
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
    assert "drupal/core" in text
    assert "drupal/example" in text
    assert "custom/theme" not in text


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
        [
            "drupal-scout",
            "module-status",
            "example",
            "-d",
            str(update_project),
            "--include",
            "install,security",
        ],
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
            "--include",
            "security",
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


@pytest.mark.asyncio
async def test_cli_updates_filters_clean_up_to_date_and_keeps_json_and_module_status(
    update_project, monkeypatch
):
    outdated = {
        "locked": [
            {"name": "drupal/core", "version": "10.3.0", "latest": "10.3.0"},
            {
                "name": "drupal/core-recommended",
                "version": "10.3.0",
                "latest": "10.3.0",
            },
            {"name": "drupal/example", "version": "1.0.0", "latest": "1.1.0"},
            {"name": "custom/theme", "version": "2.0.0", "latest": "2.0.0"},
        ]
    }
    audit = {
        "advisories": {
            "custom/theme": [{"advisoryId": "SA-THEME-1", "title": "Theme issue"}]
        }
    }
    runner = FakeRunner(
        responses={
            "outdated": result(json.dumps(outdated)),
            "audit": result(json.dumps(audit), code=1),
            "update": result(stderr="Your requirements could not be resolved", code=2),
        }
    )
    monkeypatch.setenv("COLUMNS", "200")
    monkeypatch.setattr("drupal_scout.composer.ComposerRunner", lambda *a, **k: runner)

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "drupal-scout",
            "updates",
            "-d",
            str(update_project),
            "--include",
            "install,security",
        ],
    )
    table_out = StringIO()
    await Application(
        ConsoleOutputHandler(out_stream=table_out, err_stream=StringIO())
    ).run()
    table_text = table_out.getvalue()
    assert "drupal/core" not in table_text
    assert "drupal/example" in table_text
    assert "custom/theme" in table_text

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "drupal-scout",
            "updates",
            "-d",
            str(update_project),
            "--include",
            "install,security",
            "-f",
            "json",
        ],
    )
    json_out = StringIO()
    await Application(
        ConsoleOutputHandler(out_stream=json_out, err_stream=StringIO())
    ).run()
    parsed = json.loads(json_out.getvalue())
    assert [row["name"] for row in parsed["results"]] == [
        "drupal/core",
        "drupal/example",
        "custom/theme",
    ]
    assert parsed["summary"]["updates"] == 1
    assert parsed["summary"]["blocked"] == 1
    assert parsed["summary"]["advisories"] == 1

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "drupal-scout",
            "module-status",
            "core",
            "-d",
            str(update_project),
            "--include",
            "install,security",
        ],
    )
    status_out = StringIO()
    await Application(
        ConsoleOutputHandler(out_stream=status_out, err_stream=StringIO())
    ).run()
    assert "drupal/core" in status_out.getvalue()


@pytest.mark.asyncio
async def test_cli_updates_omits_table_when_all_packages_clean_up_to_date(
    update_project, monkeypatch
):
    outdated = {
        "locked": [
            {"name": "drupal/core", "version": "10.3.0", "latest": "10.3.0"},
            {
                "name": "drupal/core-recommended",
                "version": "10.3.0",
                "latest": "10.3.0",
            },
            {"name": "drupal/example", "version": "1.0.0", "latest": "1.0.0"},
            {"name": "custom/theme", "version": "2.0.0", "latest": "2.0.0"},
        ]
    }
    runner = FakeRunner(responses={"outdated": result(json.dumps(outdated))})
    monkeypatch.setattr("drupal_scout.composer.ComposerRunner", lambda *a, **k: runner)

    monkeypatch.setattr(
        sys,
        "argv",
        ["drupal-scout", "updates", "-d", str(update_project)],
    )
    table_out = StringIO()
    await Application(
        ConsoleOutputHandler(out_stream=table_out, err_stream=StringIO())
    ).run()
    text = table_out.getvalue()
    assert "Project:" in text
    assert "core: no updates found" in text
    assert "modules: no updates found" in text
    assert "themes: no updates found" in text
    assert "Drupal Scout update report" not in text
    assert "drupal/core" not in text
    assert "drupal/example" not in text
    assert "custom/theme" not in text

    monkeypatch.setattr(
        sys,
        "argv",
        ["drupal-scout", "updates", "-d", str(update_project), "-f", "json"],
    )
    json_out = StringIO()
    await Application(
        ConsoleOutputHandler(out_stream=json_out, err_stream=StringIO())
    ).run()
    parsed = json.loads(json_out.getvalue())
    assert [row["name"] for row in parsed["results"]] == [
        "drupal/core",
        "drupal/example",
        "custom/theme",
    ]
    assert parsed["summary"]["updates"] == 0


@pytest.mark.asyncio
async def test_cli_updates_themes_and_kind_filtering(update_project, monkeypatch):
    outdated = {
        "locked": [
            {"name": "drupal/core", "version": "10.3.0", "latest": "11.0.0"},
            {
                "name": "drupal/core-recommended",
                "version": "10.3.0",
                "latest": "11.0.0",
            },
            {"name": "drupal/example", "version": "1.0.0", "latest": "1.1.0"},
            {"name": "custom/theme", "version": "2.0.0", "latest": "2.0.1"},
        ]
    }
    runner = FakeRunner(
        responses={
            "outdated": result(json.dumps(outdated)),
            "update": result("Upgrading custom/theme (2.0.0 => 2.0.1)"),
        }
    )
    monkeypatch.setenv("COLUMNS", "200")
    monkeypatch.setattr("drupal_scout.composer.ComposerRunner", lambda *a, **k: runner)

    # --themes selects only theme packages
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "drupal-scout",
            "updates",
            "-d",
            str(update_project),
            "--themes",
            "-f",
            "json",
        ],
    )
    themes_out = StringIO()
    await Application(
        ConsoleOutputHandler(out_stream=themes_out, err_stream=StringIO())
    ).run()
    themes_report = json.loads(themes_out.getvalue())
    assert [row["name"] for row in themes_report["results"]] == ["custom/theme"]
    assert themes_report["categories"] == {
        "core": "not_selected",
        "modules": "not_selected",
        "themes": "complete",
    }

    # --kind patch filters out major core & minor module, skips their installability checks
    runner.calls.clear()
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "drupal-scout",
            "updates",
            "-d",
            str(update_project),
            "--kind",
            "patch",
            "--include",
            "install",
            "-f",
            "json",
        ],
    )
    patch_out = StringIO()
    await Application(
        ConsoleOutputHandler(out_stream=patch_out, err_stream=StringIO())
    ).run()
    patch_report = json.loads(patch_out.getvalue())
    assert patch_report["context"]["update_kinds"] == ["patch"]
    assert [row["name"] for row in patch_report["results"]] == ["custom/theme"]
    assert patch_report["summary"]["updates"] == 1
    assert sum(call[0] == "update" for call in runner.calls) == 1

    # --kind major,all treats `all` as no restriction
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "drupal-scout",
            "updates",
            "-d",
            str(update_project),
            "--kind",
            "major",
            "--kind",
            "all",
            "-f",
            "json",
        ],
    )
    all_out = StringIO()
    await Application(
        ConsoleOutputHandler(out_stream=all_out, err_stream=StringIO())
    ).run()
    all_report = json.loads(all_out.getvalue())
    assert "update_kinds" not in all_report["context"]
    assert len(all_report["results"]) == 3

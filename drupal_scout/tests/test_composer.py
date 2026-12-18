import asyncio
import json
import os
import sys
from unittest.mock import AsyncMock

import pytest

from drupal_scout.composer import _OUTPUT_LIMIT, ComposerRunner, ProcessResult

HELP = {
    "outdated": "--locked --format=FORMAT --all --no-dev",
    "audit": "--locked --format=FORMAT --no-dev",
    "update": "--dry-run --with-all-dependencies --no-dev",
    "prohibits": "--locked",
    "validate": "Validate project files",
}


CONTAINER_ID = "a" * 64


def install_responses(
    runner, *, version="2.4.0", help_text=None, status="running", root=None
):
    calls = []
    root = root or runner.directory

    async def execute(*args):
        calls.append(args)
        if args[:2] == ("ddev", "describe"):
            return ProcessResult(
                0,
                json.dumps(
                    {
                        "raw": {
                            "status": status,
                            "approot": str(root),
                            "name": "example",
                            "services": {
                                "web": {
                                    "status": status,
                                    "full_name": "ddev-example-web",
                                }
                            },
                        }
                    }
                ),
                "",
            )
        if args[:3] == ("docker", "context", "inspect"):
            return ProcessResult(
                0,
                json.dumps(
                    [{"Endpoints": {"docker": {"Host": "unix:///var/run/docker.sock"}}}]
                ),
                "",
            )
        if args[:2] == ("docker", "inspect"):
            return ProcessResult(
                0,
                json.dumps(
                    [
                        {
                            "Id": CONTAINER_ID,
                            "State": {"Running": True},
                            "Mounts": [
                                {
                                    "Type": "bind",
                                    "Source": str(root),
                                    "Destination": "/var/www/html",
                                }
                            ],
                            "Config": {
                                "Env": ["DDEV_APPROOT=/var/www/html"],
                                "Labels": {
                                    "com.ddev.site-name": "example",
                                    "com.ddev.approot": str(root),
                                    "com.docker.compose.service": "web",
                                },
                            },
                        }
                    ]
                ),
                "",
            )
        if args == ("docker", "exec", CONTAINER_ID, "timeout", "--version"):
            return ProcessResult(0, "timeout (GNU coreutils) 9.0", "")
        if args[:2] == ("docker", "exec"):
            composer_args = args[args.index("composer") + 1 :]
        else:
            composer_args = args[1:]
        assert composer_args[:2] == ("--no-interaction", "--no-ansi")
        if composer_args[2:] == ("--version",):
            return ProcessResult(0, f"Composer version {version} 2024-01-01", "")
        if composer_args[2] == "help":
            return ProcessResult(0, (help_text or HELP)[composer_args[3]], "")
        return ProcessResult(7, '{"findings": true}', "advisory")

    runner._execute = AsyncMock(side_effect=execute)
    return calls


@pytest.mark.parametrize(
    ("requested", "path", "ddev", "selected"),
    [
        ("auto", None, False, "host"),
        ("auto", None, True, "ddev"),
        ("auto", "/some/composer", True, "host"),
        ("host", None, True, "host"),
        ("ddev", None, False, "ddev"),
    ],
)
async def test_selection_and_routing(tmp_path, requested, path, ddev, selected):
    root = tmp_path / "root"
    project = root / "nested" / "project"
    project.mkdir(parents=True)
    if ddev:
        (root / ".ddev").mkdir()
        (root / ".ddev" / "config.yaml").write_text("name: example\n")
    runner = ComposerRunner(project, requested, path)
    calls = install_responses(runner, root=root if ddev else project)

    assert runner.requested == requested
    assert runner.selected == selected
    assert runner.reason
    assert await runner.initialize()
    assert runner.version == "2.4.0"
    result = await runner.run("audit", "--locked", "--format=json")
    assert result == ProcessResult(7, '{"findings": true}', "advisory")
    if selected == "host":
        assert all(call[0] == (path or "composer") for call in calls)
    else:
        assert all(
            call[:2]
            in (
                ("ddev", "describe"),
                ("docker", "context"),
                ("docker", "inspect"),
                ("docker", "exec"),
            )
            for call in calls
        )
        assert all("start" not in call for call in calls)
        assert calls[-4][:2] == ("ddev", "describe")
        assert calls[-3][:2] == ("docker", "context")
        assert calls[-2][:2] == ("docker", "inspect")
        assert calls[-1][2:4] == (
            "--workdir",
            "/var/www/html/nested/project" if ddev else "/var/www/html",
        )
        assert calls[-1][-5:] == (
            "--no-interaction",
            "--no-ansi",
            "audit",
            "--locked",
            "--format=json",
        )


@pytest.mark.parametrize("version", ["2.4.0", "2.9.4", "3.0.0"])
async def test_supported_versions(tmp_path, version):
    runner = ComposerRunner(tmp_path)
    install_responses(runner, version=version)
    assert await runner.initialize()
    assert runner.version == version


@pytest.mark.parametrize(
    ("install", "security", "expected"),
    [
        (False, False, {"outdated", "validate"}),
        (True, False, {"outdated", "validate", "update", "prohibits"}),
        (False, True, {"outdated", "validate", "audit"}),
        (True, True, set(HELP)),
    ],
)
async def test_capability_probes_follow_selected_checks(
    tmp_path, install, security, expected
):
    runner = ComposerRunner(
        tmp_path, check_installability=install, check_security=security
    )
    calls = install_responses(runner)
    assert await runner.initialize()
    assert {call[-1] for call in calls if "help" in call} == expected


async def test_quick_mode_ignores_missing_optional_capabilities(tmp_path):
    runner = ComposerRunner(tmp_path, check_installability=False, check_security=False)
    help_text = {**HELP, "audit": "", "update": "", "prohibits": ""}
    calls = install_responses(runner, help_text=help_text)
    assert await runner.initialize()
    assert {call[-1] for call in calls if "help" in call} == {"outdated", "validate"}


async def test_successful_retry_restores_selection_reason(tmp_path):
    runner = ComposerRunner(tmp_path)
    install_responses(runner, version="2.3.0")
    assert not await runner.initialize()
    install_responses(runner)
    assert await runner.initialize()
    assert runner.reason == "no DDEV project detected"


@pytest.mark.parametrize("version", ["2.3.10", "1.10.0", "not-a-version"])
async def test_unsupported_version_falls_back(tmp_path, version):
    runner = ComposerRunner(tmp_path)
    calls = install_responses(runner, version=version)
    assert not await runner.initialize()
    assert "version" in runner.reason.lower() or "unsupported" in runner.reason
    assert (await runner.run("audit")).error
    assert len(calls) == 1


@pytest.mark.parametrize("command", list(HELP))
async def test_missing_command_or_option_fails_initialization(tmp_path, command):
    runner = ComposerRunner(tmp_path)
    help_text = dict(HELP)
    if command == "validate":
        install_responses(runner)
        original = runner._execute.side_effect

        async def execute(*args):
            if args[-2:] == ("help", "validate"):
                return ProcessResult(1, "", "command not found")
            return await original(*args)

        runner._execute.side_effect = execute
    else:
        help_text[command] = "--locked-other"
        install_responses(runner, help_text=help_text)
    assert not await runner.initialize()
    assert command in runner.reason


@pytest.mark.parametrize("status", ["stopped", "starting", None])
async def test_ddev_not_running_never_runs_composer_or_falls_back(tmp_path, status):
    runner = ComposerRunner(tmp_path, "ddev")
    calls = install_responses(runner, status=status)
    assert not await runner.initialize()
    assert "running" in runner.reason
    assert runner.selected == "ddev"
    assert calls == [("ddev", "describe", "--json-output", "--skip-hooks")]


@pytest.mark.parametrize(
    ("status", "stopped"),
    [("stopped", True), ("starting", False), (None, False), ("running", False)],
)
async def test_only_confirmed_stopped_ddev_is_eligible_for_fallback(
    tmp_path, status, stopped
):
    runner = ComposerRunner(tmp_path, "ddev")
    install_responses(runner, status=status)
    await runner.initialize()
    assert runner.ddev_stopped is stopped


async def test_stopped_ddev_requires_matching_project_root(tmp_path):
    runner = ComposerRunner(tmp_path, "ddev")
    install_responses(runner, status="stopped", root=tmp_path / "other")
    assert not await runner.initialize()
    assert not runner.ddev_stopped


async def test_ddev_status_must_remain_running(tmp_path):
    runner = ComposerRunner(tmp_path, "ddev")
    calls = install_responses(runner)
    assert await runner.initialize()
    runner._execute.side_effect = lambda *args: ProcessResult(0, "not json", "")
    result = await runner.run("audit")
    assert result.error and "running" in result.error
    assert runner._execute.call_args.args[:2] == ("ddev", "describe")
    assert calls


@pytest.mark.parametrize(
    "failure",
    [
        "wrong-project",
        "wrong-root",
        "stopped",
        "unmapped",
        "volume",
        "overlay",
        "remote",
        "no-timeout",
    ],
)
async def test_ddev_refuses_unverified_container(tmp_path, failure):
    runner = ComposerRunner(tmp_path, "ddev")
    calls = install_responses(runner)
    original = runner._execute.side_effect

    async def execute(*args):
        response = await original(*args)
        if failure == "remote" and args[:3] == ("docker", "context", "inspect"):
            return ProcessResult(
                0,
                json.dumps([{"Endpoints": {"docker": {"Host": "tcp://example:2375"}}}]),
                "",
            )
        if args[:2] == ("docker", "inspect"):
            container = json.loads(response.stdout)
            if failure == "wrong-project":
                container[0]["Config"]["Labels"]["com.ddev.site-name"] = "other"
            elif failure == "wrong-root":
                container[0]["Config"]["Labels"]["com.ddev.approot"] = str(
                    tmp_path.parent
                )
            elif failure == "stopped":
                container[0]["State"]["Running"] = False
            elif failure == "unmapped":
                container[0]["Config"]["Env"] = ["DDEV_APPROOT=/other"]
            elif failure == "volume":
                container[0]["Mounts"][0]["Type"] = "volume"
            elif failure == "overlay":
                container[0]["Mounts"].append(
                    {"Type": "volume", "Destination": "/var/www/html"}
                )
            return ProcessResult(0, json.dumps(container), "")
        if failure == "no-timeout" and args[-2:] == ("timeout", "--version"):
            return ProcessResult(127, "", "missing")
        return response

    runner._execute.side_effect = execute
    assert not await runner.initialize()
    assert runner.selected == "ddev"
    assert not any("composer" in call for call in calls)


async def test_ddev_container_stops_after_inspection(tmp_path):
    runner = ComposerRunner(tmp_path, "ddev")
    calls = install_responses(runner)
    original = runner._execute.side_effect

    async def execute(*args):
        if "composer" in args:
            calls.append(args)
            return ProcessResult(1, "", "container is not running")
        return await original(*args)

    runner._execute.side_effect = execute
    assert not await runner.initialize()
    assert "exit code 1" in runner.reason
    assert not any("start" in call for call in calls)


async def test_ddev_rejects_directory_outside_described_project(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    runner = ComposerRunner(project, "ddev")
    calls = install_responses(runner, root=tmp_path / "other")
    assert not await runner.initialize()
    assert len(calls) == 1


async def test_ddev_rejects_overlay_on_requested_directory(tmp_path):
    project = tmp_path / "nested"
    project.mkdir()
    runner = ComposerRunner(project, "ddev")
    calls = install_responses(runner, root=tmp_path)
    original = runner._execute.side_effect

    async def execute(*args):
        response = await original(*args)
        if args[:2] == ("docker", "inspect"):
            container = json.loads(response.stdout)
            container[0]["Mounts"].append(
                {"Type": "volume", "Destination": "/var/www/html/nested"}
            )
            return ProcessResult(0, json.dumps(container), "")
        return response

    runner._execute.side_effect = execute
    assert not await runner.initialize()
    assert not any("composer" in call for call in calls)


async def test_ddev_rejects_remote_docker_host_environment(tmp_path, monkeypatch):
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    monkeypatch.setenv("DOCKER_HOST", "ssh://example")
    runner = ComposerRunner(tmp_path, "ddev")
    calls = install_responses(runner)
    assert not await runner.initialize()
    assert "local Docker endpoint" in runner.reason
    assert len(calls) == 1


async def test_ddev_subprocess_boundary_preserves_nonzero_output(tmp_path, monkeypatch):
    root = tmp_path / "project"
    project = root / "nested space"
    project.mkdir(parents=True)
    binary_dir = tmp_path / "bin"
    binary_dir.mkdir()
    status = {
        "raw": {
            "status": "running",
            "approot": str(root),
            "name": "example",
            "services": {"web": {"status": "running", "full_name": "ddev-example-web"}},
        }
    }
    inspected = [
        {
            "Id": CONTAINER_ID,
            "State": {"Running": True},
            "Mounts": [
                {"Type": "bind", "Source": str(root), "Destination": "/var/www/html"}
            ],
            "Config": {
                "Env": ["DDEV_APPROOT=/var/www/html"],
                "Labels": {
                    "com.ddev.site-name": "example",
                    "com.ddev.approot": str(root),
                    "com.docker.compose.service": "web",
                },
            },
        }
    ]
    script = f"""#!{sys.executable}
import json, os, sys
args = sys.argv[1:]
if os.path.basename(sys.argv[0]) == 'ddev':
    print(json.dumps({status!r}))
elif args[0] == 'inspect':
    print(json.dumps({inspected!r}))
elif args[:2] == ['context', 'inspect']:
    print(json.dumps([{{"Endpoints": {{"docker": {{"Host": "unix:///var/run/docker.sock"}}}}}}]))
elif args[-2:] == ['timeout', '--version']:
    print('timeout (GNU coreutils) 9.0')
else:
    with open({str(tmp_path / "calls.jsonl")!r}, 'a') as log:
        log.write(json.dumps([os.getcwd(), args]) + '\\n')
    composer = args[args.index('composer') + 1:]
    if composer[-1] == '--version':
        print('Composer version 2.4.0')
    elif 'help' in composer:
        print({HELP!r}[composer[-1]])
    else:
        print('{{"advisories": [1]}}')
        print('audit warning', file=sys.stderr)
        sys.exit(7)
"""
    for binary in ("ddev", "docker"):
        path = binary_dir / binary
        path.write_text(script)
        path.chmod(0o755)
    monkeypatch.setenv("PATH", str(binary_dir) + os.pathsep + os.environ["PATH"])
    runner = ComposerRunner(project, "ddev")
    assert await runner.initialize()
    result = await runner.run("audit", "--locked", "--format=json")
    assert result == ProcessResult(7, '{"advisories": [1]}\n', "audit warning\n")
    cwd, args = json.loads((tmp_path / "calls.jsonl").read_text().splitlines()[-1])
    assert cwd == str(project)
    assert args[:3] == ["exec", "--workdir", "/var/www/html/nested space"]
    assert args[-5:] == [
        "--no-interaction",
        "--no-ansi",
        "audit",
        "--locked",
        "--format=json",
    ]


async def test_real_process_arguments_working_directory_and_noninteractive(tmp_path):
    runner = ComposerRunner(tmp_path, composer_path=sys.executable)
    script = (
        "import json, os, sys; "
        "print(json.dumps([os.getcwd(), sys.argv[1:], "
        "os.environ['COMPOSER_NO_INTERACTION'], sys.stdin.read()]))"
    )
    result = await runner._execute(
        sys.executable, "-c", script, "space and ; punctuation"
    )
    assert result.error is None
    assert json.loads(result.stdout) == [
        str(tmp_path),
        ["space and ; punctuation"],
        "1",
        "",
    ]


async def test_real_subprocess_failures_and_output_bound(tmp_path):
    runner = ComposerRunner(tmp_path)
    result = await runner._execute(
        sys.executable,
        "-c",
        "import sys; print('x'); print('bad', file=sys.stderr); sys.exit(9)",
    )
    assert result == ProcessResult(9, "x\n", "bad\n")
    result = await runner._execute(str(tmp_path / "missing"))
    assert result.returncode is None and "execute" in result.error
    result = await runner._execute(
        sys.executable,
        "-c",
        f"import sys; sys.stdout.write('a'*{_OUTPUT_LIMIT + 50}); sys.stderr.write('b'*{_OUTPUT_LIMIT + 50})",
    )
    assert result.returncode == 0 and result.error
    assert len(result.stdout) == len(result.stderr) == _OUTPUT_LIMIT


async def test_timeout_and_cancellation_kill_subprocess(tmp_path, monkeypatch):
    runner = ComposerRunner(tmp_path, timeout=0.1)
    original = asyncio.create_subprocess_exec
    processes = []

    async def create(*args, **kwargs):
        process = await original(*args, **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create)
    result = await runner._execute(sys.executable, "-c", "import time; time.sleep(10)")
    assert result.returncode is None and "timed out" in result.error
    assert processes[-1].returncode is not None
    task = asyncio.create_task(
        runner._execute(sys.executable, "-c", "import time; time.sleep(10)")
    )
    while len(processes) < 2:
        await asyncio.sleep(0.001)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert processes[-1].returncode is not None


async def test_cancellation_during_spawn_reaps_created_child(tmp_path, monkeypatch):
    runner = ComposerRunner(tmp_path)
    original = asyncio.create_subprocess_exec
    started, release = asyncio.Event(), asyncio.Event()
    processes = []

    async def delayed_create(*args, **kwargs):
        process = await original(*args, **kwargs)
        processes.append(process)
        started.set()
        await release.wait()
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", delayed_create)
    task = asyncio.create_task(
        runner._execute(sys.executable, "-c", "import time; time.sleep(10)")
    )
    try:
        await asyncio.wait_for(started.wait(), 2)
        task.cancel()
        await asyncio.sleep(0)
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert processes[0].returncode is not None
    finally:
        if processes and processes[0].returncode is None:
            processes[0].kill()
            await processes[0].wait()


async def test_cancellation_reaps_all_concurrent_owned_children(tmp_path, monkeypatch):
    runner = ComposerRunner(tmp_path)
    original = asyncio.create_subprocess_exec
    ready = asyncio.Event()
    processes = []

    async def create(*args, **kwargs):
        process = await original(*args, **kwargs)
        processes.append(process)
        if len(processes) == 3:
            ready.set()
        return process

    async def run_all():
        await asyncio.gather(
            *[
                runner._execute(sys.executable, "-c", "import time; time.sleep(10)")
                for _ in range(3)
            ]
        )

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create)
    task = asyncio.create_task(run_all())
    try:
        await asyncio.wait_for(ready.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert all(process.returncode is not None for process in processes)
    finally:
        for process in processes:
            if process.returncode is None:
                process.kill()
                await process.wait()


async def test_ddev_cancellation_records_unconfirmed_container_cleanup(tmp_path):
    runner = ComposerRunner(tmp_path, "ddev")
    calls = install_responses(runner)
    original = runner._execute.side_effect
    started = asyncio.Event()

    async def execute(*args):
        if "composer" in args:
            started.set()
            await asyncio.Event().wait()
        return await original(*args)

    runner._execute.side_effect = execute
    task = asyncio.create_task(runner.initialize())
    await asyncio.wait_for(started.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert runner.ddev_interrupted
    assert runner.selected == "ddev"
    assert not any("kill" in call or "stop" in call for call in calls)


async def test_ddev_timeout_records_unconfirmed_container_cleanup(tmp_path):
    runner = ComposerRunner(tmp_path, "ddev")
    install_responses(runner)
    original = runner._execute.side_effect

    async def execute(*args):
        if "composer" in args:
            return ProcessResult(None, "", "", "process timed out")
        return await original(*args)

    runner._execute.side_effect = execute
    assert not await runner.initialize()
    assert runner.ddev_cleanup_unconfirmed


@pytest.mark.skipif(os.name != "posix", reason="POSIX process groups")
async def test_timeout_reaps_children_holding_output_open(tmp_path):
    runner = ComposerRunner(tmp_path, timeout=0.1)
    script = (
        "import subprocess, sys; "
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(10)'])"
    )
    result = await asyncio.wait_for(
        runner._execute(sys.executable, "-c", script), timeout=2
    )
    assert result.error and "timed out" in result.error


@pytest.mark.parametrize(
    "kwargs",
    [
        {"runner": "other"},
        {"runner": "ddev", "composer_path": "composer"},
        {"timeout": 0},
        {"timeout": float("inf")},
        {"composer_path": ""},
    ],
)
def test_invalid_configuration(tmp_path, kwargs):
    with pytest.raises(ValueError):
        ComposerRunner(tmp_path, **kwargs)


@pytest.mark.asyncio
async def test_run_per_command_timeout_overrides_host_and_ddev(tmp_path):
    host = ComposerRunner(tmp_path, runner="host", timeout=60)
    host._ready = True
    seen: list[tuple[tuple[str, ...], float | None]] = []

    async def fake_execute(*command, timeout=None):
        seen.append((command, timeout))
        return ProcessResult(0, "", "", None)

    host._execute = fake_execute
    await host.run("update", "--dry-run", timeout=30.0)
    assert seen[-1][1] == 30.0

    with pytest.raises(ValueError, match="timeout"):
        await host.run("update", timeout=0)

    ddev = ComposerRunner(tmp_path, runner="ddev", timeout=60)
    ddev._ready = True
    ddev._timeout_container = "0" * 64
    seen.clear()

    async def fake_ddev_execute(*command, timeout=None):
        seen.append((command, timeout))
        if command[:2] == ("ddev", "describe"):
            return ProcessResult(
                0,
                json.dumps(
                    {
                        "raw": {
                            "name": "site",
                            "approot": str(tmp_path),
                            "status": "running",
                            "services": {
                                "web": {"full_name": "c1", "status": "running"}
                            },
                        }
                    }
                ),
                "",
                None,
            )
        if command[:2] == ("docker", "inspect"):
            return ProcessResult(
                0,
                json.dumps(
                    [
                        {
                            "Id": "0" * 64,
                            "State": {"Running": True},
                            "Config": {
                                "Labels": {
                                    "com.ddev.site-name": "site",
                                    "com.docker.compose.service": "web",
                                    "com.ddev.approot": str(tmp_path),
                                },
                                "Env": ["DDEV_APPROOT=/var/www/html"],
                            },
                            "Mounts": [
                                {
                                    "Type": "bind",
                                    "Source": str(tmp_path),
                                    "Destination": "/var/www/html",
                                }
                            ],
                        }
                    ]
                ),
                "",
                None,
            )
        return ProcessResult(0, "", "", None)

    ddev._execute = fake_ddev_execute
    ddev._execute_endpoint = "unix:///var/run/docker.sock"
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("DOCKER_HOST", "unix:///var/run/docker.sock")
        mp.delenv("DOCKER_CONTEXT", raising=False)
        await ddev.run("update", "--dry-run", timeout=30.0)
    exec_call, exec_timeout = seen[-1]
    assert exec_timeout == 30.0
    assert "31.0s" in exec_call

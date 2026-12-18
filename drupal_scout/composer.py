"""Asynchronous, bounded access to the selected project's Composer."""

import asyncio
import json
import math
import os
import re
import signal
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

_OUTPUT_LIMIT = 1024 * 1024
_CAPABILITIES = {
    "outdated": ("--locked", "--format", "--all", "--no-dev"),
    "audit": ("--locked", "--format", "--no-dev"),
    "update": ("--dry-run", "--with-all-dependencies", "--no-dev"),
    "prohibits": ("--locked",),
    "validate": (),
}


@dataclass(frozen=True)
class ProcessResult:
    returncode: int | None
    stdout: str
    stderr: str
    error: str | None = None


class ComposerRunner:
    """Run Composer without switching away from the selected environment.

    Each stream is limited to 1 MiB; exceeding that limit marks the result
    incomplete. ``error`` denotes an execution failure, not a nonzero exit.
    DDEV execution requires a locally bound project and GNU timeout in the
    running web container; DDEV command hooks and sync flushing are not run.
    """

    def __init__(
        self,
        directory: Path,
        runner: str = "auto",
        composer_path: str | Path | None = None,
        timeout: float = 60,
        *,
        check_installability: bool = True,
        check_security: bool = True,
    ) -> None:
        if runner not in ("auto", "host", "ddev"):
            raise ValueError("runner must be auto, host, or ddev")
        if runner == "ddev" and composer_path is not None:
            raise ValueError("composer_path cannot be used with ddev")
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be positive and finite")
        if composer_path is not None and not os.fspath(composer_path):
            raise ValueError("composer_path must not be empty")

        self.directory = Path(directory).resolve()
        self.requested = runner
        self.composer_path = (
            os.fspath(composer_path) if composer_path is not None else None
        )
        self.timeout = timeout
        self.check_installability = check_installability
        self.check_security = check_security
        self.version: str | None = None
        self.ddev_stopped = False
        self.ddev_interrupted = False
        self.ddev_cleanup_unconfirmed = False
        self.ddev_exec_active = 0
        self._ready = False
        self._semaphore = asyncio.Semaphore(4)
        self._timeout_container: str | None = None
        if runner == "auto":
            if self.composer_path is not None:
                self.selected, self.reason = "host", "explicit Composer executable"
            elif any(
                (parent / ".ddev" / "config.yaml").is_file()
                for parent in (self.directory, *self.directory.parents)
            ):
                self.selected, self.reason = "ddev", "DDEV project detected"
            else:
                self.selected, self.reason = "host", "no DDEV project detected"
        else:
            self.selected, self.reason = runner, "explicit runner selection"
        self._selection_reason = self.reason

    async def initialize(self) -> bool:
        """Check the selected runner, Composer version, and required options."""
        self._ready = False
        self.version = None
        self.ddev_stopped = False
        self.ddev_interrupted = False
        self.ddev_cleanup_unconfirmed = False
        self.reason = self._selection_reason
        async with self._semaphore:
            result = await self._composer("--version")
            if result.error or result.returncode != 0:
                self.reason = self._failure("Composer version probe", result)
                return False
            match = re.search(
                r"\bComposer version\s+(\d+)\.(\d+)\.(\d+)\b", result.stdout
            )
            if not match:
                self.reason = "Composer version probe returned an unrecognized version"
                return False
            self.version = ".".join(match.groups())
            if tuple(map(int, match.groups())) < (2, 4, 0):
                self.reason = (
                    f"Composer {self.version} is unsupported; 2.4 or newer is required"
                )
                return False
            for command, options in _CAPABILITIES.items():
                if command == "audit" and not self.check_security:
                    continue
                if command in ("update", "prohibits") and not self.check_installability:
                    continue
                result = await self._composer("help", command)
                if result.error or result.returncode != 0:
                    self.reason = self._failure(
                        f"Composer {command} capability probe", result
                    )
                    return False
                missing = [
                    option
                    for option in options
                    if not re.search(
                        rf"(?<![\w-]){re.escape(option)}(?![\w-])", result.stdout
                    )
                ]
                if missing:
                    self.reason = f"Composer {command} lacks required options: {', '.join(missing)}"
                    return False
        self._ready = True
        return True

    async def run(self, *args: str, timeout: float | None = None) -> ProcessResult:
        """Run arguments on the initialized runner, retaining nonzero results."""
        if timeout is not None and (not math.isfinite(timeout) or timeout <= 0):
            raise ValueError("timeout must be positive and finite")
        if not self._ready:
            return ProcessResult(
                None, "", "", f"Composer runner is unavailable: {self.reason}"
            )
        async with self._semaphore:
            return await self._composer(*args, timeout=timeout)

    async def _composer(
        self, *args: str, timeout: float | None = None
    ) -> ProcessResult:
        if self.selected == "ddev":
            return await self._ddev_composer(*args, timeout=timeout)
        command = (
            self.composer_path or "composer",
            "--no-interaction",
            "--no-ansi",
            *args,
        )
        if timeout is None:
            return await self._execute(*command)
        return await self._execute(*command, timeout=timeout)

    async def _ddev_composer(
        self, *args: str, timeout: float | None = None
    ) -> ProcessResult:
        # Docker exec never starts a stopped container, unlike ddev composer/exec.
        status = await self._execute(
            "ddev", "describe", "--json-output", "--skip-hooks"
        )
        if status.error or status.returncode != 0:
            return ProcessResult(
                None, "", status.stderr, self._failure("DDEV status", status)
            )
        try:
            raw = json.loads(status.stdout)["raw"]
            root = Path(raw["approot"]).resolve()
            relative = self.directory.relative_to(root)
            name = raw["name"]
            if not isinstance(name, str) or not re.fullmatch(
                r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", name
            ):
                raise ValueError("invalid project identity")
            if raw["status"] == "stopped":
                self.ddev_stopped = True
                raise ValueError("project is not running")
            web = raw["services"]["web"]
            container_name = web["full_name"]
            if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", container_name):
                raise ValueError("invalid project or container identity")
            if raw["status"] != "running" or web["status"] != "running":
                raise ValueError("project or web service is not running")
        except (ValueError, TypeError, KeyError, AttributeError):
            return ProcessResult(
                None,
                "",
                "",
                "DDEV running project, web service, or project directory is not confirmed",
            )

        endpoint = (
            os.environ.get("DOCKER_HOST")
            if not os.environ.get("DOCKER_CONTEXT")
            else None
        )
        if endpoint is None:
            context = await self._execute("docker", "context", "inspect")
            try:
                if context.error or context.returncode != 0:
                    raise ValueError("context unavailable")
                endpoint = json.loads(context.stdout)[0]["Endpoints"]["docker"]["Host"]
            except (ValueError, TypeError, KeyError, IndexError):
                return ProcessResult(None, "", "", "Docker endpoint is not confirmed")
        if not isinstance(endpoint, str) or not (
            endpoint.startswith("unix:///")
            or endpoint.lower().startswith("npipe:////./pipe/")
        ):
            return ProcessResult(None, "", "", "DDEV requires a local Docker endpoint")

        inspected = await self._execute(
            "docker", "inspect", "--type", "container", container_name
        )
        if inspected.error or inspected.returncode != 0:
            return ProcessResult(
                None,
                "",
                inspected.stderr,
                self._failure("DDEV container inspection", inspected),
            )
        try:
            container = json.loads(inspected.stdout)[0]
            config = container["Config"]
            labels = config["Labels"]
            env = dict(item.split("=", 1) for item in config["Env"] if "=" in item)
            container_id = container["Id"]
            directory = PurePosixPath("/var/www/html").joinpath(*relative.parts)
            mounts = container["Mounts"]
            root_mounts = [
                mount for mount in mounts if mount["Destination"] == "/var/www/html"
            ]
            if (
                not container["State"]["Running"]
                or not isinstance(container_id, str)
                or not re.fullmatch(r"[0-9a-f]{64}", container_id)
                or labels["com.ddev.site-name"] != name
                or labels["com.docker.compose.service"] != "web"
                or Path(labels["com.ddev.approot"]).resolve() != root
                or env.get("DDEV_APPROOT") != "/var/www/html"
                or len(root_mounts) != 1
                or root_mounts[0]["Type"] != "bind"
                or Path(root_mounts[0]["Source"]).resolve() != root
                or any(
                    PurePosixPath(mount["Destination"])
                    != PurePosixPath("/var/www/html")
                    and PurePosixPath("/var/www/html")
                    in PurePosixPath(mount["Destination"]).parents
                    and (
                        PurePosixPath(mount["Destination"]) == directory
                        or PurePosixPath(mount["Destination"]) in directory.parents
                    )
                    for mount in mounts
                )
            ):
                raise ValueError("container identity or directory mapping mismatch")
        except (ValueError, TypeError, KeyError, IndexError, AttributeError):
            return ProcessResult(
                None,
                "",
                "",
                "DDEV container identity or directory mapping is not confirmed",
            )

        if self._timeout_container != container_id:
            probe = await self._execute(
                "docker", "exec", container_id, "timeout", "--version"
            )
            if (
                probe.error
                or probe.returncode != 0
                or "GNU coreutils" not in probe.stdout
            ):
                return ProcessResult(
                    None, "", probe.stderr, "DDEV container requires GNU timeout"
                )
            self._timeout_container = container_id

        # Docker does not terminate an exec process when its client is killed.
        # The container-side deadline outlasts the host deadline by one second.
        command = [
            "docker",
            "exec",
            "--workdir",
            str(directory),
            "--env",
            "COMPOSER_NO_INTERACTION=1",
            "--env",
            "XDEBUG_MODE=off",
        ]
        for key in ("COMPOSER_NO_BLOCKING", "COMPOSER_NO_SECURITY_BLOCKING"):
            if key in os.environ:
                command.extend(("--env", f"{key}={os.environ[key]}"))
        effective_timeout = self.timeout if timeout is None else timeout
        command.extend(
            (
                container_id,
                "timeout",
                "--kill-after=1s",
                f"{effective_timeout + 1}s",
                "composer",
                "--no-interaction",
                "--no-ansi",
                *args,
            )
        )
        self.ddev_exec_active += 1
        try:
            if timeout is None:
                result = await self._execute(*command)
            else:
                result = await self._execute(*command, timeout=timeout)
            if result.error and result.returncode is None:
                self.ddev_cleanup_unconfirmed = True
            return result
        except asyncio.CancelledError:
            self.ddev_interrupted = True
            raise
        finally:
            self.ddev_exec_active -= 1

    @staticmethod
    def _failure(context: str, result: ProcessResult) -> str:
        return f"{context} failed: {result.error or f'exit code {result.returncode}'}"

    async def _execute(
        self, *command: str, timeout: float | None = None
    ) -> ProcessResult:
        effective_timeout = self.timeout if timeout is None else timeout
        stdout, stderr = bytearray(), bytearray()
        overflow = [False]
        process: asyncio.subprocess.Process | None = None

        async def read_stream(stream: asyncio.StreamReader, target: bytearray) -> None:
            while chunk := await stream.read(65536):
                remaining = _OUTPUT_LIMIT - len(target)
                target.extend(chunk[:remaining])
                if len(chunk) > remaining:
                    overflow[0] = True

        async def execute() -> int:
            nonlocal process
            spawn = asyncio.create_task(
                asyncio.create_subprocess_exec(
                    *command,
                    cwd=self.directory,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env={**os.environ, "COMPOSER_NO_INTERACTION": "1"},
                    start_new_session=os.name == "posix",
                )
            )
            try:
                process = await asyncio.shield(spawn)
                assert process.stdout is not None and process.stderr is not None
                await asyncio.gather(
                    read_stream(process.stdout, stdout),
                    read_stream(process.stderr, stderr),
                    process.wait(),
                )
                assert process.returncode is not None
                return process.returncode
            except BaseException:
                if process is None:
                    with suppress(Exception):
                        process = await spawn
                if process is not None:
                    try:
                        if os.name == "posix":
                            os.killpg(process.pid, signal.SIGKILL)
                        elif process.returncode is None:
                            process.kill()
                    except ProcessLookupError:
                        pass
                    await process.wait()
                    await process.communicate()
                raise

        error = None
        returncode = None
        try:
            returncode = await asyncio.wait_for(execute(), timeout=effective_timeout)
            if overflow[0]:
                error = "process output exceeded the limit"
        except TimeoutError:
            error = f"process timed out after {effective_timeout} seconds"
        except OSError as exc:
            error = f"could not execute process: {exc}"
        return ProcessResult(
            returncode,
            stdout.decode("utf-8", errors="replace"),
            stderr.decode("utf-8", errors="replace"),
            error,
        )

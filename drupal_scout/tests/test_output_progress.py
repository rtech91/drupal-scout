import asyncio
import sys
from contextlib import contextmanager
from io import StringIO

import pytest

from drupal_scout.application import Application
from drupal_scout.output import ConsoleOutputHandler, SilentOutputHandler
from drupal_scout.tests.test_updates import FakeRunner
from drupal_scout.updates import ProgressEvent


class Stream(StringIO):
    def __init__(self, terminal: bool):
        super().__init__()
        self.terminal = terminal

    def isatty(self):
        return self.terminal


@pytest.mark.parametrize(
    ("stdout_tty", "stderr_tty", "enabled", "active"),
    [
        (True, True, True, True),
        (False, True, True, False),
        (True, False, True, False),
        (True, True, False, False),
    ],
)
def test_update_progress_respects_streams(stdout_tty, stderr_tty, enabled, active):
    stdout, stderr = Stream(stdout_tty), Stream(stderr_tty)
    output = ConsoleOutputHandler(out_stream=stdout, err_stream=stderr)
    with output.update_progress(enabled) as emit:
        assert (emit is not None) is active
        if emit:
            emit(ProgressEvent("availability"))
    assert stdout.getvalue() == ""
    assert ("Checking available releases" in stderr.getvalue()) is active


def test_silent_handler_disables_update_progress():
    with SilentOutputHandler().update_progress(True) as emit:
        assert emit is None


@pytest.mark.parametrize("variable", ["FORCE_COLOR", "TTY_COMPATIBLE"])
@pytest.mark.parametrize(("stdout_tty", "stderr_tty"), [(False, True), (True, False)])
def test_forced_color_does_not_enable_redirected_progress(
    monkeypatch, variable, stdout_tty, stderr_tty
):
    monkeypatch.setenv(variable, "1")
    stdout, stderr = Stream(stdout_tty), Stream(stderr_tty)
    output = ConsoleOutputHandler(out_stream=stdout, err_stream=stderr)
    with output.update_progress(True) as emit:
        assert emit is None
    assert stdout.getvalue() == stderr.getvalue() == ""


def test_update_progress_renders_candidate_counts_and_clears():
    stdout, stderr = Stream(True), Stream(True)
    output = ConsoleOutputHandler(out_stream=stdout, err_stream=stderr)
    with output.update_progress(True) as emit:
        assert emit is not None
        emit(ProgressEvent("security"))
        emit(ProgressEvent("installability", 0, 3))
        emit(ProgressEvent("installability", 2, 3))
    text = stderr.getvalue()
    assert "Checking security advisories" in text
    assert "0/3 completed" in text and "2/3 completed" in text
    assert "\x1b[2K" in text
    assert stdout.getvalue() == ""


def test_existing_scan_progress_still_uses_stdout():
    stdout, stderr = Stream(True), Stream(True)
    output = ConsoleOutputHandler(out_stream=stdout, err_stream=stderr)
    assert output.progress_bar().console.file is stdout


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["success", "invalid", "cancel"])
async def test_progress_context_closes_before_output_or_failure(
    update_project, monkeypatch, outcome
):
    order = []

    class TrackingOutput(ConsoleOutputHandler):
        @contextmanager
        def update_progress(self, enabled):
            order.append("open")
            try:
                yield lambda event: order.append(event.phase)
            finally:
                order.append("close")

        def print(self, message, error=False):
            order.append("print")

    output = TrackingOutput()
    app = Application(output)
    monkeypatch.setattr(
        sys, "argv", ["drupal-scout", "updates", "-d", str(update_project)]
    )
    monkeypatch.setattr(
        "drupal_scout.composer.ComposerRunner", lambda *a, **k: FakeRunner(False)
    )

    if outcome != "success":

        async def fail(*args, **kwargs):
            kwargs["progress"](ProgressEvent("preparation"))
            if outcome == "invalid":
                raise ValueError("invalid input")
            raise asyncio.CancelledError

        monkeypatch.setattr(app, "get_update_report", fail)
        if outcome == "invalid":
            monkeypatch.setattr(
                "drupal_scout.application.logger.error",
                lambda *a: order.append("error"),
            )
            with pytest.raises(SystemExit):
                await app.run()
            assert order == ["open", "preparation", "close", "error"]
        else:
            with pytest.raises(asyncio.CancelledError):
                await app.run()
            assert order == ["open", "preparation", "close"]
    else:
        with pytest.raises(SystemExit):
            await app.run()
        assert order == ["open", "preparation", "close", "print"]


@pytest.mark.asyncio
async def test_broken_observer_does_not_break_cli(update_project, monkeypatch):
    class BrokenOutput(ConsoleOutputHandler):
        @contextmanager
        def update_progress(self, enabled):
            def emit(event):
                raise RuntimeError("display failed")

            yield emit

    out = StringIO()
    monkeypatch.setattr(
        sys, "argv", ["drupal-scout", "updates", "-d", str(update_project)]
    )
    monkeypatch.setattr(
        "drupal_scout.composer.ComposerRunner", lambda *a, **k: FakeRunner(False)
    )
    with pytest.raises(SystemExit) as exc:
        await Application(BrokenOutput(out_stream=out)).run()
    assert exc.value.code == 1
    assert "Report: incomplete" in out.getvalue()

import argparse
import asyncio
import json
import subprocess
import tempfile
from importlib.metadata import PackageNotFoundError
from io import StringIO
from os import mkdir
from os.path import join
from pathlib import Path
from unittest import TestCase
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from drupal_scout.application import Application
from drupal_scout.module import AuditStatus, Module


class TestApplication(TestCase):
    def test_is_composer2(self):
        """
        Test Composer 2 detection through lockfile and vendor metadata.
        """
        app = Application()
        with tempfile.TemporaryDirectory() as temp_dir:
            args = argparse.Namespace(directory=temp_dir)

            with self.subTest("lockfile plugin API"):
                Path(temp_dir, "composer.lock").write_text(
                    json.dumps({"plugin-api-version": "2.6.0"})
                )
                self.assertTrue(app.is_composer2(args))

            Path(temp_dir, "composer.lock").unlink()
            with self.subTest("malformed lockfile"):
                Path(temp_dir, "composer.lock").write_text("{invalid")
                self.assertFalse(app.is_composer2(args))
                Path(temp_dir, "composer.lock").unlink()

            for invalid_lockfile in (
                [],
                {"plugin-api-version": 2},
                {"plugin-api-version": "1.99.0"},
            ):
                with self.subTest("unsupported lockfile value", value=invalid_lockfile):
                    Path(temp_dir, "composer.lock").write_text(
                        json.dumps(invalid_lockfile)
                    )
                    self.assertFalse(app.is_composer2(args))
                    Path(temp_dir, "composer.lock").unlink()

            composer_directory = Path(temp_dir, "vendor", "composer")
            composer_directory.mkdir(parents=True)

            for marker in (
                "InstalledVersions.php",
                "installed.php",
                "platform_check.php",
            ):
                with self.subTest(marker):
                    Path(composer_directory, marker).touch()
                    self.assertTrue(app.is_composer2(args))
                    Path(composer_directory, marker).unlink()

            with self.subTest("installed metadata dictionary"):
                Path(composer_directory, "installed.json").write_text(
                    json.dumps({"packages": []})
                )
                self.assertTrue(app.is_composer2(args))
                Path(composer_directory, "installed.json").unlink()

            with self.subTest("legacy installed metadata list"):
                Path(composer_directory, "installed.json").write_text(json.dumps([]))
                self.assertFalse(app.is_composer2(args))
                Path(composer_directory, "installed.json").unlink()

            with self.subTest("installed metadata without packages"):
                Path(composer_directory, "installed.json").write_text(
                    json.dumps({"versions": []})
                )
                self.assertFalse(app.is_composer2(args))
                Path(composer_directory, "installed.json").unlink()

            with self.subTest("malformed metadata"):
                Path(composer_directory, "installed.json").write_text("{invalid")
                self.assertFalse(app.is_composer2(args))

        self.assertFalse(app.is_composer2(args))

    def test_get_drupal_core_version(self):
        """
        Test the case when the Drupal core version is found.
        Uses a temporary directory to construct the folder structure.
        """
        app = Application()
        temp_dir = tempfile.TemporaryDirectory()
        Path(temp_dir.name + "/composer.json").touch()
        # write to the file to test the reading
        with open(temp_dir.name + "/composer.json", "w") as f:
            f.write('{"require": {"drupal/core": "^8.8.5"}}')
        args = argparse.Namespace(directory=temp_dir.name, no_lock=True)
        app.determine_drupal_core_version(args)
        # ^8.8.5 gets stripped to 8.8.5
        self.assertEqual(app.drupal_core_version, "8.8.5")

        args = argparse.Namespace(directory=temp_dir.name, no_lock=False)
        Path(temp_dir.name + "/composer.lock").touch()
        # write to the file to test the reading
        with open(temp_dir.name + "/composer.lock", "w") as f:
            f.write('{"packages": [{"name": "drupal/core", "version": "8.8.7"}]}')
        app.determine_drupal_core_version(args)
        self.assertEqual(app.drupal_core_version, "8.8.7")
        temp_dir.cleanup()

    def test_get_argparser_configuration(self):
        app = Application()
        parser = argparse.ArgumentParser()
        parser = app.get_argparser_configuration(parser)

        args = parser.parse_args(["-d", "/tmp", "-n", "-l", "4", "-f", "json"])
        self.assertEqual(args.directory, "/tmp")
        self.assertTrue(args.no_lock)
        self.assertEqual(args.limit, 4)
        self.assertEqual(args.format, "json")
        self.assertFalse(args.save_dump)

    def test_get_argparser_default_limit(self):
        app = Application()
        parser = argparse.ArgumentParser()
        parser = app.get_argparser_configuration(parser)

        args = parser.parse_args([])
        self.assertEqual(args.limit, 10)

    def test_get_required_modules(self):
        app = Application()
        temp_dir = tempfile.TemporaryDirectory()
        Path(temp_dir.name + "/composer.json").touch()

        # Test composer.json parsing using jq logic for getting required modules
        composer_data = {
            "require": {
                "drupal/core": "^9",
                "drupal/webform": "^6.0",
                "drupal/token": "^1.0",
                "symfony/yaml": "^4",
            }
        }
        with open(temp_dir.name + "/composer.json", "w") as f:
            json.dump(composer_data, f)

        args = argparse.Namespace(directory=temp_dir.name)
        app.get_required_modules(args)

        # Verify that only drupal/* (excluding core) are added
        modules = app.modules
        self.assertIn("drupal/webform", modules)
        self.assertIn("drupal/token", modules)
        self.assertNotIn("drupal/core", modules)
        self.assertNotIn("symfony/yaml", modules)
        temp_dir.cleanup()

    def test_determine_module_versions(self):
        app = Application()
        # Pretend we already loaded modules
        app.modules = {
            "drupal/token": Module("drupal/token"),
            "drupal/webform": Module("drupal/webform"),
        }

        temp_dir = tempfile.TemporaryDirectory()
        Path(temp_dir.name + "/composer.lock").touch()
        lock_data = {
            "packages": [
                {"name": "drupal/token", "version": "1.5.0"},
                {"name": "drupal/webform", "version": "6.1.2"},
            ]
        }
        with open(temp_dir.name + "/composer.lock", "w") as f:
            json.dump(lock_data, f)

        args = argparse.Namespace(directory=temp_dir.name, no_lock=False)
        app.determine_module_versions(args)

        modules = app.modules
        self.assertEqual(modules["drupal/token"].version, "1.5.0")
        self.assertEqual(modules["drupal/webform"].version, "6.1.2")
        temp_dir.cleanup()


@pytest.mark.asyncio
async def test_run_success_flow():
    app = Application()
    temp_dir = tempfile.TemporaryDirectory()

    # Setup valid composer.json and Composer 2 structure
    mkdir(temp_dir.name + "/vendor")
    mkdir(temp_dir.name + "/vendor/composer")
    Path(temp_dir.name + "/vendor/composer/platform_check.php").touch()

    composer_data = {
        "require": {"drupal/core-recommended": "9.5.0", "drupal/test": "1.0"}
    }
    await asyncio.to_thread(
        Path(temp_dir.name + "/composer.json").write_text, json.dumps(composer_data)
    )

    with (
        patch("drupal_scout.application.FormatterFactory") as MockFormatterFactory,
        patch("drupal_scout.application.WorkersManager") as MockWorkersManager,
    ):
        MockWorkersManager.return_value.run = AsyncMock()
        # Mock sys.argv to emulate CLI run
        with patch("sys.argv", ["drupal-scout", "-d", temp_dir.name, "-n"]):
            await app.run()

        # Ensure WorkersManager was initialized and run
        MockWorkersManager.assert_called_once()
        MockWorkersManager.return_value.run.assert_called_once()

        # Ensure Formatting happened
        MockFormatterFactory.get_formatter.assert_called_once()
    temp_dir.cleanup()


@pytest.mark.asyncio
async def test_handle_info():
    """
    Test handle_info method for diagnostic output correctness.
    """
    app = Application()
    temp_dir = tempfile.TemporaryDirectory()

    # Create dummy composer.json
    Path(temp_dir.name, "composer.json").write_text(
        json.dumps({"require": {"drupal/core": "9.5.0"}})
    )

    args = argparse.Namespace(directory=temp_dir.name, command="info")
    runner = MagicMock(
        selected="host", version="2.8.0", reason="no DDEV project detected"
    )
    runner.initialize = AsyncMock(return_value=True)

    # Mocking system dependencies
    with (
        patch("importlib.metadata.version") as mock_version,
        patch("subprocess.run") as mock_run,
        patch("drupal_scout.composer.ComposerRunner", return_value=runner),
        patch("sys.stdout", new_callable=StringIO) as mock_stdout,
    ):
        mock_version.return_value = "1.1.0"
        mock_run.return_value = MagicMock()  # success for jq check

        await app.handle_info(args)

        output = mock_stdout.getvalue()
        assert "Drupal Scout v1.1.0" in output
        assert "1.1.0 (verified from metadata)" in output
        assert "Dependencies (jq)" in output
        assert "FOUND and FUNCTIONAL" in output
        assert "composer.json" in output
        assert "DETECTED" in output
        assert "Composer Runner" in output
        assert "host (available, Composer 2.8.0)" in output
        assert "Drupal Core Version" in output
        assert "9.5.0" in output

    temp_dir.cleanup()


@pytest.mark.asyncio
async def test_run_calls_handle_info():
    """
    Test that app.run() correctly routes to handle_info when the 'info' command is passed.
    """
    app = Application()
    with (
        tempfile.TemporaryDirectory() as temp_dir,
        patch.object(app, "handle_info") as mock_handle_info,
        patch("sys.argv", ["drupal-scout", "-d", temp_dir, "info"]),
    ):
        await app.run()
        mock_handle_info.assert_called_once()


@pytest.mark.asyncio
async def test_handle_info_fallback_version():
    """
    Test handle_info fallback to pyproject.toml when package metadata is missing.
    """
    app = Application()
    with tempfile.TemporaryDirectory() as temp_dir:
        args = argparse.Namespace(directory=temp_dir, command="info")
        runner = MagicMock(selected="host", version=None, reason="unavailable")
        runner.initialize = AsyncMock(return_value=False)

        with (
            patch("importlib.metadata.version", side_effect=PackageNotFoundError),
            patch("subprocess.run"),
            patch("drupal_scout.composer.ComposerRunner", return_value=runner),
            patch("sys.stdout", new_callable=StringIO) as mock_stdout,
        ):
            original_open = open

            def side_effect(path, *args, **kwargs):
                if "pyproject.toml" in str(path):
                    return StringIO('version = "1.2.3-fallback"')
                return original_open(path, *args, **kwargs)

            with patch("builtins.open", side_effect=side_effect):
                await app.handle_info(args)
                output = mock_stdout.getvalue()
                assert "Drupal Scout v1.2.3-fallback" in output


@pytest.mark.asyncio
async def test_handle_info_jq_missing():
    """
    Test handle_info when jq is missing.
    """
    app = Application()
    with tempfile.TemporaryDirectory() as temp_dir:
        args = argparse.Namespace(directory=temp_dir, command="info")
        runner = MagicMock(selected="host", version=None, reason="unavailable")
        runner.initialize = AsyncMock(return_value=False)
        with (
            patch("importlib.metadata.version", return_value="1.1.0"),
            patch("subprocess.run", side_effect=FileNotFoundError),
            patch("drupal_scout.composer.ComposerRunner", return_value=runner),
            patch("sys.stdout", new_callable=StringIO) as mock_stdout,
        ):
            await app.handle_info(args)
            output = mock_stdout.getvalue()
            assert "Dependencies (jq)" in output
            assert "NOT FOUND OR NOT FUNCTIONAL" in output


@pytest.mark.asyncio
async def test_run_directory_not_found():
    """
    Test app.run() raises DirectoryNotFoundException and exits for non-existent directory.
    """
    app = Application()
    with (
        patch("sys.argv", ["drupal-scout", "-d", "/non/existent/path/for/test"]),
        patch("sys.stderr", new_callable=StringIO) as mock_stderr,
    ):
        with pytest.raises(SystemExit) as exc_info:
            await app.run()
        assert exc_info.value.code == 1
        output = mock_stderr.getvalue()
        assert "does not exist" in output


@pytest.mark.asyncio
async def test_run_no_composer_json():
    """
    Test app.run() raises NoComposerJSONFileException and exits when composer.json is missing.
    """
    app = Application()
    with (
        tempfile.TemporaryDirectory() as temp_dir,
        patch("sys.argv", ["drupal-scout", "-d", temp_dir]),
        patch("sys.stderr", new_callable=StringIO) as mock_stderr,
    ):
        with pytest.raises(SystemExit) as exc_info:
            await app.run()
        assert exc_info.value.code == 1
        output = mock_stderr.getvalue()
        assert "does not contain the composer.json file" in output


@pytest.mark.asyncio
async def test_run_version():
    """
    Test that app.run() correctly outputs the version when --version is called.
    """
    app = Application()
    # Mocking get_version to return a predictable string
    with (
        patch("drupal_scout.application.Application.get_version", return_value="1.1.0"),
        patch("sys.argv", ["drupal-scout", "--version"]),
        patch("sys.stdout", new_callable=StringIO) as mock_stdout,
    ):
        # argparse version action usually prints to stdout and exits with 0
        with pytest.raises(SystemExit) as exc_info:
            await app.run()
        assert exc_info.value.code == 0
        output = mock_stdout.getvalue()
        assert "drupal-scout 1.1.0" in output


@pytest.mark.asyncio
async def test_run_composer_v1_exits():
    """
    Test app.run() exits with code 1 when Composer v1 is detected.
    Covers line 49 (raise ComposerV1Exception).
    """
    app = Application()
    with tempfile.TemporaryDirectory() as temp_dir:
        # Create composer.json but NO vendor/composer/platform_check.php (Composer v1)
        await asyncio.to_thread(
            Path(join(temp_dir, "composer.json")).write_text,
            json.dumps({"require": {"drupal/core": "^9"}}),
        )

        with (
            patch("sys.argv", ["drupal-scout", "-d", temp_dir]),
            patch("sys.stderr", new_callable=StringIO) as mock_stderr,
        ):
            with pytest.raises(SystemExit) as exc_info:
                await app.run()
            assert exc_info.value.code == 1
            output = mock_stderr.getvalue()
            assert "Composer v1" in output


@pytest.mark.asyncio
async def test_run_with_lock_file():
    """
    Test app.run() success path using the composer.lock file for module versions.
    Covers line 59 (self.determine_module_versions(args)).
    """
    app = Application()
    with tempfile.TemporaryDirectory() as temp_dir:
        # Setup Composer 2 structure
        mkdir(join(temp_dir, "vendor"))
        mkdir(join(temp_dir, "vendor", "composer"))
        Path(join(temp_dir, "vendor", "composer", "platform_check.php")).touch()

        composer_data = {
            "require": {"drupal/core-recommended": "^10.0", "drupal/token": "^1.0"}
        }
        await asyncio.to_thread(
            Path(join(temp_dir, "composer.json")).write_text, json.dumps(composer_data)
        )

        lock_data = {
            "packages": [
                {"name": "drupal/core", "version": "10.2.0"},
                {"name": "drupal/token", "version": "1.5.0"},
            ]
        }
        await asyncio.to_thread(
            Path(join(temp_dir, "composer.lock")).write_text, json.dumps(lock_data)
        )

        with (
            patch("drupal_scout.application.FormatterFactory"),
            patch("drupal_scout.application.WorkersManager") as MockWorkersManager,
        ):
            MockWorkersManager.return_value.run = AsyncMock()
            with patch("sys.argv", ["drupal-scout", "-d", temp_dir]):
                await app.run()

            MockWorkersManager.assert_called_once()
            # Verify determine_module_versions was reached (lock was used)
            modules = app.modules
            assert modules["drupal/token"].version == "1.5.0"


@pytest.mark.asyncio
async def test_run_no_modules_found():
    """
    Test app.run() prints message when no modules are found in composer.json.
    Covers line 80.
    """
    app = Application()
    with tempfile.TemporaryDirectory() as temp_dir:
        # Setup Composer 2 structure
        mkdir(join(temp_dir, "vendor"))
        mkdir(join(temp_dir, "vendor", "composer"))
        Path(join(temp_dir, "vendor", "composer", "platform_check.php")).touch()

        # composer.json with only core — no drupal/* modules
        composer_data = {"require": {"drupal/core": "^10.0"}}
        await asyncio.to_thread(
            Path(join(temp_dir, "composer.json")).write_text, json.dumps(composer_data)
        )

        lock_data = {"packages": [{"name": "drupal/core", "version": "10.2.0"}]}
        await asyncio.to_thread(
            Path(join(temp_dir, "composer.lock")).write_text, json.dumps(lock_data)
        )

        with (
            patch("sys.argv", ["drupal-scout", "-d", temp_dir]),
            patch("sys.stderr", new_callable=StringIO) as mock_stderr,
        ):
            await app.run()
            output = mock_stderr.getvalue()
            assert "No modules were found" in output


def test_get_version_returns_unknown_on_all_failures():
    """
    Test get_version() returns 'Unknown' when both metadata and pyproject.toml fail.
    Covers lines 171-173.
    """
    app = Application()
    with (
        patch("importlib.metadata.version", side_effect=PackageNotFoundError),
        patch("builtins.open", side_effect=FileNotFoundError),
    ):
        result = app.get_version()
        assert result == "Unknown"


@pytest.mark.asyncio
async def test_handle_info_with_lock_detected():
    """
    Test handle_info when both composer.json and composer.lock are present.
    Covers line 211 (args_mock with no_lock=False).
    """
    app = Application()
    with tempfile.TemporaryDirectory() as temp_dir:
        # Create both files
        Path(temp_dir, "composer.json").write_text(
            json.dumps({"require": {"drupal/core": "^10.0"}})
        )
        Path(temp_dir, "composer.lock").write_text(
            json.dumps({"packages": [{"name": "drupal/core", "version": "10.2.0"}]})
        )

        args = argparse.Namespace(directory=temp_dir, command="info")
        runner = MagicMock(selected="host", version="2.8.0", reason="no DDEV project")
        runner.initialize = AsyncMock(return_value=True)

        with (
            patch("importlib.metadata.version", return_value="1.2.0"),
            patch("subprocess.run") as mock_run,
            patch("drupal_scout.composer.ComposerRunner", return_value=runner),
            patch("sys.stdout", new_callable=StringIO) as mock_stdout,
        ):
            mock_run.return_value = MagicMock()
            await app.handle_info(args)
            output = mock_stdout.getvalue()
            assert "Drupal Core Version" in output
            assert "10.2.0" in output
            assert "composer.lock" in output
            assert "DETECTED" in output


@pytest.mark.asyncio
async def test_handle_info_core_version_detection_failure():
    """
    Test handle_info when core version detection raises an exception.
    Covers lines 223-224.
    """
    app = Application()
    with tempfile.TemporaryDirectory() as temp_dir:
        # Create composer.json with bad content that will fail parsing (invalid JSON)
        Path(temp_dir, "composer.json").write_text('{"require": invalid')

        args = argparse.Namespace(directory=temp_dir, command="info")
        runner = MagicMock(selected="host", version=None, reason="unavailable")
        runner.initialize = AsyncMock(return_value=False)

        with (
            patch("importlib.metadata.version", return_value="1.2.0"),
            patch("subprocess.run") as mock_run,
            patch("drupal_scout.composer.ComposerRunner", return_value=runner),
            patch("sys.stdout", new_callable=StringIO) as mock_stdout,
        ):
            mock_run.return_value = MagicMock()
            await app.handle_info(args)
            output = mock_stdout.getvalue()
            # Should fall back to [Unknown] when detection fails
            assert "Drupal Core Version" in output
            assert "[Unknown]" in output


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("selected", "available", "version", "reason", "expected"),
    [
        (
            "ddev",
            True,
            "2.8.1",
            "DDEV project detected",
            "ddev (available, Composer 2.8.1)",
        ),
        ("host", True, None, "no DDEV project detected", "host (available)"),
        (
            "ddev",
            False,
            None,
            "project is not running",
            "ddev (unavailable: project is not running)",
        ),
    ],
)
async def test_handle_info_composer_runner_states(
    selected, available, version, reason, expected
):
    """Test handle_info formats ComposerRunner availability states."""
    app = Application()
    with tempfile.TemporaryDirectory() as temp_dir:
        args = argparse.Namespace(directory=temp_dir, command="info")
        runner = MagicMock(selected=selected, version=version, reason=reason)
        runner.initialize = AsyncMock(return_value=available)

        with (
            patch("importlib.metadata.version", return_value="1.2.0"),
            patch("subprocess.run"),
            patch(
                "drupal_scout.composer.ComposerRunner", return_value=runner
            ) as mock_cls,
            patch("sys.stdout", new_callable=StringIO) as mock_stdout,
        ):
            await app.handle_info(args)
            output = mock_stdout.getvalue()
            assert "Composer Runner" in output
            assert expected in output
            mock_cls.assert_called_once()
            assert mock_cls.call_args.kwargs == {
                "runner": "auto",
                "check_installability": False,
                "check_security": False,
            }


@pytest.mark.asyncio
async def test_handle_info_composer_runner_exception_and_missing_directory():
    """Test handle_info falls back cleanly on missing directory or runner errors."""
    app = Application()
    args = argparse.Namespace(
        directory="/nonexistent/drupal-scout-info-dir", command="info"
    )

    runner = MagicMock(selected="host", version=None, reason="no DDEV")
    runner.initialize = AsyncMock(side_effect=OSError("probe failed"))
    with (
        patch("importlib.metadata.version", return_value="1.2.0"),
        patch("subprocess.run"),
        patch("drupal_scout.composer.ComposerRunner", return_value=runner),
        patch("sys.stdout", new_callable=StringIO) as mock_stdout,
    ):
        await app.handle_info(args)
        output = mock_stdout.getvalue()
        assert "Composer Runner" in output
        assert "host (unavailable: probe failed)" in output

    with (
        patch("importlib.metadata.version", return_value="1.2.0"),
        patch("subprocess.run"),
        patch(
            "drupal_scout.composer.ComposerRunner", side_effect=ValueError("bad path")
        ),
        patch("sys.stdout", new_callable=StringIO) as mock_stdout,
    ):
        await app.handle_info(args)
        output = mock_stdout.getvalue()
        assert "Composer Runner" in output
        assert "auto (unavailable)" in output


def test_determine_module_versions_with_empty_modules():
    """
    Test determine_module_versions() exits when modules dict is empty.
    Covers lines 294-295.
    """
    app = Application()
    # Ensure __modules is empty
    app.modules = {}

    with tempfile.TemporaryDirectory() as temp_dir:
        args = argparse.Namespace(directory=temp_dir)
        with patch("sys.stderr", new_callable=StringIO) as mock_stderr:
            with pytest.raises(SystemExit) as exc_info:
                app.determine_module_versions(args)
            assert exc_info.value.code == 0
            output = mock_stderr.getvalue()
            assert "No modules to check" in output


class TestArgparserModulesArgument(TestCase):
    """Verify the CLI accepts optional --modules and --core arguments."""

    def test_modules_arg_single(self):
        app = Application()
        parser = argparse.ArgumentParser()
        parser = app.get_argparser_configuration(parser)
        args = parser.parse_args(["--core", "10.0.0", "--modules", "drupal/paragraphs"])
        self.assertEqual(args.modules, ["drupal/paragraphs"])
        self.assertEqual(args.core, "10.0.0")

    def test_modules_arg_multiple(self):
        app = Application()
        parser = argparse.ArgumentParser()
        parser = app.get_argparser_configuration(parser)
        args = parser.parse_args(
            ["--core", "10.0.0", "--modules", "drupal/webform", "drupal/ctools"]
        )
        self.assertEqual(args.modules, ["drupal/webform", "drupal/ctools"])

    def test_no_modules_arg(self):
        """When no positional modules are given, the list should be empty."""
        app = Application()
        parser = argparse.ArgumentParser()
        parser = app.get_argparser_configuration(parser)
        args = parser.parse_args(["-d", "/tmp", "-n"])
        self.assertEqual(args.modules, [])

    def test_core_arg_default(self):
        """--core should default to None when not provided."""
        app = Application()
        parser = argparse.ArgumentParser()
        parser = app.get_argparser_configuration(parser)
        args = parser.parse_args([])
        self.assertIsNone(args.core)


@pytest.mark.asyncio
async def test_run_single_module_targeted_scan():
    """Passing one module via CLI triggers a targeted scan."""
    app = Application()
    with (
        patch("drupal_scout.application.FormatterFactory") as MockFormatterFactory,
        patch("drupal_scout.application.WorkersManager") as MockWorkersManager,
    ):
        MockWorkersManager.return_value.run = AsyncMock()
        with patch(
            "sys.argv",
            ["drupal-scout", "--core", "10.0.0", "--modules", "drupal/paragraphs"],
        ):
            await app.run()

        MockWorkersManager.assert_called_once()
        call_kwargs = MockWorkersManager.call_args
        modules_arg = call_kwargs.kwargs.get(
            "modules", call_kwargs[0][0] if call_kwargs[0] else []
        )
        assert len(modules_arg) == 1
        assert modules_arg[0].name == "drupal/paragraphs"
        MockFormatterFactory.get_formatter.assert_called_once()


@pytest.mark.asyncio
async def test_run_multiple_modules_targeted_scan():
    """Passing multiple modules triggers concurrent processing of all specified modules."""
    app = Application()
    with (
        patch("drupal_scout.application.FormatterFactory"),
        patch("drupal_scout.application.WorkersManager") as MockWorkersManager,
    ):
        MockWorkersManager.return_value.run = AsyncMock()
        with patch(
            "sys.argv",
            [
                "drupal-scout",
                "--core",
                "10.0.0",
                "--modules",
                "drupal/webform",
                "drupal/ctools",
            ],
        ):
            await app.run()

        MockWorkersManager.assert_called_once()
        call_kwargs = MockWorkersManager.call_args
        modules_arg = call_kwargs.kwargs.get(
            "modules", call_kwargs[0][0] if call_kwargs[0] else []
        )
        assert len(modules_arg) == 2
        names = {m.name for m in modules_arg}
        assert names == {"drupal/webform", "drupal/ctools"}


@pytest.mark.asyncio
async def test_run_targeted_scan_requires_core_version():
    """Targeted scan can auto-detect core from local environment when --core is omitted."""
    app = Application()
    with tempfile.TemporaryDirectory() as temp_dir:
        await asyncio.to_thread(
            Path(join(temp_dir, "composer.lock")).write_text,
            json.dumps(
                {
                    "packages": [
                        {"name": "drupal/core", "version": "10.1.0"},
                        {"name": "drupal/webform", "version": "6.2.0"},
                    ]
                }
            ),
        )

        with (
            patch("drupal_scout.application.FormatterFactory") as MockFormatterFactory,
            patch("drupal_scout.application.WorkersManager") as MockWorkersManager,
        ):
            MockWorkersManager.return_value.run = AsyncMock()
            with patch(
                "sys.argv",
                ["drupal-scout", "-d", temp_dir, "--modules", "drupal/webform"],
            ):
                await app.run()

            call_kwargs = MockWorkersManager.call_args
            assert call_kwargs.kwargs.get("current_core") == "10.1.0"
            assert call_kwargs.kwargs.get("use_lock_version") is True
            modules_arg = call_kwargs.kwargs.get(
                "modules", call_kwargs[0][0] if call_kwargs[0] else []
            )
            assert modules_arg[0].version == "6.2.0"
            MockFormatterFactory.get_formatter.assert_called_once()


@pytest.mark.asyncio
async def test_run_targeted_scan_skips_composer_parsing():
    """Targeted scan should not parse project required modules or check Composer 2."""
    app = Application()
    with (
        patch("drupal_scout.application.FormatterFactory"),
        patch("drupal_scout.application.WorkersManager") as MockWorkersManager,
    ):
        MockWorkersManager.return_value.run = AsyncMock()
        with (
            patch(
                "sys.argv",
                ["drupal-scout", "--core", "10.0.0", "--modules", "drupal/webform"],
            ),
            patch.object(app, "get_required_modules") as mock_get_modules,
            patch.object(app, "determine_module_versions") as mock_determine_versions,
            patch.object(app, "is_composer2") as mock_is_composer2,
        ):
            await app.run()
            mock_get_modules.assert_not_called()
            mock_is_composer2.assert_not_called()
            mock_determine_versions.assert_not_called()


@pytest.mark.asyncio
async def test_run_targeted_scan_with_format_json():
    """Targeted scan respects --format flag."""
    app = Application()
    with (
        patch("drupal_scout.application.FormatterFactory") as MockFormatterFactory,
        patch("drupal_scout.application.WorkersManager") as MockWorkersManager,
    ):
        MockWorkersManager.return_value.run = AsyncMock()
        with patch(
            "sys.argv",
            [
                "drupal-scout",
                "--core",
                "10.0.0",
                "-f",
                "json",
                "--modules",
                "drupal/webform",
            ],
        ):
            await app.run()
        call_args = MockFormatterFactory.get_formatter.call_args[0][0]
        assert call_args.format == "json"


@pytest.mark.asyncio
async def test_run_targeted_scan_core_override_wins_over_auto_detection():
    """When both local metadata and --core are available, --core must win."""
    app = Application()
    with tempfile.TemporaryDirectory() as temp_dir:
        await asyncio.to_thread(
            Path(join(temp_dir, "composer.lock")).write_text,
            json.dumps(
                {
                    "packages": [
                        {"name": "drupal/core", "version": "9.5.0"},
                        {"name": "drupal/webform", "version": "6.2.0"},
                    ]
                }
            ),
        )

        with (
            patch("drupal_scout.application.FormatterFactory") as MockFormatterFactory,
            patch("drupal_scout.application.WorkersManager") as MockWorkersManager,
        ):
            MockWorkersManager.return_value.run = AsyncMock()
            with patch(
                "sys.argv",
                [
                    "drupal-scout",
                    "-d",
                    temp_dir,
                    "--core",
                    "10.0.0",
                    "--modules",
                    "drupal/webform",
                ],
            ):
                await app.run()

            call_kwargs = MockWorkersManager.call_args
            assert call_kwargs.kwargs.get("current_core") == "10.0.0"
            assert call_kwargs.kwargs.get("use_lock_version") is True
            MockFormatterFactory.get_formatter.assert_called_once()


@pytest.mark.asyncio
async def test_run_targeted_scan_without_local_module_version_keeps_upstream_only_logic():
    """If a targeted module is not installed locally, scan still proceeds with upstream data only."""
    app = Application()
    with tempfile.TemporaryDirectory() as temp_dir:
        await asyncio.to_thread(
            Path(join(temp_dir, "composer.lock")).write_text,
            json.dumps(
                {
                    "packages": [
                        {"name": "drupal/core", "version": "10.1.0"},
                        {"name": "drupal/token", "version": "1.5.0"},
                    ]
                }
            ),
        )

        with (
            patch("drupal_scout.application.FormatterFactory") as MockFormatterFactory,
            patch("drupal_scout.application.WorkersManager") as MockWorkersManager,
        ):
            MockWorkersManager.return_value.run = AsyncMock()
            with patch(
                "sys.argv",
                ["drupal-scout", "-d", temp_dir, "--modules", "drupal/webform"],
            ):
                await app.run()

            call_kwargs = MockWorkersManager.call_args
            modules_arg = call_kwargs.kwargs.get(
                "modules", call_kwargs[0][0] if call_kwargs[0] else []
            )
            assert modules_arg[0].name == "drupal/webform"
            assert modules_arg[0].version is None
            assert call_kwargs.kwargs.get("use_lock_version") is True
            MockFormatterFactory.get_formatter.assert_called_once()


@pytest.mark.asyncio
async def test_run_targeted_scan_exits_when_core_cannot_be_detected():
    """When --core is missing and no local composer metadata exists, targeted scan must fail."""
    app = Application()
    with (
        tempfile.TemporaryDirectory() as temp_dir,
        patch(
            "sys.argv", ["drupal-scout", "-d", temp_dir, "--modules", "drupal/webform"]
        ),
        patch("sys.stderr", new_callable=StringIO) as mock_stderr,
    ):
        with pytest.raises(SystemExit) as exc_info:
            await app.run()
        assert exc_info.value.code == 1
        output = mock_stderr.getvalue()
        assert "Unable to determine Drupal core version" in output


@pytest.mark.asyncio
async def test_deep_scan_orchestration(make_composer_project, make_git_repo):
    """Test targeted scan orchestration with --git-audit for single and multiple modules."""
    project_dir = make_composer_project(
        packages_map={
            "drupal/webform": "../../web/modules/contrib/webform",
            "drupal/token": "../../web/modules/contrib/token",
        }
    )
    make_git_repo(project_dir)
    (project_dir / "composer.json").write_text(
        '{"require": {"drupal/core": "^10.0.0"}}'
    )
    (project_dir / "composer.lock").write_text(
        '{"packages": [{"name": "drupal/core", "version": "10.0.0"}]}'
    )

    mod1 = project_dir / "web" / "modules" / "contrib" / "webform"
    mod1.mkdir(parents=True, exist_ok=True)
    (mod1 / "webform.module").write_text("<?php\n")

    mod2 = project_dir / "web" / "modules" / "contrib" / "token"
    mod2.mkdir(parents=True, exist_ok=True)
    (mod2 / "token.module").write_text("<?php\n")

    await asyncio.to_thread(
        subprocess.run, ["git", "add", "."], cwd=project_dir, check=True
    )
    await asyncio.to_thread(
        subprocess.run,
        ["git", "commit", "-m", "Initial commit"],
        cwd=project_dir,
        check=True,
    )

    app = Application()
    with patch("drupal_scout.application.WorkersManager") as MockWorkersManager:
        MockWorkersManager.return_value.run = AsyncMock()
        with patch(
            "sys.argv",
            [
                "drupal-scout",
                "-d",
                str(project_dir),
                "-m",
                "drupal/webform",
                "drupal/token",
                "--deep-scan",
            ],
        ):
            await app.run()

        assert len(app.modules) == 2
        assert app.modules["drupal/webform"].deep_scan is not None
        assert app.modules["drupal/webform"].deep_scan.index_status == "found"
        assert app.modules["drupal/token"].deep_scan is not None
        assert app.modules["drupal/token"].deep_scan.index_status == "found"


@pytest.mark.asyncio
async def test_global_deep_scan_orchestration(make_composer_project, make_git_repo):
    """Test global scan orchestration with --deep-scan (no -m flag)."""
    project_dir = make_composer_project(
        packages_map={"drupal/webform": "../../web/modules/contrib/webform"},
        patches_inline={"drupal/webform": {"Fix webform": "patches/webform.patch"}},
    )
    make_git_repo(project_dir)
    (project_dir / "composer.json").write_text(
        json.dumps(
            {
                "require": {"drupal/core": "^10.0.0", "drupal/webform": "^6.0"},
                "extra": {
                    "patches": {
                        "drupal/webform": {"Fix webform": "patches/webform.patch"}
                    }
                },
            }
        )
    )
    (project_dir / "composer.lock").write_text(
        json.dumps(
            {
                "packages": [
                    {"name": "drupal/core", "version": "10.0.0"},
                    {"name": "drupal/webform", "version": "6.0.0"},
                ]
            }
        )
    )
    vendor_c = project_dir / "vendor" / "composer"
    vendor_c.mkdir(parents=True, exist_ok=True)
    (vendor_c / "platform_check.php").touch()

    mod1 = project_dir / "web" / "modules" / "contrib" / "webform"
    mod1.mkdir(parents=True, exist_ok=True)
    (mod1 / "webform.module").write_text("<?php\n")
    await asyncio.to_thread(
        subprocess.run, ["git", "add", "."], cwd=project_dir, check=True
    )
    await asyncio.to_thread(
        subprocess.run,
        ["git", "commit", "-m", "Add webform"],
        cwd=project_dir,
        check=True,
    )

    app = Application()
    with patch("drupal_scout.application.WorkersManager") as MockWorkersManager:
        MockWorkersManager.return_value.run = AsyncMock()
        with patch("sys.argv", ["drupal-scout", "-d", str(project_dir), "--deep-scan"]):
            await app.run()

        assert "drupal/webform" in app.modules
        audit = app.modules["drupal/webform"].deep_scan
        assert audit is not None
        assert audit.index_status == "found"
        assert len(audit.patches) == 1
        assert audit.patches[0]["description"] == "Fix webform"


@pytest.mark.asyncio
async def test_deep_scan_continuation_on_partial_failure(
    make_composer_project, make_git_repo
):
    """Test that failure to resolve one module does not halt auditing of other modules."""
    project_dir = make_composer_project(
        packages_map={
            "drupal/webform": "../../web/modules/contrib/webform",
            # drupal/token is in packages_map but its folder will not be created
            "drupal/token": "../../web/modules/contrib/token",
        }
    )
    make_git_repo(project_dir)
    (project_dir / "composer.json").write_text(
        '{"require": {"drupal/core": "^10.0.0"}}'
    )
    (project_dir / "composer.lock").write_text(
        '{"packages": [{"name": "drupal/core", "version": "10.0.0"}]}'
    )

    mod1 = project_dir / "web" / "modules" / "contrib" / "webform"
    mod1.mkdir(parents=True, exist_ok=True)
    (mod1 / "webform.module").write_text("<?php\n")
    await asyncio.to_thread(
        subprocess.run, ["git", "add", "."], cwd=project_dir, check=True
    )
    await asyncio.to_thread(
        subprocess.run,
        ["git", "commit", "-m", "Add webform"],
        cwd=project_dir,
        check=True,
    )

    app = Application()
    with patch("drupal_scout.application.WorkersManager") as MockWorkersManager:
        MockWorkersManager.return_value.run = AsyncMock()
        with patch(
            "sys.argv",
            [
                "drupal-scout",
                "-d",
                str(project_dir),
                "-m",
                "drupal/webform",
                "drupal/token",
                "--deep-scan",
            ],
        ):
            await app.run()

        assert app.modules["drupal/webform"].deep_scan.index_status == "found"
        assert app.modules["drupal/token"].deep_scan.index_status == "unavailable"
        assert "does not exist" in app.modules["drupal/token"].deep_scan.index_reason


@pytest.mark.asyncio
async def test_deep_scan_mode_patches_orchestration(
    make_composer_project, make_git_repo
):
    """Test targeted scan with --deep-scan=patches only resolves patches, not git."""
    project_dir = make_composer_project(
        packages_map={"drupal/webform": "../../web/modules/contrib/webform"},
        patches_inline={"drupal/webform": {"Fix webform": "patches/webform.patch"}},
    )
    make_git_repo(project_dir)
    (project_dir / "composer.json").write_text(
        json.dumps(
            {
                "require": {"drupal/core": "^10.0.0"},
                "extra": {
                    "patches": {
                        "drupal/webform": {"Fix webform": "patches/webform.patch"}
                    }
                },
            }
        )
    )
    (project_dir / "composer.lock").write_text(
        json.dumps({"packages": [{"name": "drupal/core", "version": "10.0.0"}]})
    )

    mod1 = project_dir / "web" / "modules" / "contrib" / "webform"
    mod1.mkdir(parents=True, exist_ok=True)

    app = Application()
    with patch("drupal_scout.application.WorkersManager") as MockWorkersManager:
        MockWorkersManager.return_value.run = AsyncMock()
        with patch(
            "sys.argv",
            [
                "drupal-scout",
                "-d",
                str(project_dir),
                "-m",
                "drupal/webform",
                "--deep-scan=patches",
            ],
        ):
            await app.run()

        audit = app.modules["drupal/webform"].deep_scan
        assert audit is not None
        assert audit.mode == "patches"
        assert len(audit.patches) == 1
        assert audit.index_status == AuditStatus.UNAVAILABLE


@pytest.mark.asyncio
async def test_deep_scan_mode_git_orchestration(make_composer_project, make_git_repo):
    """Test targeted scan with --deep-scan=git only checks git, not patches."""
    project_dir = make_composer_project(
        packages_map={"drupal/webform": "../../web/modules/contrib/webform"},
        patches_inline={"drupal/webform": {"Fix webform": "patches/webform.patch"}},
    )
    make_git_repo(project_dir)
    (project_dir / "composer.json").write_text(
        json.dumps(
            {
                "require": {"drupal/core": "^10.0.0"},
                "extra": {
                    "patches": {
                        "drupal/webform": {"Fix webform": "patches/webform.patch"}
                    }
                },
            }
        )
    )
    (project_dir / "composer.lock").write_text(
        json.dumps({"packages": [{"name": "drupal/core", "version": "10.0.0"}]})
    )

    mod1 = project_dir / "web" / "modules" / "contrib" / "webform"
    mod1.mkdir(parents=True, exist_ok=True)
    (mod1 / "webform.module").write_text("<?php\n")
    await asyncio.to_thread(
        subprocess.run, ["git", "add", "."], cwd=project_dir, check=True
    )
    await asyncio.to_thread(
        subprocess.run,
        ["git", "commit", "-m", "Add webform"],
        cwd=project_dir,
        check=True,
    )

    app = Application()
    with patch("drupal_scout.application.WorkersManager") as MockWorkersManager:
        MockWorkersManager.return_value.run = AsyncMock()
        with patch(
            "sys.argv",
            [
                "drupal-scout",
                "-d",
                str(project_dir),
                "-m",
                "drupal/webform",
                "--deep-scan=git",
            ],
        ):
            await app.run()

        audit = app.modules["drupal/webform"].deep_scan
        assert audit is not None
        assert audit.mode == "git"
        assert audit.index_status == AuditStatus.FOUND
        assert len(audit.patches) == 0

import asyncio
import json
import os
from argparse import SUPPRESS, ArgumentParser, ArgumentTypeError
from collections.abc import Sequence
from sys import exit
from typing import TYPE_CHECKING

import jq

from .deep_scan import audit_modules_async
from .exceptions import *
from .formatters.formatterfactory import FormatterFactory
from .module import Module
from .output import ConsoleOutputHandler, logger
from .workers_manager import WorkersManager

if TYPE_CHECKING:
    from .updates import ProgressCallback, UpdateReport


def _parse_include(value: str) -> frozenset[str]:
    checks = [token.strip() for token in value.split(",")]
    if any(check not in {"install", "security"} for check in checks):
        raise ArgumentTypeError("expected install and/or security, separated by commas")
    return frozenset(checks)


def _parse_kind(value: str) -> frozenset[str]:
    kinds = [token.strip().lower() for token in value.split(",")]
    if any(kind not in {"all", "major", "minor", "patch"} for kind in kinds):
        raise ArgumentTypeError(
            "expected all, major, minor, and/or patch, separated by commas"
        )
    return frozenset(kinds)


class Application:
    """
    The main application class.
    """

    def __init__(self, output_handler=None):
        self.output = output_handler or ConsoleOutputHandler()
        self._ddev_cleanup_unconfirmed = False
        self.__modules = {}
        self.__drupal_core_version = (
            "8.8"  # default and minimal supported Drupal core version for upgrade
        )

    @property
    def modules(self) -> dict:
        return self.__modules

    @modules.setter
    def modules(self, value: dict) -> None:
        self.__modules = value

    @property
    def drupal_core_version(self) -> str:
        return self.__drupal_core_version

    @drupal_core_version.setter
    def drupal_core_version(self, value: str) -> None:
        self.__drupal_core_version = value

    async def run(self):
        # This is the main entry point for the application.
        # It should check the existence of the composer.json and composer.lock files,
        # parse the composer.json file to get the required modules,
        # parse the composer.lock file to get the installed versions of the modules,
        # and output the results in a human-readable format.

        try:
            parser = ArgumentParser()
            parser = self.get_argparser_configuration(parser)
            args = parser.parse_args()

            if hasattr(args, "command") and args.command == "info":
                await self.handle_info(args)
                return

            if args.command in ("updates", "module-status"):
                if args.composer_runner == "ddev" and args.composer_path:
                    parser.error(
                        "--composer-path cannot be combined with --composer-runner ddev"
                    )
                if args.format not in ("table", "json"):
                    parser.error("update reports support only table and json formats")
                await self._run_updates(args)
                return

            # Targeted scan: specific modules provided via CLI
            if args.modules:
                await self._run_targeted_scan(args)
                return

            # Full environment scan
            await self._run_environment_scan(args)

        except (
            ComposerV1Exception,
            DirectoryNotFoundException,
            NoComposerJSONFileException,
        ) as e:
            logger.warning(e.message)
            exit(1)

    async def _run_updates(self, args) -> None:
        from .formatters.updateformatter import format_json, format_table

        details = args.command == "module-status"
        self._ddev_cleanup_unconfirmed = False
        checks = set().union(*args.include)
        check_installability = "install" in checks
        check_security = "security" in checks
        raw_kinds = set().union(*getattr(args, "kind", ()))
        update_kinds: list[str] | None = (
            None
            if not raw_kinds or "all" in raw_kinds
            else [kind for kind in ("major", "minor", "patch") if kind in raw_kinds]
        )
        try:
            with self.output.update_progress(args.format == "table") as progress:
                report = await self.get_update_report(
                    args.directory,
                    composer_runner=args.composer_runner,
                    composer_path=args.composer_path,
                    scope=args.update_scope,
                    include_dev=args.include_dev,
                    check_installability=check_installability,
                    check_security=check_security,
                    update_kinds=update_kinds,
                    package=args.package if details else None,
                    fallback_network=not args.no_fallback_network,
                    progress=progress,
                )
        except (ValueError, TypeError) as exc:
            logger.error("%s", exc)
            exit(1)
        except asyncio.CancelledError:
            if self._ddev_cleanup_unconfirmed:
                logger.warning(
                    "DDEV Composer may continue until its container-side timeout; "
                    "termination is unconfirmed."
                )
            raise
        if args.format == "json":
            self.output.write_raw(format_json(report))
        else:
            self.output.print(
                format_table(
                    report,
                    check_installability=check_installability,
                    check_security=check_security,
                    compact=not details,
                    use_symbols=self.output.supports_unicode(),
                )
            )
        if report["status"] != "complete":
            exit(1)

    async def get_update_report(
        self,
        directory: str,
        *,
        composer_runner: str = "auto",
        composer_path: str | None = None,
        scope: str = "all",
        include_dev: bool = False,
        check_installability: bool = False,
        check_security: bool = False,
        update_kinds: Sequence[str] | None = None,
        package: str | None = None,
        fallback_network: bool = True,
        progress: "ProgressCallback | None" = None,
    ) -> "UpdateReport":
        from pathlib import Path

        from .composer import ComposerRunner
        from .updates import build_report

        project = Path(directory).resolve()
        runner = ComposerRunner(
            project,
            runner=composer_runner,
            composer_path=composer_path,
            check_installability=check_installability,
            check_security=check_security,
        )
        try:
            return await build_report(
                project,
                runner,
                scope=scope,
                include_dev=include_dev,
                check_installability=check_installability,
                check_security=check_security,
                update_kinds=update_kinds,
                package=package,
                fallback_network=fallback_network,
                progress=progress,
            )
        except asyncio.CancelledError:
            self._ddev_cleanup_unconfirmed = bool(
                getattr(runner, "ddev_interrupted", False)
                or getattr(runner, "ddev_exec_active", 0)
                or getattr(runner, "ddev_cleanup_unconfirmed", False)
            )
            raise

    async def _run_targeted_scan(self, args) -> None:
        """Scan one or more specific modules and optionally use local lock metadata."""
        self.__drupal_core_version = self._resolve_targeted_core_version(args)
        for name in args.modules:
            self.__modules[name] = Module(name)

        use_lock_version = False
        composer_lock_path = os.path.join(args.directory, "composer.lock")
        if not args.no_lock and os.path.isfile(composer_lock_path):
            self.determine_module_versions(args)
            use_lock_version = True
        elif not args.no_lock:
            logger.warning(
                "composer.lock was not found; running targeted scan without installed-version protection."
            )
        else:
            logger.warning(
                "The composer.lock file was not used to determine installed versions of targeted modules."
            )

        workers_manager = WorkersManager(
            modules=list(self.__modules.values()),
            current_core=self.__drupal_core_version,
            use_lock_version=use_lock_version,
            concurrency_limit=args.limit,
            output=self.output,
        )
        await workers_manager.run()

        deep_scan_mode = getattr(args, "deep_scan", None)
        if deep_scan_mode:
            mode_str = "all" if deep_scan_mode is True else str(deep_scan_mode)
            await audit_modules_async(
                list(self.__modules.values()), args.directory, mode=mode_str
            )

        formatter = FormatterFactory.get_formatter(args)
        if formatter:
            self.output.print(formatter.format(list(self.__modules.values())))

    def _resolve_targeted_core_version(self, args) -> str:
        """Resolve Drupal core version for targeted scans with CLI override + environment fallback."""
        if args.core:
            resolved_core = args.core.replace("^", "").replace("~", "")
            logger.warning(f"Using Drupal core version from --core: {resolved_core}")
            return resolved_core

        try:
            self.determine_drupal_core_version(args)
            if self.__drupal_core_version:
                return self.__drupal_core_version
        except FileNotFoundError:
            pass
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            pass

        logger.error(
            "Unable to determine Drupal core version. Provide --core or run inside a project directory with "
            "composer.lock/composer.json."
        )
        exit(1)

    async def _run_environment_scan(self, args) -> None:
        """Scan all modules discovered from the Drupal project's composer files."""
        # check if the directory exists and whether the composer.json file exists in it
        if not os.path.isdir(args.directory):
            raise DirectoryNotFoundException(
                f"The directory {args.directory} does not exist."
            )

        # check if the directory contains the composer.json file
        if not os.path.isfile(os.path.join(args.directory, "composer.json")):
            raise NoComposerJSONFileException()

        # check if the Drupal project uses Composer 2
        if not self.is_composer2(args):
            raise ComposerV1Exception()

        # determine the Drupal core version
        self.determine_drupal_core_version(args)

        # get the required modules from the composer.json file
        self.get_required_modules(args)

        if len(self.__modules) > 0:
            if not args.no_lock and os.path.isfile(
                os.path.join(args.directory, "composer.lock")
            ):
                self.determine_module_versions(args)
            elif args.no_lock:
                logger.warning(
                    "The composer.lock file was not used to determine the installed versions of the modules."
                )
                logger.warning(
                    "The only Drupal core version will be use to determine the transitive versions of the modules."
                )

            # create the workers manager
            workers_manager = WorkersManager(
                modules=list(self.__modules.values()),
                current_core=self.__drupal_core_version,
                use_lock_version=not args.no_lock,
                concurrency_limit=args.limit,
                output=self.output,
            )
            await workers_manager.run()

            deep_scan_mode = getattr(args, "deep_scan", None)
            if deep_scan_mode:
                mode_str = "all" if deep_scan_mode is True else str(deep_scan_mode)
                await audit_modules_async(
                    list(self.__modules.values()), args.directory, mode=mode_str
                )

            # output the results
            formatter = FormatterFactory.get_formatter(args)
            if formatter:
                self.output.print(formatter.format(list(self.__modules.values())))

        else:
            logger.warning("No modules were found in the composer.json file.")

    def get_argparser_configuration(self, parser) -> ArgumentParser:
        """
        Get the configuration of the ArgumentParser object.
        :param parser:  the ArgumentParser object
        :type  parser:  ArgumentParser
        :return:    the ArgumentParser object
        """
        parser.description = "Scout out for transitive versions of Drupal modules for the upgrade of the core."
        parser.add_argument(
            "-v",
            "--version",
            action="version",
            version=f"drupal-scout {self.get_version()}",
        )
        parser.add_argument(
            "-d",
            "--directory",
            help="The directory of the Drupal installation.",
            type=str,
            default=".",
        )
        # special argument to support the composer.lock file
        parser.add_argument(
            "-n",
            "--no-lock",
            help="Do not use the composer.lock file to determine the installed versions of the modules.",
            action="store_true",
            default=False,
        )
        parser.add_argument(
            "-l",
            "--limit",
            help="Maximum number of concurrent network requests. This prevents overwhelming the upstream API "
            "and hitting rate limits. Default: 10.",
            type=int,
            default=10,
        )

        # "table" format is for human-readable output in the console
        # "json" format is for machine-readable output
        # "suggest" format is for the suggestion of the transitive versions of the modules
        # in the separate composer.json file
        parser.add_argument(
            "-f",
            "--format",
            help="The output format. By default, the application will use the table format.",
            choices=["table", "json", "suggest"],
            default="table",
        )

        # the following argument is only available for the "suggest" format
        parser.add_argument(
            "-s",
            "--save-dump",
            help="Use in pair with --format suggest to dump the suggested composer.json file to the specified path.",
            default=False,
            action="store_true",
        )

        parser.add_argument(
            "-c",
            "--core",
            help="Optional Drupal core version override for targeted module scans (e.g. 10.0.0). "
            "If omitted, the core version is auto-detected from composer.lock/composer.json in --directory.",
            type=str,
            default=None,
        )

        parser.add_argument(
            "-m",
            "--modules",
            nargs="+",
            help="One or more specific Drupal module names to scan (e.g. drupal/webform drupal/ctools). "
            "When provided, the full environment scan is skipped. The tool still uses composer.lock from "
            "--directory for installed-version protection when available.",
            default=[],
        )

        parser.add_argument(
            "--deep-scan",
            dest="deep_scan",
            nargs="?",
            const="all",
            default=None,
            choices=["all", "patches", "git"],
            help="Perform a read-only local deep scan (Git index, commit history, and Composer patches). Optional mode: all (default), patches, git.",
        )

        subparsers = parser.add_subparsers(dest="command")
        subparsers.add_parser(
            "info", help="Diagnostic information about the tool and environment"
        )
        updates = subparsers.add_parser("updates", help="Report Drupal package updates")
        selection = updates.add_mutually_exclusive_group()
        selection.add_argument(
            "--core", dest="update_scope", action="store_const", const="core"
        )
        selection.add_argument(
            "--modules", dest="update_scope", action="store_const", const="modules"
        )
        selection.add_argument(
            "--themes", dest="update_scope", action="store_const", const="themes"
        )
        selection.add_argument(
            "--all", dest="update_scope", action="store_const", const="all"
        )
        updates.set_defaults(update_scope="all")
        updates.add_argument(
            "--kind",
            action="append",
            type=_parse_kind,
            default=[],
            metavar="KINDS",
            help="Filter updates by kind: all, major, minor, and/or patch (comma-separated)",
        )
        details = subparsers.add_parser(
            "module-status", help="Check locked Drupal packages in detail"
        )
        details.add_argument(
            "package",
            help="Package name or quoted pattern, e.g. paragraphs or 'drupal/para*'",
        )
        details.set_defaults(update_scope="all")
        for update_parser in (updates, details):
            update_parser.add_argument("-d", "--directory", default=SUPPRESS)
            update_parser.add_argument(
                "-f", "--format", choices=["table", "json"], default=SUPPRESS
            )
            update_parser.add_argument(
                "--with-dev", dest="include_dev", action="store_true"
            )
            update_parser.add_argument(
                "--include",
                action="append",
                type=_parse_include,
                default=[],
                metavar="CHECKS",
                help="Include install and/or security checks (comma-separated)",
            )
            update_parser.add_argument(
                "--composer-runner", choices=["auto", "host", "ddev"], default="auto"
            )
            update_parser.add_argument("--composer-path")
            update_parser.add_argument(
                "--no-fallback-network",
                action="store_true",
                help="Disable independent public release lookups in DDEV fallback",
            )

        return parser

    def get_version(self):
        """
        Identify the current version of the application dynamically.
        :return: String representation of the version
        """
        import importlib.metadata
        import re

        try:
            return importlib.metadata.version("drupal-scout")
        except importlib.metadata.PackageNotFoundError:
            try:
                # relative path to find pyproject.toml in the source tree
                current_dir = os.path.dirname(os.path.abspath(__file__))
                pyproject_path = os.path.join(
                    os.path.dirname(current_dir), "pyproject.toml"
                )
                with open(pyproject_path, "r") as f:
                    content = f.read()
                    match = re.search(r'version\s*=\s*"([^"]+)"', content)
                    if match:
                        return match.group(1)
            except (OSError, UnicodeError, ValueError) as exc:
                logger.debug("Unable to read project version: %s", exc)
        return "Unknown"

    async def handle_info(self, args):
        """
        Handle the 'info' subcommand to provide diagnostic information about the tool and environment.
        """
        import subprocess

        version = self.get_version()

        jq_status = "NOT FOUND OR NOT FUNCTIONAL"
        try:
            await asyncio.to_thread(
                subprocess.run,
                ["jq", "--version"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=True,
            )
            jq_status = "FOUND and FUNCTIONAL"
        except (subprocess.SubprocessError, FileNotFoundError):
            pass

        composer_json_str = (
            "DETECTED"
            if os.path.isfile(os.path.join(args.directory, "composer.json"))
            else "NOT DETECTED"
        )
        composer_lock_str = (
            "DETECTED"
            if os.path.isfile(os.path.join(args.directory, "composer.lock"))
            else "NOT DETECTED"
        )

        composer2_status_str = "DETECTED" if self.is_composer2(args) else "NOT DETECTED"

        composer_runner_str = "auto (unavailable)"
        try:
            from pathlib import Path

            from .composer import ComposerRunner

            runner = ComposerRunner(
                Path(args.directory),
                runner="auto",
                check_installability=False,
                check_security=False,
            )
            try:
                available = await runner.initialize()
            except (OSError, ValueError, TypeError, RuntimeError) as exc:
                logger.debug("Unable to probe Composer runner: %s", exc)
                composer_runner_str = f"{runner.selected} (unavailable: {exc})"
            else:
                if available:
                    if runner.version:
                        composer_runner_str = (
                            f"{runner.selected} (available, Composer {runner.version})"
                        )
                    else:
                        composer_runner_str = f"{runner.selected} (available)"
                else:
                    composer_runner_str = (
                        f"{runner.selected} (unavailable: {runner.reason})"
                    )
        except (OSError, ValueError, TypeError, RuntimeError) as exc:
            logger.debug("Unable to detect Composer runner: %s", exc)

        core_version = "[Unknown]"
        if composer_json_str == "DETECTED":
            try:
                if composer_lock_str == "DETECTED":
                    args_mock = type(
                        "Args",
                        (object,),
                        {"no_lock": False, "directory": args.directory},
                    )()
                else:
                    args_mock = type(
                        "Args",
                        (object,),
                        {"no_lock": True, "directory": args.directory},
                    )()

                # Use contextlib for cleaner stream suppression
                import contextlib
                import io

                with (
                    contextlib.redirect_stdout(io.StringIO()),
                    contextlib.redirect_stderr(io.StringIO()),
                ):
                    self.determine_drupal_core_version(args_mock)
                    # Use public property to avoid __ direct access if possible
                    core_version = self.drupal_core_version
            except (
                OSError,
                ValueError,
                TypeError,
                KeyError,
                StopIteration,
                AttributeError,
            ) as exc:
                logger.debug("Unable to determine Drupal core version: %s", exc)

        status_data = {
            "Version": f"{version} (verified from metadata)",
            "Dependencies (jq)": jq_status,
            "composer.json": composer_json_str,
            "composer.lock": composer_lock_str,
            "Composer 2": composer2_status_str,
            "Composer Runner": composer_runner_str,
            "Drupal Core Version": core_version,
        }
        self.output.render_info_table(f"Drupal Scout v{version} Status", status_data)

    def is_composer2(self, args):
        """
        Check if the Drupal project uses Composer 2.

        Detection checks the lockfile first, then Composer runtime markers, and
        finally the Composer 2 installed metadata shape. Missing or malformed
        optional metadata is inconclusive and does not escape this predicate.
        :param args:    the arguments passed to the application
        :type args:     argparse.Namespace
        :return:        True if the Drupal project uses Composer 2, False otherwise
        :rtype:         bool
        """
        project_directory = args.directory

        try:
            with open(os.path.join(project_directory, "composer.lock"), "r") as file:
                composer_lock = json.load(file)
            plugin_api_version = (
                composer_lock.get("plugin-api-version")
                if isinstance(composer_lock, dict)
                else None
            )
            if isinstance(plugin_api_version, str) and plugin_api_version.startswith(
                "2."
            ):
                return True
        except (OSError, UnicodeError, json.JSONDecodeError, TypeError):
            pass

        composer_directory = os.path.join(project_directory, "vendor", "composer")
        for filename in (
            "InstalledVersions.php",
            "installed.php",
            "platform_check.php",
        ):
            if os.path.isfile(os.path.join(composer_directory, filename)):
                return True

        try:
            with open(os.path.join(composer_directory, "installed.json"), "r") as file:
                installed = json.load(file)
            if isinstance(installed, dict) and "packages" in installed:
                return True
        except (OSError, UnicodeError, json.JSONDecodeError, TypeError):
            pass

        return False

    def determine_drupal_core_version(self, args):
        """
        Get the version of the Drupal core or use the default version.
        :param args:    the arguments passed to the application
        :type args:     argparse.Namespace
        """
        # default Drupal core version
        if not args.no_lock:
            with open(os.path.join(args.directory, "composer.lock"), "r") as f:
                composer_lock = json.load(f)
                self.__drupal_core_version = (
                    jq.compile(
                        '.packages[] | select(.name == "drupal/core") | .version'
                    )
                    .input(composer_lock)
                    .first()
                )
        else:
            with open(os.path.join(args.directory, "composer.json"), "r") as f:
                composer_json = json.load(f)
                # Drupal core version can be represented by "drupal/core" requirement
                # or within the "drupal/core-recommended" requirement
                if "drupal/core" in composer_json["require"]:
                    # clear special characters from the version
                    self.__drupal_core_version = (
                        composer_json["require"]["drupal/core"]
                        .replace("^", "")
                        .replace("~", "")
                    )
                elif "drupal/core-recommended" in composer_json["require"]:
                    # clear special characters from the version
                    self.__drupal_core_version = (
                        composer_json["require"]["drupal/core-recommended"]
                        .replace("^", "")
                        .replace("~", "")
                    )
        logger.warning("The Drupal core version is: " + self.__drupal_core_version)

    def get_required_modules(self, args):
        """
        Get the list of required modules from the composer.json file.
        :param args:    the arguments passed to the application
        :type args:     argparse.Namespace
        :return:        the list of required modules
        :rtype:         list
        """
        with open(os.path.join(args.directory, "composer.json"), "r") as f:
            composer_json = json.load(f)
            # load required modules, but only with drupal/* prefix and exclude modules with drupal/core prefix
            found_modules = (
                jq.compile(
                    '.require | keys | map(select(startswith("drupal/"))) | map(select('
                    'startswith("drupal/core") | not))'
                )
                .input(composer_json)
                .first()
            )
            for module in found_modules:
                self.__modules[module] = Module(module)

    def determine_module_versions(self, args):
        """
        Get the versions of the required modules described in the "composer.lock" file.
        :param args:      the arguments passed to the application
        :return:          the list of required modules with their versions
        :rtype:           list
        """
        if len(self.__modules) == 0:
            logger.warning("No modules to check.")
            exit(0)

        with open(os.path.join(args.directory, "composer.lock"), "r") as f:
            composer_lock = json.load(f)
            for module_name in self.__modules:
                module = self.__modules.get(module_name)
                if module is None:
                    continue
                # look for the module with name in the packages array
                module_version = None
                try:
                    module_version = (
                        jq.compile(
                            f'.packages | map(select(.name == "{module.name}")) | .[].version'
                        )
                        .input(composer_lock)
                        .first()
                    )
                except StopIteration:
                    module_version = None
                # save the module name and version in the versioned_modules array
                module.version = module_version
                self.__modules[module.name] = module

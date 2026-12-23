"""Read-only, lockfile-based Drupal package update reporting."""

import asyncio
import inspect
import json
import re
import shlex
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, NotRequired, Protocol, TypedDict

from packaging.version import InvalidVersion, Version

from .composer import ProcessResult


@dataclass(frozen=True)
class ProgressEvent:
    phase: Literal[
        "preparation", "availability", "security", "fallback", "installability"
    ]
    completed: int | None = None
    total: int | None = None
    slow: tuple[tuple[str, int], ...] = ()


CANDIDATE_TIMEOUT = 30.0
SLOW_CHECK_THRESHOLD = 15.0
SLOW_CHECK_INTERVAL = 1.0


ProgressCallback = Callable[[ProgressEvent], None]


class Availability(TypedDict):
    status: str
    available_version: str | None
    update_kind: str
    stability: str
    reason: str | None


class Installability(TypedDict):
    status: str
    candidate: str | None
    scenario: str | None
    reason: str | None


class Advisory(TypedDict):
    package: str
    id: str | None
    title: str | None
    url: str | None
    severity: str | None


class SecurityAssessment(TypedDict):
    status: str
    advisories: list[Advisory]
    reason: str | None


class RunnerContext(TypedDict):
    requested: str
    selected: str
    status: str
    reason: str | None


class ProjectContext(TypedDict):
    directory: str
    checked_at: str
    lock_source: str
    lock_freshness: str
    composer_version: str | None
    php_version: str | None
    runner: RunnerContext
    source_context: str | None
    scope: str
    include_dev: bool
    check_scenario: str | None
    update_kinds: NotRequired[list[str]]
    target_package: NotRequired[str]
    target_pattern: NotRequired[str]
    target_packages: NotRequired[list[str]]


class ApproximateRelease(TypedDict):
    version: str
    source: str


class PackageResult(TypedDict):
    name: str
    category: str
    relationship: str
    locked_version: str
    members: list[dict[str, str]]
    availability: Availability
    installability: Installability
    security: SecurityAssessment
    approximate_release: NotRequired[ApproximateRelease]


class UpdateReport(TypedDict):
    schema_version: int
    status: str
    context: ProjectContext
    results: list[PackageResult]
    categories: dict[str, str]
    summary: dict[str, int]
    warnings: list[str]


class Runner(Protocol):
    requested: str
    selected: str
    version: str | None
    ddev_stopped: bool

    @property
    def reason(self) -> str | None: ...

    async def initialize(self) -> bool: ...

    async def run(self, *args: str, timeout: float | None = None) -> ProcessResult: ...


@dataclass
class LockedPackage:
    name: str
    version: str
    category: str
    relationship: str
    members: list["LockedPackage"] = field(default_factory=list)


CORE_PACKAGES = {
    "drupal/core",
    "drupal/core-recommended",
    "drupal/core-composer-scaffold",
    "drupal/core-project-message",
    "drupal/core-dev",
}

SCENARIO = "Exact candidate; root constraints unchanged; dependencies may change"
LIMITATIONS = (
    "Locked versions may differ from deployed or enabled packages. "
    "Manually installed extensions and Drupal update status are not checked."
)


def _read_object(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Cannot read valid {path.name}: {exc}") from exc
    if not isinstance(value, dict):
        raise TypeError(f"Invalid {path.name}: expected an object")
    return value


def load_inventory(directory: Path, include_dev: bool) -> list[LockedPackage]:
    project = _read_object(directory / "composer.json")
    lock = _read_object(directory / "composer.lock")
    require = project.get("require", {})
    require_dev = project.get("require-dev", {})
    if not isinstance(require, dict) or not isinstance(require_dev, dict):
        raise TypeError("Invalid composer.json: requirements must be objects")
    packages = lock.get("packages")
    dev_packages = lock.get("packages-dev", [])
    if not isinstance(packages, list) or not isinstance(dev_packages, list):
        raise TypeError("Invalid composer.lock: packages must be arrays")
    root_names = set(require) | (set(require_dev) if include_dev else set())
    inventory: list[LockedPackage] = []
    core_members: list[LockedPackage] = []
    core: LockedPackage | None = None
    seen: set[str] = set()
    for raw in packages + (dev_packages if include_dev else []):
        if not isinstance(raw, dict):
            raise TypeError("Invalid package entry in composer.lock")
        name, version, kind = raw.get("name"), raw.get("version"), raw.get("type")
        if not isinstance(name, str) or not isinstance(version, str):
            raise TypeError("Invalid package name or version in composer.lock")
        if name in seen:
            raise ValueError(f"Duplicate locked package: {name}")
        seen.add(name)
        category = (
            "core"
            if name in CORE_PACKAGES
            else {"drupal-module": "module", "drupal-theme": "theme"}.get(
                kind if isinstance(kind, str) else ""
            )
        )
        if category is None:
            continue
        item = LockedPackage(
            name, version, category, "direct" if name in root_names else "transitive"
        )
        if name == "drupal/core":
            core = item
        elif category == "core":
            core_members.append(item)
        else:
            inventory.append(item)
    if core is None:
        raise ValueError("composer.lock does not contain drupal/core")
    core.members = core_members
    return [core, *inventory]


def _dev_commit(version: str) -> str | None:
    match = re.search(r"\s+([0-9a-fA-F]+)$", version.strip())
    return match.group(1) if match else None


def _normalize_dev_branch(version: str) -> str | None:
    cleaned = re.sub(r"\s+[0-9a-fA-F]+$", "", version.strip())
    if cleaned.startswith("dev-"):
        return cleaned[4:]
    if cleaned.endswith("-dev"):
        return cleaned[:-4]
    return None


def _versions_match(locked: str, reported: Any) -> bool:
    if not isinstance(reported, str):
        return False
    if locked == reported:
        return True
    locked_branch = _normalize_dev_branch(locked)
    reported_branch = _normalize_dev_branch(reported)
    return locked_branch is not None and locked_branch == reported_branch


def _availability(
    current: str, latest: Any, *, reported_version: str | None = None
) -> Availability:
    unknown: Availability = {
        "status": "unknown",
        "available_version": None,
        "update_kind": "unknown",
        "stability": "unknown",
        "reason": "Composer did not provide a comparable version",
    }
    if not isinstance(latest, str) or not latest or latest.startswith("["):
        return unknown
    if _normalize_dev_branch(current) is not None and _versions_match(current, latest):
        cur_sha = _dev_commit(reported_version or current)
        new_sha = _dev_commit(latest)
        if cur_sha and new_sha and cur_sha.lower() != new_sha.lower():
            return {
                "status": "unknown",
                "available_version": None,
                "update_kind": "unknown",
                "stability": "dev",
                "reason": f"dev branch has newer commits ({cur_sha} -> {new_sha})",
            }
        return {
            "status": "up_to_date",
            "available_version": latest,
            "update_kind": "unknown",
            "stability": "dev",
            "reason": None,
        }
    try:
        old, new = Version(current), Version(latest)
    except InvalidVersion:
        return unknown
    stability = (
        "dev" if new.is_devrelease else "prerelease" if new.is_prerelease else "stable"
    )
    if new <= old:
        return {
            "status": "up_to_date",
            "available_version": latest,
            "update_kind": "unknown",
            "stability": stability,
            "reason": None,
        }
    kind = (
        "major"
        if new.major != old.major
        else "minor"
        if new.minor != old.minor
        else "patch"
        if new.micro != old.micro
        else "unknown"
    )
    return {
        "status": "update",
        "available_version": latest,
        "update_kind": kind,
        "stability": stability,
        "reason": None,
    }


def _failure(reason: str) -> Availability:
    return {
        "status": "unknown",
        "available_version": None,
        "update_kind": "unknown",
        "stability": "unknown",
        "reason": reason,
    }


def _assessment(status: str, reason: str | None = None) -> Installability:
    return {"status": status, "candidate": None, "scenario": None, "reason": reason}


def _security(status: str, reason: str | None = None) -> SecurityAssessment:
    return {"status": status, "advisories": [], "reason": reason}


def _json_object(text: str) -> dict[str, Any] | None:
    try:
        value = json.loads(text)
    except (ValueError, TypeError):
        return None
    return value if isinstance(value, dict) else None


def _advisories(payload: dict[str, Any]) -> dict[str, list[Advisory]] | None:
    raw = payload.get("advisories")
    if not isinstance(raw, (dict, list)):
        return None
    if isinstance(raw, list):
        if raw:
            return None
        return {}
    found: dict[str, list[Advisory]] = {}
    for package, entries in raw.items():
        if not isinstance(package, str) or not isinstance(entries, list):
            return None
        findings: list[Advisory] = []
        for entry in entries:
            if not isinstance(entry, dict):
                return None

            def optional_text(value: Any) -> str | None:
                return value if isinstance(value, str) else None

            findings.append(
                {
                    "package": package,
                    "id": optional_text(entry.get("advisoryId"))
                    or optional_text(entry.get("cve")),
                    "title": optional_text(entry.get("title")),
                    "url": optional_text(entry.get("link")),
                    "severity": optional_text(entry.get("severity")),
                }
            )
        found[package] = findings
    return found


def _manual_check_command(
    runner: Runner, constraints: list[str], include_dev: bool
) -> str:
    if getattr(runner, "selected", "host") == "ddev":
        prefix = ["ddev", "composer"]
    else:
        composer_path = getattr(runner, "composer_path", None)
        prefix = [composer_path or "composer"]
    cmd = [*prefix, "update", *constraints, "--with-all-dependencies", "--dry-run"]
    if not include_dev:
        cmd.append("--no-dev")
    return shlex.join(cmd)


async def _run_command(
    runner: Runner, *args: str, timeout: float | None = None
) -> ProcessResult:
    if timeout is not None and "timeout" in inspect.signature(runner.run).parameters:
        return await runner.run(*args, timeout=timeout)
    return await runner.run(*args)


async def _check_candidate(
    runner: Runner, item: LockedPackage, candidate: str, include_dev: bool
) -> Installability:
    result = _assessment("unknown")
    result["candidate"] = candidate
    result["scenario"] = SCENARIO
    names = [item.name]
    if item.category == "core":
        names += [
            member.name for member in item.members if member.name != "drupal/core-dev"
        ]
    constraints = [f"{name}:{candidate}" for name in names]
    args = [
        "update",
        *constraints,
        "--with-all-dependencies",
        "--dry-run",
        "--no-progress",
    ]
    if not include_dev:
        args.append("--no-dev")
    process = await _run_command(runner, *args, timeout=CANDIDATE_TIMEOUT)
    output = f"{process.stdout}\n{process.stderr}"
    if process.error:
        manual = _manual_check_command(runner, constraints, include_dev)
        result["reason"] = f"{process.error}; run manually: {manual}"
    elif process.returncode == 0:
        # A successful command can choose another version or perform no operation.
        if all(
            re.search(
                rf"{re.escape(name)}\s*\([^)]*(?:=>\s*)?v?{re.escape(candidate)}(?:\s|[,)])",
                output,
                re.IGNORECASE,
            )
            for name in names
        ):
            result["status"] = "installable"
        else:
            result["reason"] = (
                "Candidate was not confirmed in Composer's proposed operations"
            )
    elif (
        process.returncode == 2
        and re.search(r"could not be resolved|conflict", output, re.IGNORECASE)
    ) or re.search(r"temporary constraint[^\n]*not a subset", output, re.IGNORECASE):
        result["status"] = "blocked"
        requirement = re.search(
            r"Root composer\.json requires ([a-z0-9_.-]+/[a-z0-9_.-]+)\s+([\^~<>=0-9.*|+-]+)",
            output,
            re.IGNORECASE,
        )
        if requirement:
            result["reason"] = (
                f"Root requirement {requirement.group(1)} {requirement.group(2)} conflicts"
            )
        elif re.search(r"root composer\.json|root requirement", output, re.IGNORECASE):
            result["reason"] = "Composer reported a root requirement conflict"
        elif re.search(r"requires (?:php|ext-)|php version", output, re.IGNORECASE):
            result["reason"] = (
                "Composer reported a PHP or extension requirement conflict"
            )
        else:
            result["reason"] = "Composer reported a dependency constraint conflict"
        diagnostic = await _run_command(
            runner,
            "prohibits",
            "--locked",
            item.name,
            candidate,
            timeout=CANDIDATE_TIMEOUT,
        )
        if not diagnostic.error:
            match = re.search(
                r"(?m)^\s*([a-z0-9_.-]+/[a-z0-9_.-]+)\s+\S+\s+(requires|conflicts)\s+([a-z0-9_.-]+/[a-z0-9_.-]+|php|ext-[a-z0-9_.-]+)\s+(\([0-9x.*^~<>=| ,+-]+\))",
                diagnostic.stdout,
                re.IGNORECASE,
            )
            if match:
                result["reason"] = (
                    f"{result['reason']}; {match.group(1)} {match.group(2)} "
                    f"{match.group(3)} {match.group(4)}"
                )
    else:
        manual = _manual_check_command(runner, constraints, include_dev)
        result["reason"] = (
            "Composer could not complete the installability check; "
            f"run manually: {manual}"
        )
    return result


async def build_report(
    directory: Path,
    runner: Runner,
    scope: str = "all",
    include_dev: bool = False,
    check_installability: bool = False,
    check_security: bool = False,
    update_kinds: Sequence[str] | None = None,
    package: str | None = None,
    fallback_network: bool = True,
    progress: ProgressCallback | None = None,
) -> UpdateReport:
    def notify(event: ProgressEvent) -> None:
        if progress is not None:
            with suppress(Exception):
                progress(event)

    notify(ProgressEvent("preparation"))
    inventory = await asyncio.to_thread(load_inventory, directory, include_dev)
    raw_kinds = {kind.lower() for kind in (update_kinds or ())}
    active_kinds: list[str] | None = (
        None
        if not raw_kinds or "all" in raw_kinds
        else [kind for kind in ("major", "minor", "patch") if kind in raw_kinds]
    )
    selected = [
        item
        for item in inventory
        if scope == "all"
        or (scope == "core" and item.category == "core")
        or (scope == "modules" and item.category == "module")
        or (scope == "themes" and item.category == "theme")
    ]
    if package is not None:
        normalized = package.lower()
        if "/" not in normalized:
            normalized = f"drupal/{normalized}"
        if not re.fullmatch(
            r"[a-z0-9*][a-z0-9_.*-]*/[a-z0-9*][a-z0-9_.*-]*", normalized
        ):
            raise ValueError(f"Invalid package name: {package}")
        pattern = re.compile("^" + re.escape(normalized).replace(r"\*", ".*") + "$")
        selected = [
            item
            for item in selected
            if pattern.fullmatch(item.name)
            or any(pattern.fullmatch(member.name) for member in item.members)
        ]
        if not selected:
            raise ValueError(
                f"Package {normalized} not found in the selected locked inventory"
            )
    available = await runner.initialize()
    reason = runner.reason or "Selected Composer environment is unavailable"
    if not available:
        category_order = {"core": 0, "module": 1, "theme": 2}
        selected.sort(key=lambda item: category_order[item.category])
    context: ProjectContext = {
        "directory": str(directory.resolve()),
        "checked_at": datetime.now().astimezone().isoformat(),
        "lock_source": "composer.lock",
        "lock_freshness": "unknown",
        "composer_version": runner.version,
        "php_version": None,
        "runner": {
            "requested": runner.requested,
            "selected": runner.selected,
            "status": "available" if available else "unavailable",
            "reason": None if available else reason,
        },
        "source_context": "configured Composer repositories" if available else None,
        "scope": scope,
        "include_dev": include_dev,
        "check_scenario": SCENARIO if check_installability else None,
    }
    if active_kinds is not None:
        context["update_kinds"] = active_kinds
    if package is not None:
        if "*" in normalized:
            context["scope"] = "packages"
            context["target_pattern"] = normalized
            context["target_packages"] = [item.name for item in selected]
        else:
            context["scope"] = "package"
            context["target_package"] = selected[0].name
    warnings: list[str] = []
    rows: list[PackageResult] = []
    categories = {
        category: "complete" if scope == "all" or scope == category else "not_selected"
        for category in ("core", "modules", "themes")
    }
    if package is not None:
        selected_categories = {
            {"core": "core", "module": "modules", "theme": "themes"}[item.category]
            for item in selected
        }
        categories = {
            category: "complete" if category in selected_categories else "not_selected"
            for category in categories
        }
    lookup: dict[str, Any] = {}
    lookup_error = reason
    if available:
        notify(ProgressEvent("availability"))
        platform = await runner.run("show", "--platform", "--format=json")
        platform_data = _json_object(platform.stdout)
        if (
            not platform.error
            and platform.returncode == 0
            and platform_data is not None
            and isinstance(platform_data.get("platform"), list)
        ):
            for platform_package in platform_data["platform"]:
                if (
                    isinstance(platform_package, dict)
                    and platform_package.get("name") == "php"
                ):
                    version = platform_package.get("version")
                    if isinstance(version, str):
                        context["php_version"] = version
                    break
        if context["php_version"] is None:
            warnings.append("Composer platform PHP version is unknown")
        validation = await runner.run("validate", "--no-check-publish")
        if validation.returncode == 0 and not validation.error:
            context["lock_freshness"] = "current"
        elif (
            "lock file is not up to date"
            in (validation.stderr + validation.stdout).lower()
        ):
            context["lock_freshness"] = "stale"
            warnings.append("composer.lock is out of sync with composer.json")
        else:
            warnings.append("Lock freshness could not be determined")
        args = ["outdated"]
        if package is not None and "*" not in normalized:
            name = selected[0].name
            args.append(
                "drupal/core*" if selected[0].category == "core" else f"{name}*"
            )
        args.extend(["--locked", "--format=json", "--all"])
        if not include_dev:
            args.append("--no-dev")
        process = await runner.run(*args)
        payload = _json_object(process.stdout)
        needs_retry = True
        if (
            not process.error
            and process.returncode == 0
            and payload is not None
            and isinstance(payload.get("locked"), list)
        ):
            for entry in payload["locked"]:
                if isinstance(entry, dict) and isinstance(entry.get("name"), str):
                    lookup[entry["name"]] = entry
            lookup_error = "Composer did not return this locked package"
            if re.search(
                r"failed|unavailable|could not|unreachable",
                process.stderr,
                re.IGNORECASE,
            ):
                lookup.clear()
                lookup_error = "Composer reported an incomplete repository lookup"
            else:
                needs_retry = False
        else:
            lookup_error = (
                process.error
                or "Composer update lookup failed or returned invalid data"
            )
        if needs_retry:
            semaphore = asyncio.Semaphore(4)

            async def retry_package(package: LockedPackage) -> None:
                args = [
                    "outdated",
                    f"{package.name}*",
                    "--locked",
                    "--format=json",
                    "--all",
                ]
                if not include_dev:
                    args.append("--no-dev")
                async with semaphore:
                    partial = await runner.run(*args)
                data = _json_object(partial.stdout)
                if (
                    not partial.error
                    and partial.returncode == 0
                    and data is not None
                    and isinstance(data.get("locked"), list)
                    and not re.search(
                        r"failed|unavailable|could not|unreachable",
                        partial.stderr,
                        re.IGNORECASE,
                    )
                ):
                    for entry in data["locked"]:
                        if (
                            isinstance(entry, dict)
                            and entry.get("name") == package.name
                        ):
                            lookup[package.name] = entry

            packages = [
                package for item in selected for package in [item, *item.members]
            ]
            await asyncio.gather(*(retry_package(package) for package in packages))
    else:
        warnings.append(f"Lockfile-only fallback: {reason}")

    for item in selected:
        row: PackageResult = {
            "name": item.name,
            "category": item.category,
            "relationship": item.relationship,
            "locked_version": item.version,
            "members": [
                {"name": member.name, "locked_version": member.version}
                for member in item.members
            ],
            "availability": _failure(lookup_error),
            "installability": _assessment("not_checked"),
            "security": _security("not_checked"),
        }
        entry = lookup.get(item.name)
        if entry and not _versions_match(item.version, entry.get("version")):
            row["availability"] = _failure(
                f"Composer reported a different locked version "
                f"(locked {item.version}, reported {entry.get('version')})"
            )
        elif entry:
            row["availability"] = _availability(
                item.version,
                entry.get("latest"),
                reported_version=entry.get("version"),
            )
        if item.category == "core" and entry:
            for member in item.members:
                companion = lookup.get(member.name)
                if not companion:
                    row["availability"] = _failure(
                        f"Missing core companion: {member.name}"
                    )
                    break
                if member.version != item.version:
                    row["availability"] = _failure(
                        "Locked core package versions are inconsistent"
                    )
                    break
                if not _versions_match(member.version, companion.get("version")):
                    row["availability"] = _failure(
                        f"Composer reported a different locked version for {member.name} "
                        f"(locked {member.version}, reported {companion.get('version')})"
                    )
                    break
        rows.append(row)

    if (
        not available
        and runner.selected == "ddev"
        and getattr(runner, "ddev_stopped", False)
        and fallback_network
    ):
        from .public_releases import public_estimates

        notify(ProgressEvent("fallback"))
        project = await asyncio.to_thread(_read_object, directory / "composer.json")
        lock = await asyncio.to_thread(_read_object, directory / "composer.lock")
        estimates = await public_estimates(
            project, lock, [item.name for item in selected]
        )
        for row in rows:
            if row["name"] in estimates:
                estimate = estimates[row["name"]]
                row["approximate_release"] = {
                    "version": estimate["version"],
                    "source": estimate["source"],
                }

    security_complete = False
    if check_security:
        findings = None
        audit_incomplete = False
        audit_reason = (
            reason
            if not available
            else "Security audit failed or returned incomplete data"
        )
        if available:
            notify(ProgressEvent("security"))
            args = ["audit", "--locked", "--format=json"]
            if not include_dev:
                args.append("--no-dev")
            audit = await runner.run(*args)
            payload = _json_object(audit.stdout)
            if not audit.error and payload is not None and audit.returncode is not None:
                findings = _advisories(payload)
                if audit.returncode != 0 and not findings:
                    findings = None
                if payload.get("ignored-advisories") or re.search(
                    r"unreachable|failed|disabled|ignored", audit.stderr, re.IGNORECASE
                ):
                    audit_incomplete = True
                    audit_reason = (
                        "Security audit has ignored or unavailable advisory data"
                    )
        security_complete = findings is not None and not audit_incomplete
        if not security_complete and not selected:
            warnings.append(audit_reason)
        for item, row in zip(selected, rows):
            if findings is None:
                row["security"] = _security("unknown", audit_reason)
            else:
                advisories: list[Advisory] = []
                seen_advisories: set[tuple[str | None, ...]] = set()
                for name in [item.name, *(member.name for member in item.members)]:
                    for advisory in findings.get(name, []):
                        key = (
                            (name, advisory["id"])
                            if advisory["id"]
                            else (
                                name,
                                advisory["title"],
                                advisory["url"],
                                advisory["severity"],
                            )
                        )
                        if key not in seen_advisories:
                            seen_advisories.add(key)
                            advisories.append(advisory)
                row["security"] = {
                    "status": "unknown"
                    if audit_incomplete
                    else "advisories_found"
                    if advisories
                    else "none_found",
                    "advisories": advisories,
                    "reason": audit_reason if audit_incomplete else None,
                }

    if active_kinds is not None:
        filtered = [
            (item, row)
            for item, row in zip(selected, rows)
            if row["availability"]["status"] != "update"
            or row["availability"]["update_kind"] in active_kinds
            or len(row["security"]["advisories"]) > 0
        ]
        selected = [item for item, _ in filtered]
        rows = [row for _, row in filtered]

    if check_installability:
        semaphore = asyncio.Semaphore(4)

        def needs_installability_check(row: PackageResult) -> bool:
            availability = row["availability"]
            return (
                availability["status"] == "update"
                and availability["available_version"] is not None
                and (
                    active_kinds is None or availability["update_kind"] in active_kinds
                )
            )

        total_candidates = sum(needs_installability_check(row) for row in rows)
        completed_candidates = 0
        active_candidates: dict[str, float] = {}
        loop = asyncio.get_running_loop()

        def slow_candidates() -> tuple[tuple[str, int], ...]:
            now = loop.time()
            return tuple(
                (name, int(now - started))
                for name, started in active_candidates.items()
                if now - started >= SLOW_CHECK_THRESHOLD
            )

        if total_candidates:
            notify(ProgressEvent("installability", 0, total_candidates))

        async def monitor_slow() -> None:
            while True:
                await asyncio.sleep(SLOW_CHECK_INTERVAL)
                slow = slow_candidates()
                if slow:
                    notify(
                        ProgressEvent(
                            "installability",
                            completed_candidates,
                            total_candidates,
                            slow=slow,
                        )
                    )

        async def assess(item: LockedPackage, row: PackageResult) -> None:
            nonlocal completed_candidates
            availability = row["availability"]
            if availability["status"] == "unknown":
                row["installability"] = _assessment("unknown", availability["reason"])
                row["installability"]["scenario"] = SCENARIO
            elif needs_installability_check(row):
                async with semaphore:
                    candidate = availability["available_version"]
                    if candidate is not None:
                        active_candidates[item.name] = loop.time()
                        try:
                            row["installability"] = await _check_candidate(
                                runner, item, candidate, include_dev
                            )
                        finally:
                            active_candidates.pop(item.name, None)
                        completed_candidates += 1
                        notify(
                            ProgressEvent(
                                "installability",
                                completed_candidates,
                                total_candidates,
                                slow=slow_candidates(),
                            )
                        )

        monitor_task = (
            asyncio.create_task(monitor_slow())
            if total_candidates and progress is not None
            else None
        )
        try:
            await asyncio.gather(
                *(assess(item, row) for item, row in zip(selected, rows))
            )
        finally:
            if monitor_task is not None:
                monitor_task.cancel()
                with suppress(asyncio.CancelledError):
                    await monitor_task

    incomplete = not available or (check_security and not security_complete)
    for row in rows:
        if any(
            status == "unknown"
            for status in (
                row["availability"]["status"],
                row["installability"]["status"],
                row["security"]["status"],
            )
        ):
            incomplete = True
        if row["availability"]["status"] == "unknown":
            category = {"core": "core", "module": "modules", "theme": "themes"}[
                row["category"]
            ]
            categories[category] = "incomplete"
    if not available:
        categories = {
            key: "incomplete" if value != "not_selected" else value
            for key, value in categories.items()
        }
    summary = {
        "updates": sum(row["availability"]["status"] == "update" for row in rows),
        "blocked": sum(row["installability"]["status"] == "blocked" for row in rows),
        "advisories": sum(len(row["security"]["advisories"]) for row in rows),
        "unknown": sum(
            status == "unknown"
            for row in rows
            for status in (
                row["availability"]["status"],
                row["installability"]["status"],
                row["security"]["status"],
            )
        ),
        "not_checked": sum(
            status == "not_checked"
            for row in rows
            for status in (
                row["installability"]["status"],
                row["security"]["status"],
            )
        ),
        "advisories_complete": security_complete,
    }
    return {
        "schema_version": 1,
        "status": "incomplete" if incomplete else "complete",
        "context": context,
        "results": rows,
        "categories": categories,
        "summary": summary,
        "warnings": warnings,
    }

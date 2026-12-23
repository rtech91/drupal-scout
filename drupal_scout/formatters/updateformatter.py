"""Formatting for the Drupal package update report."""

import json
import re
from datetime import datetime

from rich import box
from rich.console import Group, RenderableType
from rich.table import Table
from rich.text import Text

from drupal_scout.updates import Advisory, UpdateReport


def format_json(report: UpdateReport) -> str:
    return json.dumps(report, ensure_ascii=False, indent=2)


def _format_advisory(advisory: Advisory) -> str:
    identifier = advisory["id"] or "Advisory"
    title = advisory["title"] or ""
    if advisory["id"]:
        title = title.removesuffix(f" - {advisory['id']}")
        if title == advisory["id"]:
            title = ""
    prefix, separator, remainder = title.partition(" - ")
    product = (
        "drupal core"
        if advisory["package"] == "drupal/core"
        else advisory["package"].rsplit("/", 1)[-1]
    )
    normalize = lambda value: re.sub(r"[^a-z0-9]", "", value.lower())
    if separator and normalize(prefix) == normalize(product):
        title = remainder
    severity = advisory["severity"]
    if severity and severity.lower() not in title.lower():
        title = f"{severity} - {title}" if title else severity
    parts = [identifier + (f": {title}" if title else "")]
    if advisory["url"]:
        parts.append(advisory["url"])
    return "    - " + " | ".join(parts)


def format_table(
    report: UpdateReport,
    *,
    check_installability: bool | None = None,
    check_security: bool | None = None,
    compact: bool = False,
    use_symbols: bool = False,
) -> Group:
    context = report["context"]
    if check_installability is None:
        check_installability = context["check_scenario"] is not None
    if check_security is None:
        check_security = any(
            row["security"]["status"] != "not_checked" for row in report["results"]
        )
    table = Table(
        title="Drupal Scout update report",
        box=box.ROUNDED,
        show_lines=True,
        padding=(0, 0) if compact else (0, 1),
    )
    for column in (
        "Package",
        "Type",
        "Dep." if compact else "Dependency",
        "Locked",
        "Available",
        "Update",
    ):
        table.add_column(column, overflow="fold" if compact else "ellipsis")
    if check_installability:
        table.add_column("Installability", overflow="fold")
    if check_security:
        table.add_column("Advisories", overflow="fold")
    visible_rows = [
        row
        for row in report["results"]
        if not (
            compact
            and row["availability"]["status"] == "up_to_date"
            and len(row["security"]["advisories"]) == 0
        )
    ]
    details: list[str] = []
    reasons: dict[str, dict[str, list[str]]] = {}
    for row in visible_rows:
        for key in ("availability", "installability", "security"):
            reason = row[key].get("reason")
            if reason and (
                not compact or key == "availability" or row[key]["status"] == "unknown"
            ):
                scopes = reasons.setdefault(reason, {})
                scopes.setdefault(row["name"], []).append(key)
    warning_reasons = {
        reason
        for reason in reasons
        if any(
            warning == reason or warning.endswith(f": {reason}")
            for warning in report["warnings"]
        )
    }
    for row in visible_rows:
        row_details: list[str] = []
        availability = row["availability"]
        installability = row["installability"]
        security = row["security"]
        values = [
            row["name"],
            row["category"],
            row["relationship"],
            row["locked_version"],
            (
                f"unknown (estimate {row['approximate_release']['version']}; "
                f"{row['approximate_release']['source']})"
                if "approximate_release" in row
                else availability["available_version"] or availability["status"]
            ),
            availability["update_kind"],
        ]
        if check_installability:
            status = {
                "installable": "✓" if use_symbols else "OK",
                "blocked": "✕" if use_symbols else "BLOCKED",
                "unknown": "?",
                "not_checked": "-",
            }.get(installability["status"], "?")
            values.append(status)
        if check_security:
            count = len(security["advisories"])
            values.append(
                f"? ({count} found)"
                if security["status"] == "unknown" and count
                else "?"
                if security["status"] in ("unknown", "not_checked")
                else str(count)
            )
        table.add_row(*values)
        for reason, scopes in reasons.items():
            if (
                reason not in warning_reasons
                and len(scopes) == 1
                and row["name"] in scopes
            ):
                row_details.append(
                    f"{row['name']} {', '.join(scopes[row['name']])}: {reason}"
                )
        advisory_groups: dict[str, list[Advisory]] = {}
        for advisory in [] if compact else security["advisories"]:
            affected = advisory["package"]
            advisory_groups.setdefault(affected, []).append(advisory)
        for affected, advisories in advisory_groups.items():
            locked = next(
                (
                    member["locked_version"]
                    for member in row["members"]
                    if member["name"] == affected
                ),
                row["locked_version"] if affected == row["name"] else "unknown",
            )
            group = (
                f"; core group {row['name']}"
                if row["category"] == "core" and affected != row["name"]
                else ""
            )
            row_details.append(
                f"  Known security advisories affecting locked version {locked} "
                f"({affected}{group}):"
            )
            row_details.extend(_format_advisory(advisory) for advisory in advisories)
        if row_details and not compact:
            details.append(f"{row['name']}:")
        details.extend(row_details)
    for reason, scopes in reasons.items():
        if reason in warning_reasons or len(scopes) < 2:
            continue
        affected = "; ".join(
            f"{name} ({', '.join(checks)})" for name, checks in scopes.items()
        )
        details.append(f"{affected}: {reason}")
    active_kinds = context.get("update_kinds")
    kind_label = (
        f"{'/'.join(active_kinds)} "
        if active_kinds and "all" not in active_kinds
        else ""
    )
    for category, status in report["categories"].items():
        if status == "complete" and not any(
            row["availability"]["status"] == "update"
            and (
                not active_kinds
                or "all" in active_kinds
                or row["availability"]["update_kind"] in active_kinds
            )
            and {"core": "core", "module": "modules", "theme": "themes"}[
                row["category"]
            ]
            == category
            for row in report["results"]
        ):
            details.append(f"{category}: no {kind_label}updates found")
    try:
        checked = (
            datetime.fromisoformat(context["checked_at"])
            .strftime("%Y-%m-%d %H:%M %z")
            .strip()
        )
    except ValueError:
        checked = context["checked_at"]
    header = Text(
        f"Project: {context['directory']} | Checked: {checked}\n"
        f"Runner: {context['runner']['selected']} "
        f"({context['runner']['status']}) | Scope: {context['scope']} | "
        f"Dev: {'included' if context['include_dev'] else 'excluded'}\n"
        f"Composer: {context['composer_version'] or 'unknown'} | "
        f"Lock freshness: {context['lock_freshness']}"
    )
    if report["status"] != "complete":
        details.append("Report: incomplete")
    if (visible_rows or not compact) and (check_installability or check_security):
        if check_installability:
            labels = (
                "✓ = installable; ✕ = blocked"
                if use_symbols
                else "OK = installable; BLOCKED = blocked"
            )
            details.append(f"{labels}; ? = unknown; - = no candidate or not checked.")
        if check_security:
            details.append("Advisories: 0 = none known; ? = incomplete or unknown.")
        if compact:
            details.append("Details: drupal-scout module-status <package>")
    details.extend(report["warnings"])
    renderables: list[RenderableType] = [header]
    if visible_rows or not compact:
        renderables.append(table)
    if details:
        renderables.append(Text("\n".join(details)))
    return Group(*renderables)

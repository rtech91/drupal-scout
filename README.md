# Drupal Scout

Search for Drupal module entries with transitive core version requirements to help to upgrade the Drupal Core.

## Installation

### Using uv (Recommended)

```bash
uv tool install drupal-scout
```

Or run directly without installing:

```bash
uvx drupal-scout --help
```

### Using pip

```bash
pip install drupal-scout
```

## Quick Start

Get a compatibility report for your current Drupal project:

```bash
drupal-scout
```

Scan a specific module for Drupal 11 compatibility:

```bash
drupal-scout --core 11.0.0 --modules drupal/webform
```

## Features

- **Asyncio Concurrency**: High-performance parallel module scanning using `asyncio` to speed up dependency analysis.
- **Rich TUI Integration**: Beautiful terminal output with structured tables and real-time progress bars powered by the `rich` library.
- **MCP Server Support**: Built-in [Model Context Protocol](https://modelcontextprotocol.io/) server for integration with AI IDEs (like Claude Desktop or Cursor).
- **Environment Diagnostics**: Quick self-diagnostic check of the environment and dependencies using the `info` command.
- **Multiple Output Formats**:
  - `table`: High-fidelity color-coded table for human readability.
  - `json`: Machine-readable raw data for automation scripts.
  - `suggest`: Generates a suggested `composer.json` with updated version requirements.

## Limitations

- **Python 3.11+**: The application requires Python 3.11 or higher.
- **Composer v2**: The application works with **Composer-based (Composer v2)** Drupal 8+ projects.

## Usage/Examples

```bash
drupal-scout [-h] [-v] [-d DIRECTORY] [-n] [-l LIMIT] [-f {table,json,suggest}] [-s] [-c CORE] [-m MODULES [MODULES ...]] {info,updates,module-status} ...
```

### Arguments

- `-h, --help`: Show help message and exit.
- `-v, --version`: Show program's version number and exit.
- `-d DIRECTORY, --directory DIRECTORY`: Directory of the Drupal installation (default: `.`).
- `-n, --no-lock`: Do not use the `composer.lock` file to determine installed versions.
- `-l LIMIT, --limit LIMIT`: Concurrency limit for async requests. Default is `10`.
- `-f {table,json,suggest}, --format {table,json,suggest}`: Output format (default: `table`).
- `-s, --save-dump`: Use with `--format suggest` to save the suggested `composer.json` to disk.
- `-c CORE, --core CORE`: Optional Drupal core version override (e.g., `10.0.0`).
- `-m MODULES [MODULES ...], --modules MODULES [MODULES ...]`: Scan only specific modules, skipping full project discovery.
- `--deep-scan[=MODE]`: Perform a read-only local deep scan for global or targeted scans. Optional mode: `all` (default, Git + Patches), `patches` (Composer patches only), or `git` (Git index + history only).


### Subcommands

- `info`: Show diagnostic information about the tool, `jq` availability, and the current Drupal environment.
- `updates`: Report locked Drupal core, module, and theme package updates:

```bash
drupal-scout updates
drupal-scout updates --core
drupal-scout updates --modules
drupal-scout updates --include install,security
drupal-scout updates --composer-runner ddev --format json
drupal-scout updates --composer-path /path/to/composer
drupal-scout module-status paragraphs
drupal-scout module-status 'drupal/para*' --include security
drupal-scout module-status drupal/core --composer-runner ddev
```

Both commands check availability only by default. Use `--include install` for
installability, `--include security` for advisories, or
`--include install,security` for both. Repeated `--include` options also work.
`install` runs a Composer dry run; it does not install packages. Candidate-specific
checks can take time. `OK`/`✓` means the tested
candidate resolved; `BLOCKED`/`✕` means a confirmed blocker; `?` means unknown.
In an interactive terminal, both commands show transient phase progress and a
completed/total candidate-check count. Completed checks may be blocked or
unknown. Progress is disabled for JSON, redirected streams, and MCP.
Advisory counts apply to locked versions; zero means no known advisories, not
proof of safety. Use `module-status <package-or-pattern>` for a fresh, focused
report with blocker explanations and advisories grouped by package. Short names
resolve under `drupal/`; quote `*` patterns to prevent shell expansion.
JSON retains full details.
MCP clients can use `get_update_details`. Its `include` array selects
`"install"` and/or `"security"`; omit it to retain both checks, or pass `[]`
for availability only.
`module-status` replaces `update-details`; `--full`, `--check-installability`,
and `--check-security` are no longer accepted by `updates`.

By default, the report excludes development-only dependencies. Add `--with-dev`
to include them. Auto selection uses DDEV for DDEV projects, or host Composer
otherwise; `--composer-runner host` or `ddev` overrides this. DDEV must already be
running. DDEV checks require a local Docker bind mount and GNU `timeout` in the
web container; they bypass DDEV command hooks and sync flushing. Composer 2.4+
is required for authoritative checks. If the selected runner cannot be used, the
command shows an incomplete inventory and exits nonzero; it never silently switches
environments or starts DDEV.

Press Ctrl+C to interrupt an active check. Local subprocesses are stopped and
the terminal is restored; on POSIX the exit status is 130. If a DDEV Composer
command was active, its container-side termination is not confirmed and it may
continue until its timeout. A second Ctrl+C can interrupt cleanup, and a file
read already running in a worker thread may need to finish before shutdown.

For a verified stopped DDEV project, Scout may query public Drupal.org metadata
for packages whose official source is unambiguous. These results are labeled
estimates, not Composer candidates, and do not establish installability or security.
The query discloses package names and your IP address to Drupal.org. Use
`--no-fallback-network` to disable these lookups; it does not disable Composer's
own network access. Private, custom, and ambiguous sources remain unknown.

Versions describe `composer.lock`, not necessarily the deployed or enabled site.
Installability is a dry-run result for a particular scenario, not a deployment
guarantee; security findings cover known advisories for locked packages and do
not prove safety. Manually installed extensions and Drupal's own support and
update status are not checked. Composer may contact configured repositories,
use caches, and execute plugins even during checks; use trusted projects only.

### MCP Server Usage

To run `drupal-scout` as an MCP server for AI coding assistants:

```bash
drupal-scout-mcp
```

Or with `uvx`:

```bash
uvx --from drupal-scout drupal-scout-mcp
```

#### Quick Configuration for Claude Desktop (`claude_desktop_config.json`)

```json
{
  "mcpServers": {
    "drupal-scout": {
      "command": "uvx",
      "args": ["--from", "drupal-scout", "drupal-scout-mcp"]
    }
  }
}
```

For complete setup guides across **Claude Desktop/Code**, **GitHub Copilot**, **Google Antigravity**, and **OpenAI Codex**, see the detailed [MCP Connection Guide](docs/mcp-connection-guide.md).


### Deep Scan & Audit Examples

Perform a complete deep scan across all project modules (global scan):

```bash
drupal-scout --deep-scan
```

Perform a Composer patch-only scan:

```bash
drupal-scout --deep-scan=patches
```

Perform a Git audit scan for targeted modules:

```bash
drupal-scout --directory /path/to/drupal --modules drupal/webform drupal/workbench --deep-scan=git
```

Perform a deep scan and output JSON:

```bash
drupal-scout --directory /path/to/drupal --deep-scan --format json
```




# cli-tools-kit

A small library for self-installing Python CLI/GUI tools on Linux and Windows desktops.
Provides:

- **`ToolInstaller`** — install/remove `.desktop` shortcuts or bash aliases
  for a Python script, including auto-sourcing `~/.tools_aliases` from
  `~/.bashrc`.
- **`CronInstaller`** — idempotent cron-line management with marker comments
  so each tool's entries can be installed/removed without disturbing others.
- **`advertise()`** — a one-line helper for the `--advertise` JSON probe
  convention that lets parent installers discover and configure your tools.
- **`skill_status()`** — detect whether a tool's installed Claude Code skill
  (`~/.claude/skills/<name>/`) is `absent`, `current`, or `stale` vs. its
  bundled version, so an installer can suggest updates (`skill_payload_hash`,
  `installed_skill_hash`, `read_installed_skill` alongside).
- **`gui_installer`** — a full, reusable tkinter GUI installer *engine*: it
  discovers every tool in a project tree that speaks `--advertise`, and offers
  batch install/remove, per-row skill toggles, themes, orphan cleanup, and an
  opt-in login update-check (`--enable-autostart-check`). A thin wrapper
  points it at its own tree via `gui_installer.run(root_dir=...,
  entry_script=...)`; everything else (discovery layout, repo-cache
  bootstrap, login-check policy, window/desktop identities) is configurable. See [§ GUI installer engine](#gui-installer-engine).

- **`sources`** — one installer offering tools from several repos. A TOML
  file lists them, the kit clones what is missing over HTTPS and hands the
  engine one discovery root per repo. See
  [§ Sources](#sources-installing-tools-from-several-repos).

See [`PROTOCOL.md`](PROTOCOL.md) for the full `--advertise` specification.

## Install

```bash
pip install cli-tools-kit
```

Or pin a range in `requirements.txt`:

```
cli-tools-kit>=1.0,<2
```

Pin a range, not an exact version. An installer adds the kit to each tool's
own `pip install -r requirements.txt`, and two exact pins of one package on
one pip command line (`==0.6.0` from the tool, `==0.6.3` from the installer)
can never resolve. Two overlapping ranges always do.

The git URL form still works if you need an unreleased commit:
`pip install git+https://github.com/Probst1nator/cli-tools-kit.git@v1.0.0`.

Requires Python ≥ 3.10 and `termcolor` (installed with the package). Linux
and Windows are tested in CI.

## Stability

From 1.0.0 the kit follows [Semantic Versioning](https://semver.org/). The
public surface is what `tests/test_public_api.py` pins: the names in
`cli_tools_kit.__all__`, `ToolInstaller`/`ToolMetadata`/`CronInstaller` and
their methods, `gui_installer.run()` and its keywords, `InstallHooks`,
`sources.run_installer()`, `tui_installer.SkillTarget`,
`testing.assert_advertises()`, the taxonomy
functions a tree's regroup script calls, the installer's command-line flags,
and the `--advertise` JSON in [`PROTOCOL.md`](PROTOCOL.md).

- Removing or renaming anything there is a major release.
- A name that is going away warns for at least one minor release first.
- The `--advertise` schema only gains optional fields; a parent installer
  ignores fields it does not know.
- Anything with a leading underscore, and every module-level name not listed
  above, can change in any release.

Changes are listed in [`CHANGELOG.md`](CHANGELOG.md).

## Minimal example

```python
#!/usr/bin/env python3
import sys
from cli_tools_kit import ToolMetadata, ToolInstaller, advertise

# MUST come before any heavy imports!
if "--advertise" in sys.argv:
    advertise(ToolMetadata(
        name="My Tool",
        desktop_file="my_tool.desktop",
        icon="utilities-terminal",
        desc="Does the thing",
        tags=["CLI"],
        alias="mytool",
    ))

import argparse

def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--install", action="store_true")
    parser.add_argument("--remove", action="store_true")
    args = parser.parse_args()

    installer = ToolInstaller(
        script_path=__file__,
        metadata=ToolMetadata(
            name="My Tool",
            desktop_file="my_tool.desktop",
            icon="utilities-terminal",
            desc="Does the thing",
            tags=["CLI"],
            alias="mytool",
        ),
    )
    if args.install:
        installer.install()
    elif args.remove:
        installer.remove()

if __name__ == "__main__":
    main()
```

After `python my_tool.py --install`, the `mytool` alias is available in new
shells (run `source ~/.bashrc` to pick it up immediately). On Windows the same
call writes a `mytool` shim instead — see [§ Windows](#windows).

## Windows

The kit runs on Windows as well as Linux. Every platform decision lives in
`cli_tools_kit/host.py`; the differences a user sees are these.

- A CLI tool has no bash alias. `--install` writes two launcher scripts into
  `%LOCALAPPDATA%\<slug>\bin`: `<alias>.cmd` for cmd.exe and PowerShell, and
  an extensionless `<alias>` shell script for Git Bash, which is the shell
  Claude Code uses. That directory is added to the user's PATH once, so open a
  new terminal after the first install.
- A tool tagged `Icon` gets a Start Menu shortcut (`.lnk`) instead of a
  `.desktop` file, and autostart copies that shortcut into the Startup folder.
  A `.lnk` can only show an `.ico`, so put one next to the tool's `.png` icon
  under the same name. With `desktop_shortcut` set, a copy goes on the Desktop
  too. Cron-scheduled autostart is not supported on Windows.
- The tkinter installer window works out of the box. The text screen
  (`--tui`) needs curses, which Python for Windows does not ship:
  `pip install windows-curses`.

## Cron entries

```python
from cli_tools_kit import CronInstaller

cron = CronInstaller("my-tool")   # unique marker for this tool's entries

cron.install([
    f"@reboot cd {SCRIPT_DIR} && python {SCRIPT} --daemon",
    f"0 6 * * * cd {SCRIPT_DIR} && python {SCRIPT} --daily",
])

# Later:
cron.remove()                     # strips only lines bearing this marker
```

Each managed line gets a trailing `# cli-tool-kit:<marker>` comment. The
marker keeps the old project spelling so cron lines installed before the
rename still match.
Re-installing the same lines is a no-op; other tools' cron entries are
untouched.

## Reusing the installer in your org

`cli_tools_kit.gui_installer` is a batteries-included tkinter installer that any
tool tree can reuse instead of forking. Point it at your tree and it discovers
every tool that answers `--advertise`, then installs or removes each one's
desktop entry, shell alias and Claude Code skill.

**Start here:**

```bash
cd /path/to/your/tools
python3 -m cli_tools_kit
```

That prints a brief you can paste into your coding agent (Claude Code or
similar); the agent interviews you for the handful of naming decisions and
writes the wrapper. `--interactive` answers the same questions on the command
line instead, and `--print-wrapper` just prints the skeleton. A complete
worked example — wrapper plus a tool — is in
[`examples/org-installer/`](examples/org-installer/).

### Identity: what your installer claims on a host

Several organisations' installers can share a machine, so yours needs a name of
its own. `InstallerIdentity` derives every per-host artifact from one slug:

```python
# my-org-tools/installer.py
import os
from cli_tools_kit import InstallerIdentity
from cli_tools_kit.gui_installer import run

HERE = os.path.dirname(os.path.abspath(__file__))

if __name__ == "__main__":
    run(
        identity=InstallerIdentity(slug="acme-tools", title="Acme Tools"),
        root_dir=HERE,
        entry_script=__file__,
    )
```

| Derived from `slug="acme-tools"` | Value |
|---|---|
| config + icon overrides | `~/.config/acme-tools/` |
| shell aliases | `~/.acme_tools_aliases` |
| icon cache | `~/.cache/acme-tools/` |
| the manager's own shortcut | `acme-tools-installer.desktop` |
| WM class | `acme_tools_installer` |
| login-check artifacts | `acme-tools-check.{desktop,log,json}` |
| `.desktop` marker | `Keywords=acme-tools;ai;tool;` |

That last one matters most: it is how the installer's orphan sweeper decides a
shortcut is *its* shortcut. With distinct markers, two organisations' installers
never delete each other's entries. Every derived name can be overridden with the
matching `InstallerIdentity` field (`config_dir`, `aliases_file`, `wm_class`, …).

**Passing no identity selects the historical first-party names**, so existing
installs are untouched by an upgrade. Running the engine bare — no identity, no
wrapper — stops and offers setup rather than claiming those names.

### `run()`

Keyword-only; every argument defaults to `None`, meaning "leave the default".

| Argument | Default | What it does |
|---|---|---|
| `identity` | `LEGACY_IDENTITY` | The names above. The one argument a third party should always pass. |
| `root_dir` | cwd | The tree to manage. Discovery, `.env` loading and the self-shortcut's `Path=` all anchor here. |
| `entry_script` | this module | The script the manager shortcut and the login-check autostart entry launch. Pass `__file__` so they re-enter your wrapper, not the bare engine. |
| `discoverer` | flat + `tools_*/` walk, or the wider walk once `discovery_roots` is set | `callable(root) -> [(entry_point_path, category), …]`. Pass your own for a differently shaped tree. |
| `prune` | `None` | Extra directory names the default wider walk never enters, on top of the built-in set. Ignored when you pass your own `discoverer`. |
| `discovery_roots` | `[root_dir]` | Scan these directories instead — for tools that live in a subdirectory or several. |
| `group_by` | `"capability"` | Which field bands the GUI rows: `"capability"` (the advertised word) or `"category"` (whatever your discoverer assigned). Anything else raises `ValueError`. |
| `pre_discovery` | `None` | `callable(refresh: bool)` run once before scanning, for side effects like cloning repos into a cache. Skipped on the `--check` path so a login hook never touches the network. |
| `check_reconcile_shortcuts` | `True` | Whether `--check` also reinstalls drifted shortcuts and removes orphaned ones (their tool's `main.py` is gone). Set `False` when your tools' `--install` has side effects unsafe for a login hook, making `--check` skill-only. |
| `skill_targets` | `[claude_target(), opencode_target()]` | Where the text screen can register a skill (`tui_installer.SkillTarget`); the user picks — see "The text screen" below. The window always uses the built-in Claude Code and opencode targets, each where the host has it. |
| `mcp_targets` | `[claude_code_target(), opencode_target()]` | The agent harnesses a tool's MCP server can be registered with (`mcp_servers.McpTarget`), in the window and on the text screen. See PROTOCOL.md § Optional `mcp_name`. |
| `hook_targets` | `[claude_code_target()]` | Where a tool's Claude Code hooks can be written (`claude_hooks.HookTarget`), in the window and on the text screen. See PROTOCOL.md § Optional `claude_hooks`. |
| `tui_preselect` | `None` | Initial ticks on the text screen: `None` ticks everything on a host with nothing installed yet and otherwise mirrors the host; `True`/`False` force one or the other. |
| `window_title` | identity's title | GUI window title. |
| `self_desktop_file`, `self_desktop_name`, `self_desktop_icon` | identity's | The manager's own shortcut. |
| `wm_class` | identity's | `StartupWMClass` for window-manager grouping. |
| `notify_app` | identity's | `notify-send` application label on the `--check` path. |
| `autostart_check_desktop_name`, `check_log_name`, `check_state_name` | identity's | Login-check artifact filenames. |
| `hooks` | `None` | `InstallHooks(install_tool=…, remove_tool=…, install_skill=…, uninstall_skill=…)`: replace how one tool is installed, for a wrapper that builds a venv per tool. A field left `None` keeps the kit's own. |
| `upgrade_repos` | `[]` | `(name, path)` of the tool repos an upgrade may pull. `sources.run_installer` fills it with the repos it cloned. See "Upgrades" below. |

The identity is applied first and these individual names override it, so you can
take the whole namespace from a slug and still change one thing.

`run()` owns its own `argparse` and consumes `sys.argv`: `--list`, `--search`,
`--json`, `--mcp`, `--check`, `--enable-autostart-check`, `--install`, `--update-all`, `--upgrade`, `--cleanup`,
`--tui`, `--gui`, and a screen when given none of them. A wrapper that needs its own
subcommands should skip `run()` and call the primitives (`discover_tools`,
`install_tool`, `remove_tool`, `cli_check`) after applying an identity with
`_apply_identity`.

### Startup time

`--startup-time [RUNS]` shows what the window's start spends its time on. The
installer starts itself RUNS times (default 1) as a new process with the same
command line. Each run does what a normal start does until the window is drawn,
including a pre-discovery hook that may clone a missing repo or refresh an
org listing, and then stops. The work scheduled after that (orphan warning, startup
auto-update, upgrade check) never runs. The table gives each phase for the
first run, which may read from a cold disk cache, and the median and range of
the other runs, in seconds from the moment the process started:

```text
$ python3 installer.py --startup-time 5
phase (seconds)                                    run 1   median      min-max  of runs 2-5
python start and wrapper, until the kit loads       0.09     0.15    0.14-0.17
kit imports (tkinter, Pillow) and wrapper setup     0.20     0.22    0.20-0.22
discovery                                           1.00     1.00    0.94-1.01
  --advertise probes                                1.00     1.00    0.94-1.01
Tk()                                                0.11     0.11    0.09-0.18
window                                              2.59     2.23    1.89-3.90
  rows and widgets                                  1.01     0.84    0.79-2.40
    icon lookup and load (36x, summed)              0.52     0.41    0.40-1.89
    other                                           0.49     0.43    0.39-0.50
  size and layout                                   1.34     1.21    0.91-1.30
first draw                                          0.30     0.30    0.28-0.35
total, start to first drawn window                  4.29     4.02    3.58-5.82
```

Below the table it lists how many `--advertise` probes ran, how many at a time,
and the five slowest. A wrapper's own discoverer, such as one that rebuilds a
groups file, counts under "discoverer". On the text screen the measurement ends
before curses starts.

### Upgrades

When the window or the text screen opens, the installer checks in the
background whether anything it runs is out of date:

- the installer's own checkout (the git repo `entry_script` is in) is behind
  its upstream;
- a tool repo in `upgrade_repos` is behind its upstream;
- pip would install a newer cli-tools-kit within the installer's pin. The pin is
  the `requirements.txt` next to `entry_script` when it names the kit, else
  anything below the next major version.

If something is, a strip above the table lists it with an Upgrade button (on
the text screen, a log line and the `u` key). The confirmation, the update
badge's tooltip, the text screen and `--upgrade` also list the titles of the
commits each upgrade brings, newest first: for a repo the commits it is behind,
for the kit the commits between the installed release and the new one. Upgrade pulls the repos with `git
pull --ff-only`, runs `pip install --upgrade` for the kit, reinstalls the
installed tools of each pulled repo, and starts the installer again with its
original command line so the new code is loaded. `--upgrade` does the same
from a script, checking at once and without the restart.

The network is used at most once a day: one `git fetch` per repo, one `pip
install --dry-run` and, when a newer kit is found, one GitHub request for its
commit titles, cached under the identity's cache directory. The
comparison with what is on disk runs on every start, so a repo pulled by hand
stops showing at once. Git never asks for a password here; a private repo
without stored credentials is skipped. The kit is left alone when it runs from
a development checkout or outside a virtual environment. `--check` never runs
any of this, so the login check stays network-free.

### The text screen

Without a display (`DISPLAY`/`WAYLAND_DISPLAY` unset: SSH, WSL, a server) or
without `python3-tk`, `run()` opens a curses screen instead of the tkinter
window; `--tui` and `--gui` force either. Same rows, same Apply: `Space` ticks
Install, `s` ticks Skill, `m` ticks MCP, `h` ticks Hook, `a`/`n` tick all or none, `Enter`
applies, `u` upgrades when an upgrade is offered, `q` quits.
On a host where none of the tools is installed yet every row starts ticked.

A skill can go to more than one place. The built-in targets are Claude Code
(`~/.claude/skills/<name>/`, through the tool's `--install-skill`) and opencode;
a wrapper replaces the list with `skill_targets`. MCP servers have their own
target line (`mcp_targets`). The screen lists the targets the host has, ticks
the first of each kind, and lets the user tick which ones Apply writes to
(keys `1`..`9`, skill targets first). For MCP servers the ticked targets are
where a newly ticked server goes. As in the window, an outdated command is
replaced and an unticked server removed on every harness that has it. A
wrapper's own skill target looks like this:

```python
from cli_tools_kit.tui_installer import SkillTarget, claude_target

session = SkillTarget(
    key="session", label="Session plugin",
    installed=lambda tool: ...,          # bool
    install=lambda tool: (True, "..."),  # (ok, output)
    uninstall=lambda tool: (True, ""),
)
run(identity=IDENTITY, root_dir=HERE, entry_script=__file__,
    skill_targets=[claude_target(), session])
```

Without any screen, `--apply NAMES` installs the named tools (aliases, or
`all`) and their skills, `--skill-target KEYS` says where the skills go
(`claude`, a wrapper's own keys, or `none`). This is what a coding agent runs
when it sets a machine up from a pasted prompt:

```bash
./installer.py --apply plot-kit,csv-tools --skill-target claude,session
```

`--mcp-target KEYS` (`claude`, `opencode`) also registers the named tools' MCP
servers, and touches no other harness; without it `--apply` registers none.
`--hook-target claude` does the same for the tools' Claude Code hooks.

`--list` prints every row with its install state. A tool with a skill also
shows which skill targets have it, by the keys `--skill-target` takes, or "not
installed"; a tool with an MCP server shows the harnesses it is registered with,
and a tool with hooks the harnesses that have them.

`--search WORDS` finds tools by task or name. For each hit it prints what the
tool does, where it is installed, and the commands that run and install it:

```bash
./installer.py --search plot a csv file
```

`--json` prints the same as one JSON object. Without words, or when nothing
matches, the answer lists every tool in one line each. A search clones and
installs nothing and makes no network call, so a tool of a listed repo you have
not installed from is found by its listing only, and "unknown" stands where only
the network could say whether something is installed.

#### Tool search for coding agents

`--mcp` serves the same search as an MCP server on stdin and stdout, with one
read-only tool, `search_tools`. It runs no tool command and installs nothing:
the agent gets the commands and runs them with its own shell, under its own
permissions. Like every start of the installer, a search asks the tools on disk
for their `--advertise` record. The server is off until you register it, for
example:

```bash
claude mcp add --scope user acme-tools -- python3 /abs/path/installer.py --mcp
```

Register it through the path of an `installer.py`, not with `python3 -m`: `-m`
also loads modules from the folder the client starts it in.

A tool can also offer it as its MCP server with `mcp_name` and `mcp_command`
(see PROTOCOL.md). With a sources file, the root has to be known: it is either
stored in `installer.local.toml` or given with `--root DIR` in the command. A
wrapper that calls `run()` itself has to pass `root_dir` or `discovery_roots`.
Names and descriptions in an answer are the tool authors' text, not checked by
the installer. A skill's description is searched only if a SKILL.md lies next to
the tool's script or the skill is installed, so a tool's `desc` should name its
tasks. On Windows the printed commands work in cmd.exe and Git Bash for paths
that start with a drive letter and hold no `$` or backtick; network paths and
those characters do not survive there. PowerShell needs `& ` in front.

The screen calls the engine's `install_tool` / `remove_tool` / skill functions
by name at run time, so a wrapper that replaced them (to run each tool in its
own venv, say) is honoured there too.

### Discovering your tools

With one `root_dir`, the default discoverer accepts two layouts, and a tree may
mix them:

- **flat** — `<root>/<tool>/main.py` (plus `requirements.txt`). Category empty,
  so rows band by each tool's advertised `capability`.
- **nested** — `<root>/tools_<category>/<tool>/main.py`, where the folder
  supplies the category label.

Directories starting with `_` or `.` are skipped.

With `discovery_roots` — several repos, each shaped as its authors liked — the
default is a wider walk of every root. A directory is a tool when it holds
`requirements.txt` next to `main.py` or `<dirname>.py` with dashes written as
underscores, which is how a one-tool repo names its script (`plot-kit` ships
`plot_kit.py`). The root itself counts, so such a repo is one tool. The walk
goes four levels deep at most and never enters `.venv`, `venv`, `.git`,
`node_modules`, `__pycache__`, `out`, `cache`, `build`, `dist`, `archive`, a
name starting with `vendor`, or a dot directory. Pass `prune=[...]` to add more
names to that list. The category is the tool's parent directory name, empty when
the parent is the root, and the root's own name when the tool is the root.

Anything else: pass a `discoverer`. If an expected tool does not appear, its `--advertise` is the
thing to fix — it must print JSON and exit *before* any heavy import, or it
trips the 5-second probe timeout. See [`PROTOCOL.md`](PROTOCOL.md).

### Grouping rows by meaning

`group_by="capability"` bands rows by the one word each tool advertises. Once a
tree outgrows that, `cli_tools_kit.taxonomy` reads what the tree already
documents about itself and produces a small set of named categories:

```python
from cli_tools_kit.taxonomy import ensure_groups

def discover(root):
    groups = ensure_groups(root)          # {tool_name: band label}
    return [(entry, groups.get(name, "")) for entry, name in my_walk(root)]
```

It fingerprints every `CLAUDE.md`/`README.md` in the tree and rebuilds only when
one changed (content hashes, not mtimes — a sync checkout restamps mtimes).
Three tiers, tried in order so it degrades rather than failing: an LLM naming
and filling the categories (Gemini via `GEMINI_API_KEY`, else a local LM Studio
/ Ollama server), else the advertised capability words banded into a fixed six,
else embedding + k-means. Nothing configured means tier two, which is instant
and needs no network.

### The GUI extra

Icon thumbnails need Pillow:

```bash
pip install "cli-tools-kit[gui]>=1.0,<2"
```

Installing the package also exposes a `cli-tool-installer` console script.

## Sources: installing tools from several repos

An organisation's tools rarely sit in one checkout. `cli_tools_kit.sources` reads
a list of repos from a TOML file, puts each one on disk, and hands the engine one
discovery root per repo. The installer that consumes it is a few lines long.

`installer.toml` is tracked and shared by everyone:

```toml
[[source]]
name = "acme/tools"
path = "."                                    # relative to this file

[[source]]
name = "acme/lab"
url = "https://github.com/acme/lab-tools"     # cloned into <root>/acme/lab

[[source]]
name = "plot-kit"
url = "https://github.com/acme/plot-kit"
```

An entry may name a GitHub organisation instead of one repo. The installer lists
the org's repos, keeps the ones carrying a topic, and turns each into an ordinary
source, so a new tool in the org appears without anyone editing this file:

```toml
[[source]]
org     = "acme"
topic   = "cli-tool-kit"                  # the default when omitted
exclude = ["acme-installer"]              # repo names to skip
include = ["plot-kit"]                    # allowlist; wins over exclude
```

The topic decides what is offered. A listed repo is not cloned and its code is
not run when the installer starts, on `--list`, `--search`, `--mcp`, `--check`
or in the window.
Until you install from it, it is a row marked "available", built from the
listing's own name, description and topics. It is cloned, probed with
`--advertise` and installed only when you pick that row (window or text screen)
or name it with `--apply NAME`; `--apply all` and Select All leave it out. The
choice is remembered, so the repo's tools show up from then on. A repo that is
picked and holds no tool is dropped like any other directory. `org` cannot be
combined with `url` or `path`, and an explicit `[[source]]` with the same `name`
as a listed repo wins, so one tool can be pinned to a fork or a local checkout
while the rest of the org follows the listing. Archived repos are left out.
`include` is an allowlist and overrides `exclude`; the topic is required either
way. A `path` in `installer.local.toml` pins a listed repo by its name just as it
pins a tracked source, so a checkout already on the machine is used instead of
being cloned. The pin only says where the repo lives: the repo is still an available row until
you install from it.

The listing is one `GET` to `api.github.com`, cached for a day under the
identity's cache directory, and `--refresh` fetches again. With the GitHub CLI
logged in, its token is used and the org's private repos are listed too; without
it the public listing is used and nothing is required. When the listing fails the
cached one is used however old it is, and with no cache at all the directories
already under the root are used — both say so in one line. `--check` never
fetches: it reads the cache, or the root. It only looks at repos the user has
installed from, that is repos that an installed shortcut or alias of this
installer runs a script of, so it never runs `--advertise` or `--install-skill`
of a clone nobody installed from, and without a cache it does not take every
directory under the root.

`installer.local.toml` next to it is optional and belongs to one machine, so keep
it out of git. It sets the root and replaces a `path` for a source matched by
`name`:

```toml
root = "/home/me/checkouts"

[[source]]
name = "acme/lab"
path = "/home/me/checkouts/lab-tools"
```

A `path` from the local file is used in one of two cases. First, it points to a
directory directly under the root and you have installed from that directory.
The kit checks the directory's own name, not the source's `name`. "Installed
from" means one of two things: an installed shortcut or alias of this installer
runs a script from that directory, or the directory is a repo you picked from an
org listing (the installer records the pick). Second, the source has a `url`
and the directory is a git checkout whose `remote.origin.url` is that `url` and
whose `.git/config` passes the kit's allow list. That directory can lie anywhere.
Any other pin is ignored: the kit logs one line and uses the tracked `path`,
else `<root>/<name>`. The local file can sync between machines, so the kit does
not take a path from it on faith. In the example, the pin takes effect when
`/home/me/checkouts/lab-tools` is a clone of the source's `url`. For a listed
repo, a pin outside the root is ignored in every case.

A source resolves in this order: the path from the local file, if the rule above
lets it through, then the `path` from the tracked file, then an existing
`<root>/<name>`, then a clone of `url` into `<root>/<name>`.

The root is `--root DIR` if given, else the local file's `root`, else the answer
to a question. The GUI asks in a small dialog before discovery, the text screen
asks in one line on stdin, and both suggest `<current directory>/<name>` as an
absolute path — `<name>` is `run_installer`'s `default_root_name`, `tools` by
default. The answer is written into `installer.local.toml` as its `root`, above
any `[[source]]` tables already there, so the question is asked once per
machine; a `root` that file already has is left alone. The directory is created
if it does not exist, and cancelling the dialog installs nothing.

A headless run never asks: `--list`, `--search`, `--apply`, `--check`, or a text
screen with no terminal take the suggestion and print `root: /abs/path (pass
--root to change)`; `--search` prints it on stderr. `--search` creates no
directory. `--mcp` takes no suggestion and exits with status 2 when no root is
known.

Cloning is deliberately narrow. Only `https://` URLs are cloned, `ext::` and
`file://` transports and any hook are switched off for the git call, the clone is
full rather than shallow (a tool that stamps its output with its commit needs the
history), and nothing is cloned into a root that does not exist or cannot be
written to. A clone that fails prints one line and that source is dropped, so a
colleague without access to a private repo still gets everybody else's tools.
`--refresh` and the upgrade (see "Upgrades") bring the clones up to date with
`git pull --ff-only`; a checkout given by `path` is never pulled. Cloning happens in the engine's `pre_discovery`
hook, which `--check` skips, so the login check stays network-free.

An `org` entry is the only thing in this module that reaches anything but git,
it is opt-in per entry, and nothing is fetched when no such entry exists.

An `installer.toml` inside a cloned repo is ignored: only the installer's own
file says which repos are cloned and from where. A source `name` that is
absolute or has a `..` segment is refused, so a clone never lands outside the
root. Duplicates are dropped.

The consumer:

```python
#!/usr/bin/env python3
import os
from cli_tools_kit import InstallerIdentity
from cli_tools_kit.sources import run_installer

HERE = os.path.dirname(os.path.abspath(__file__))
run_installer(os.path.join(HERE, "installer.toml"),
              identity=InstallerIdentity(slug="acme-tools", title="Acme Tools"),
              default_root_name="acme-tools",
              entry_script=__file__)
```

`run_installer` takes `--root DIR` for itself and leaves every other flag to the
engine, so `--list`, `--search`, `--mcp`, `--apply`, `--skill-target`, `--check`,
`--refresh`, `--tui` and `--gui` work as they do without sources. Every keyword besides `config_path`,
`argv` and `default_root_name` goes to `run()`; `discovery_roots` and
`pre_discovery` are the function's own to set and passing either raises
`TypeError`.

Without a wrapper, the same thing from the command line:

```bash
python3 -m cli_tools_kit install path/to/installer.toml --list
```

That surface uses the default installer identity, so an organisation that wants
its own namespace on the host writes the wrapper above and runs that.

The two loaders are usable on their own:

```python
from cli_tools_kit.sources import load_sources, resolve_sources

sources = load_sources("installer.toml")            # [Source(name, url, path), …]
roots = resolve_sources(sources, root="~/acme-tools", refresh=False)
```

`resolve_sources` returns one `Path` per repo it could resolve and logs a line
per repo it could not (`log=` takes any callable, `print` by default). Pass
`clone=False` to resolve from the filesystem alone and never reach the network.
Reading the TOML needs Python 3.11 or the `tomli` package, which is a dependency
on 3.10.

## Testing a tool's `--advertise`

A tool that breaks the protocol is skipped by the parent installer and simply
disappears from the list. Put this in the tool's own tests to catch that:

```python
from cli_tools_kit.testing import assert_advertises

def test_advertise():
    assert_advertises("main.py")
```

It runs the probe the way a parent does (5 s limit, only JSON on stdout) and
fails with every problem it finds.

## Showing that a tool works with the kit

Put the badge and one line directly under the README's title, so the first
screen of the repo says it:

```markdown
[![cli-tools-kit compatible](https://raw.githubusercontent.com/Probst1nator/cli-tools-kit/main/assets/badge.svg)](https://github.com/Probst1nator/cli-tools-kit)

Installs with [cli-tools-kit](https://github.com/Probst1nator/cli-tools-kit):
`<command> --install` adds the command, and any installer built on the kit lists it.
```

The badge is an SVG in this repo, so showing it calls no third-party service.
Three more things make the claim hold:

- The GitHub topic `cli-tool-kit` on the repo: an org installer offers every
  public repo of its org that carries it (see § Sources).
- `assert_advertises` in the tool's own tests (above), so a broken probe fails
  the tool's tests instead of silently dropping it from every installer.
- `assert_repo_named_after_tool` in the same tests, so the repo keeps its
  tool's name:

  ```python
  from cli_tools_kit.testing import assert_repo_named_after_tool

  def test_the_repo_is_named_after_the_tool():
      assert_repo_named_after_tool("main.py")
  ```

  An installer lists a repo that is not cloned yet under the repo's name, and
  an installed tool under the tool's names, so `--apply <name>` and the window
  mean one tool only when the two agree. The check fails when no name the tool
  advertises (alias, name, skill, `.desktop` stem, MCP server, plugin) is the
  repo's name, and when a fresh clone, which lands in a folder named after the
  repo, would not be found because the script is neither `main.py` nor
  `<repo>.py`. The repo's name is `GITHUB_REPOSITORY` in CI, else the `origin`
  URL: after a rename on GitHub, a clone fails it until
  `git remote set-url origin <new URL>`. A repo of several tools has no one
  name to match and passes.

## Tests

```bash
pip install -e ".[dev,gui]"
ruff check .
pytest                # xvfb-run -a pytest on a host without a display
```

CI runs the same on Linux and Windows for Python 3.10 to 3.13, plus an
install from the built wheel. The GUI smoke test skips where tkinter or a
display is missing.

## License

MIT — see [`LICENSE`](LICENSE).

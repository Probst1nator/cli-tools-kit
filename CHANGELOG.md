# Changelog

All notable changes to cli-tools-kit. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/). From 1.0.0 on the
project follows [Semantic Versioning](https://semver.org/); see README §
Stability for what counts as the public surface.

## [Unreleased]

## [1.11.0] - 2026-12-22

### Added
- `--search WORDS` finds tools by task or name and prints, for each hit, where
  it is installed and the commands that run and install it. `--json` prints the
  same as JSON; without words it lists every tool in one line each. It clones
  nothing and makes no network call.
- `--mcp` serves that search to coding agents as an MCP server on stdin and
  stdout, with one read-only tool, `search_tools`. It installs nothing and is
  off until you register it. See README § Tool search for coding agents.

### Changed
- `--mcp` is no longer accepted as a short form of `--mcp-target`.

### Fixed
- An `--advertise` record with a `name`, `alias`, `desktop_file` or
  `skill_name` that is not a string, or that holds a control character or a
  lone surrogate, no longer breaks listing or searching; the field counts as
  not advertised.

## [1.10.1] - 2026-12-20

### Fixed
- Windows: a failed Start Menu shortcut write is tried once more, and counts
  only when the `.lnk` exists. A cold PowerShell start sometimes left a GUI
  tool without its shortcut while the install reported success.

1.10.0 was tagged but not published, because its release run hit this bug.

## [1.10.0] - 2026-12-20

### Added
- `replaces` in the `--advertise` record: the names a tool was installed under
  before (alias, `.desktop` stem, skill name). Installing the record retires what
  the installer made under them: the alias and the shortcut go, an autostart
  entry moves to the new name with its conditions, and the skill targets remove
  their old copy. A tool installed under a former name counts as installed and
  in need of an update, so the window, `--update-all` and (where shortcuts are
  reconciled at login) `--check` finish the move. Removing the tool removes the
  old names too. See PROTOCOL.md § Renaming a tool.
- `SkillTarget.retire(tool, old_name)`: optional. A wrapper's skill target sets
  it to take part in renames. `ToolMetadata.replaces` emits the field.
- `testing.validate_advertise` checks `replaces`: a list of single names.
- `testing.assert_repo_named_after_tool` (and `repo_name_errors`, `repo_name`):
  fails a tool's tests when its repo is not named after the tool, or when a
  fresh clone would not be found because the script is neither `main.py` nor
  `<repo>.py`. README § Showing that a tool works with the kit.

### Fixed
- A renamed tool no longer leaves its old alias, shortcut, autostart entry and
  skill behind, and its new `.desktop` name is no longer offered as a new,
  uninstalled tool.

## [1.9.0] - 2026-12-18

### Added

- Claude Code hooks as a fourth per-tool column, next to Skill, MCP and plugin.
  A tool advertises `claude_hooks` (event, optional matcher, argv, optional
  timeout); the window and the text screen show a Hook box with the commands,
  and Apply writes them into the `hooks` of `~/.claude/settings.json`: only
  that key, through a temp file and a rename, with a one-time
  `settings.json.cli-tools-kit.bak`. A register in the installer's config
  directory records which entries the kit wrote, so hand-written hooks are
  never removed. New module `claude_hooks` (`HookTarget`, `HookSpec`),
  `ToolMetadata.claude_hooks`, `ToolEntry.claude_hooks`, `run(hook_targets=)`,
  `--hook-target` for `--apply`, and checks in `testing.validate_advertise`.

## [1.8.0] - 2026-12-16

1.7.2 got a changelog section but was never tagged or uploaded to PyPI. Its changes
reach PyPI with this release.

### Added
- The tool list can be sorted by column. In the window a click on a column
  header sorts by it, a second click reverses the order and a third goes back to
  the grouped view. On the text screen `o` steps through the columns and `O`
  reverses the order. Rows with the same value keep A to Z by tool name.

### Fixed
- The text screen and `--apply NAME --mcp-target ...` now say why an MCP server
  was left alone when it is not one the installer registered, with the same
  message the window logs. They used to print "Nothing to do" without a reason.
- The window no longer logs "left as it is" on every Apply for such a server
  when its box was already ticked. The line appears only when the box changed.
- A listed repo is forgotten after the last skill or MCP server of its tools is
  removed, not only after a shortcut or alias. Window, text screen and `--apply`.
- A failed second install of a listed repo picked earlier in the same session no
  longer drops the record of the first, successful pick.
- Removal goes through `install.remove_row`, which refuses a listed-repo
  placeholder row before it can reach a wrapper's own `remove_tool`.
- The text screen no longer marks an opencode skill copy as outdated for a tool
  that shares its skill name with another and cannot take the old mark over.
- An opencode skill copy that an older version made can be updated and removed
  again after its tool changed. The older version kept the mark under the skill
  name alone, and the current one takes it over only for an unchanged tool, so
  every changed tool got "was not installed by this installer". The mark is now
  also taken over when no other discovered tool has that skill name, and the
  stale check reads it. Where several tools share the name, the message says so
  and names the folder to delete by hand.
- The orphan sweep counts a shortcut as orphaned only when the script its
  `Exec=` line names is missing. It used to look for `main.py` or `<dirname>.py`
  in `Path=`, so a working tool that runs another script name lost its
  shortcut on every login `--check` and `--update-all`. It also claims a
  shortcut only when the installer's marker is a whole `Keywords=` entry, not a
  substring.
- A listed repo that `installer.local.toml` pins to a directory outside the
  root no longer vanishes after you install from it. Such a pin is ignored with
  a message (a pin counts only for a directory directly under the root), and
  the repo keeps its row. A pin to a directory that does not exist is ignored
  with its own message, for a listed repo and for an explicit source.
- An opencode skill that this installer did not make is no longer shown as
  "(update available)", and Apply no longer logs an error for it every time.
- Sorting the window by the MCP column no longer fails for a tool without a
  checkbox in that column.
- The message for an MCP server that the installer left alone says why. It no
  longer claims a different command when the command is the same.
- Forgetting a pick that installed nothing also removes its directory from the
  directories the installer scans in that session.
- An opencode skill that this installer did not make is not shown as stale
  even when a Claude Code skill of the same name exists and differs.
- Picking a listed repo no longer installs its Claude Code plugin rows. They
  show up after the restart and are installed when you pick them.
- Ticking MCP for a server that has the tool's command but was not registered by
  this installer now logs that it was left as it is, instead of doing nothing.
- A listed repo whose pin points outside the root no longer takes the pin's
  folder name for pruning and forgetting its record.
- A ticked MCP box for a server the installer did not register says "left as it is"
  once, not on every later Apply (window and text screen).
- A listed repo pinned to a directory directly under the root is now judged by that
  directory when the available list, the install state and the pick check are made.
- When the pin rule ignores a local pin for a source in `installer.toml`, the source
  keeps the `path` given there instead of falling back to `<root>/<name>` or a
  fresh clone.
- After a failed pick, a pinned repo that was not picked no longer shows as installed.
- A harness config that cannot be read counts as "server still registered" when the
  installer decides whether to forget a listed repo after a removal.
- A repo from the org listing or from the fallback to the directories under the root is
  no longer offered when its directory holds a source from `installer.toml` (`org/` for
  `org/lab`, with or without a `path`), so the tools of its other subdirectories are
  not probed. This also holds for a listed repo whose pin in `installer.local.toml` is
  dropped. A pin there does not count as holding a source, since it may be dropped later.
- A pin to a deleted directory under the root falls back to the `path` from
  `installer.toml` even when you installed from that directory before.

### Docs
- README § Sources states when a `path` in `installer.local.toml` is used.

### Security
- Trusting a repo in a subfolder (`org/lab`) no longer trusts its siblings
  (`org/other`). The installer used to remember only the first folder name, so
  a directory planted next to it skipped the checks for an existing checkout.
- Installing from a source in a subfolder (`org/lab`) no longer trusts the folder
  above it (`org`), so that folder is not probed as a repo of its own.
  An older record with the first folder name still works for a top-level repo.
- A repo from an org listing is no longer cloned and run when the installer
  starts. Every start (`--list`, `--check`, the window) used to clone every
  topic-tagged repo of the org and run its `main.py --advertise`, so anyone who
  could add a repo or topic in the org (or take over a renamed org) ran code on
  every user's machine. Now such a repo is an "available" row built from the
  listing (name, description, topics). It is cloned, probed and installed only
  when the user picks it: the window, the text screen, or `--apply NAME`.
  `--apply all`, Select All and the first-run preselect leave it out. The pick
  is remembered in `installed-repos.json` (config directory) and by the
  shortcuts and aliases it leaves. Repos already installed from keep working.
  New: `ToolEntry.source_repo`, `run(repos=...)`, `state.REPOS`.
- The login `--check` (`sources.run_installer`) only looks at repos the user
  has installed from: a repo counts when an installed shortcut or alias of the
  installer runs a script under it. It no longer runs `--advertise` and
  `--install-skill` for a clone nobody installed from (after a pull or a
  Syncthing sync, every changed tool was probed at login), and with no listing
  cache it no longer takes every directory under the root as the org's repos.
  A wrapper that sets `discovery_roots` itself is not covered.
- MCP servers are replaced or removed only when the command in the harness is
  the one this kit registered (recorded in `mcp-registered.json` in the
  installer's config directory). A server
  of the same name that the user registered used to be replaced on install and
  deleted on untick. `--uninstall-all` also removed servers of tools that were
  not installed; it now covers installed tools only. The MCP box no longer
  ticks for a foreign server of the same name.
- `ROOT_DIR/.env` is read into `state.ENV_FILE_VALUES` and no longer exported
  into `os.environ`. Every tool the installer starts (`--advertise`,
  `--install`, `--install-skill`, including repos it cloned) inherited every
  variable in that file. The installer itself needs none of them. The taxonomy
  scripts still load their own `.env` for the Gemini key; they do not start
  tools.
- The opencode skill target rejects a `skill_name` that is empty, `.`, `..`,
  absolute or holds a path separator, before it copies or deletes anything.
  `..` used to delete the whole opencode config directory. It also leaves a
  same-named skill alone when this installer did not copy it (the opencode
  skill marks file has no entry), so a skill the user wrote by hand is neither
  replaced on install nor removed on uninstall.
- The alias writer quotes `sys.executable`, the script and every argument with
  `shlex.quote`. An argument such as `a b;echo x` used to become a second
  command when the alias ran. The reader now parses the line as a shell word,
  so a `'`, space or `;` in a path survives every save (each save used to add a
  layer of `'"'"'` until the alias pointed at a path that did not exist, and
  the orphan sweep deleted it). Alias commands are compared word by word, in
  the engine, `needs_update` and the orphan sweep. Lines written by older
  versions still read.
- An `installer.toml` inside a cloned repo is no longer read. It could name any
  https URL on any host and skip the org's topic, include and exclude checks,
  and a `name` like `../../x` put the clone outside the root. Only the
  installer's own file counts now, and a source name that is absolute or has a
  `..` segment is refused.
- git runs with `core.fsmonitor=false` next to the hook and transport limits, so
  a `.git/config` written by another machine cannot run a command on a pull.
- A checkout is read before any fetch or pull (`--refresh`, the upgrade check, the
  upgrade itself, also the installer's own checkout). Its `.git/config` may hold
  only the plain keys a clone writes (`core.repositoryformatversion`,
  `core.filemode`, `core.bare=false`, `core.logallrefupdates`, `core.ignorecase`,
  `core.precomposeunicode`, `core.symlinks`, `extensions.objectformat`,
  `remote.origin.url`, `remote.origin.fetch`, `branch.*.remote=origin`,
  `branch.*.merge`, `user.name`, `user.email`) and `remote.origin.url` must be
  an https URL. Other keys (`filter.*`, `core.sshCommand`, `core.gitProxy`,
  `credential.*`, `include.*`, `url.*.insteadOf` and the like) can make git run
  a command, so the checkout is refused with a message and not fetched. A clone
  that you gave such a setting by hand is now refused at `--refresh`; remove the
  key, or update that checkout yourself. git also runs with `--no-pager`, only
  https as a transport, `gc.auto=0`, `maintenance.auto=false`, no submodule
  recursion, and never asks for a password (`GIT_TERMINAL_PROMPT=0`, empty
  `GIT_ASKPASS` and `SSH_ASKPASS`, `SSH_ASKPASS_REQUIRE=never`). Your own
  credential helper still applies.
- Every git call on a checkout names the repository that was checked
  (`--git-dir=<path>/.git --work-tree=<path>`) and git runs with
  `safe.bareRepository=explicit`. Before, git found its own repository: a `.git`
  that was not a repository sent it to a parent repository's config, and a bare
  repository at the checkout's top was used instead of `<path>/.git`. Each could
  run a command from a config nobody had checked.
- A `path` pin in `installer.local.toml` only says where a repo lives. It never
  makes the repo trusted: a pinned directory counts as installed from only when
  it sits directly under the root and its own name is one the user installed
  from. The source's name does not count, so a pin to a planted directory under
  a trusted name no longer makes it ready. For an explicit `[[source]]` with a
  `url` a pin also counts when the directory passes the checkout check below
  (its remote is the source's `url`, its config is on the allow list), wherever
  it lies, so a checkout already on the machine is used instead of being cloned.
  Any other pin is dropped with a line on stderr, and the source uses its
  tracked `path`, else `<root>/<name>`. A wrapper can mark a local directory it offers with
  `Source(listed=True)` to get the same treatment. New: `Source.pinned`.
- A directory that already sits at `<root>/<name>` (or at the pin) for an explicit
  `[[source]]` with a `url` is used only when the user has installed from that
  source, or its `.git/config` passes the check above and its `remote.origin.url`
  is the source's URL. Otherwise it is not probed and one line goes to stderr.
  Sources already installed from keep working; a source with no `url` is used as
  before. `sources.resolve_sources` takes a `trusted` argument for this and
  `split_available` a `log` argument.
- A listed repo that was picked in the current session stays a placeholder row
  until the next start. Unticking it and applying no longer runs
  `<root>/<name>/main.py --remove` (a guessed path); it says nothing was
  removed and that a restart shows the repo's tools.
- Picking a listed repo whose directory already exists uses it only when its
  `remote.origin.url` is the listing's clone URL (and its config passes the check
  above). Otherwise the pick is refused and names the directory.
- The `install_available` step no longer depends on how a wrapper hooks
  `install_tool`. The window, the text screen, `--apply` and the upgrade call
  `install.install_row`, which sends a listed row to `install_available` first.
  A wrapper that assigns `install_tool` directly can no longer run a script of
  a repo that is not cloned yet.
- Alias names must match `^[A-Za-z0-9_][A-Za-z0-9_.:+-]*$` and an alias argument
  may not contain a newline, carriage return or NUL. Both the writer and the
  reader enforce it: a line whose name fails is skipped.
- A recorded MCP server is one the kit installed itself. A server with the same
  command that the kit did not register is no longer adopted when the tool
  advertises that command. Upgrade note: a server registered by an older kit
  version has no record, so it now counts as foreign. The kit leaves it alone
  and does not tick its box. To manage it again, remove it by hand (`claude mcp
  remove NAME -s user`, or delete the entry under `mcp` in the opencode config)
  and tick the box once.
- The opencode skill marks are keyed by the tool and the skill name, so a second
  tool that advertises the same `skill_name` cannot replace or remove the copy
  of the first. The file moved from the cache directory to the config
  directory (`opencode-skills.json`). An older file is moved on first use, and
  an entry is taken over only by a tool whose files hash to the stored signature.
- `installed-repos.json` forgets a repo when none of its tools is installed any
  more (removal in a screen, `--apply`, `--uninstall-all`). It is listed as
  available again.
- `--apply NAME` matches an available (listed, not installed) row only by its
  exact repo name, case included, and only when no row of an installed tool
  answers to NAME.
- A listing's `description` and topics are shown as one clean line (control
  and format characters removed, 200 characters at most). A listed repo name
  outside `[A-Za-z0-9_][A-Za-z0-9._-]{0,99}` is dropped.
- `installed_repos` resolves the root and each script path, so a symlinked root
  still counts the installs under it.
- A wrapper that passes `discovery_roots` and has none left (no repo trusted yet)
  now scans nothing. The engine used to fall back to scanning `root_dir`, which
  probed every directory of the root on a host where nothing was installed from
  yet. New: `state.DISCOVERY_ROOTS_GIVEN`.
- `installed-repos.json` is only pruned for repos whose tools were found in this
  run; a repo outside the root or one that was not probed is kept. A tool whose
  skill is installed through any configured skill target counts as installed.
- The upgrade check prints one line to stderr when it skips a checkout whose
  `.git/config` was refused (`upgrade.REFUSED` holds the reasons), once per reason
  in each run. A refused checkout does not count as a successful fetch, so an
  offline start is still retried at the next one.

- What these checks do not cover. They stop a planted `.git/config` from running
  a command and stop a repo you did not pick from being probed. Whoever can write
  files under the root can still run code: a planted tool file in a directory you
  installed from, a directory with the right remote URL but other files, or a
  config swapped between the check and the git run. Keep the root writable by you
  only. Files that sync from other machines are the usual way in.
- A `path` given for a source in `installer.toml` is used as given again, without the
  existing-checkout check that a local pin gets.

## [1.7.2] - 2026-11-08

### Fixed
- The orphan sweep no longer counts a shortcut as orphaned when its tool runs
  `<dirname>.py` (dashes as underscores) instead of `main.py`, the second entry
  point the walker accepts. It deleted studon-client's `studon_client.desktop`
  as "tool dir missing" while the directory and `studon_client.py` were there.
- The installer's search bar and its clear button no longer stay near-black in
  the Light theme. They used the log pane's `log_bg`, which is dark in every
  theme, so the placeholder and typed text were hard to read; they now use the
  theme's `panel` surface.
- `--install`, `--remove`, `--install-skill` and `--uninstall-skill` no longer
  get the tool's launch args appended. A tool that launches with `--gui`
  (studon-client) opened its window instead of removing its skill, exited 0, and
  the installer reported success while the skill file stayed; the opencode step
  then failed because it still found that file. Only the plugin
  `--claude-config-dir` pair is passed on now (new `install.lifecycle_args`).
- `monkeypatch.setattr(gui_installer, name, ...)` with pytest 9.2 or newer no
  longer deletes `name` from the engine module that holds it when the patch is
  undone. pytest now saves the old value from `gui_installer.__dict__`, where a
  moved name (`install_tool`, `DISCOVERY_ROOTS`, ...) is not; its undo then
  deleted the real one, and every later test that used it failed. Each moved
  name is now a data descriptor on the module's class, so pytest saves and puts
  back the real value. Wrappers whose tests patch through `gui_installer` are
  covered too.

### Added
- An offered upgrade lists the titles of the commits it brings, newest first:
  in the confirmation, the update badge's tooltip, the text screen and
  `--upgrade`. For a repo these are the commits it is behind its upstream; for
  the kit, the commits between the installed release tag and the new one, asked
  from GitHub once per pair of versions and cached. A title that GitHub cannot
  give does not count as offline. New `upgrade.Item.changes`,
  `Item.change_lines()`, `upgrade.repo_changes()` and `upgrade.kit_changes()`.

## [1.7.1] - 2026-10-19

### Fixed
- On Windows, a Start Menu shortcut that points at a script in another tools
  folder (the root moved, or a second installer wrote it) now needs an update.
  `needs_update` used to answer False for every Windows shortcut, so
  `--apply`, `--update-all` and `--check` left such a shortcut alone. New
  `host.shortcut_arguments()` reads the Arguments field out of the `.lnk`.

## [1.7.0] - 2026-10-19

### Added
- `ToolMetadata.desktop_shortcut`: an `Icon` tool that sets it gets a copy of
  its Start Menu shortcut on the Windows Desktop. `--remove` deletes the copy.
  It changes nothing on Linux. New `host.desktop_dir()`.

### Fixed
- A tool's Start Menu shortcut showed no picture of its own. It now uses the
  `.ico` at `icon` or beside it, as the installer's own entry has done since
  0.6.4. The lookup moved from `cli._windows_icon` to `host.windows_icon`.

## [1.6.1] - 2026-10-17

### Changed
- The grouping runs each tool's `--advertise` once per build, up to 16 at a
  time, as discovery does. Before, each tier probed again, and the capability
  and embedding tiers probed one tool at a time. New
  `taxonomy.corpus.tool_advertisements()`; `tool_blurbs`, `tool_capabilities`
  and `tool_documents` take its result.
- The window's update badge counts newer versions as well as stale shortcuts.
  Its tooltip lists both, and when nothing is pending it says when versions
  were last checked online and what that check leaves out. A click refreshes
  the shortcuts and checks versions online at once, outside the once-a-day
  limit. The upgrade strip at the top stays the place to upgrade. New
  `upgrade.last_checked()`.
- The window keeps its rendered SVG icons as PNGs in the identity's cache
  directory (`svg-icons/`), keyed by the file's path, mtime and size. Each SVG
  had cost an `rsvg-convert` run at every start: building the rows of the
  55-row tools installer took 1.25 s and takes 0.44 s.

### Fixed
- Without gsettings, the icon theme lookup took the first `Theme=` line of
  KDE's `kdeglobals`, which can be the sound theme (`[Sounds]`). It now reads
  only the `[Icons]` group.
- The window's right-hand columns could be cut off at startup when the tool
  table was wider than the window. The table kept the width it was laid out
  at while the window was hidden. It now stays out of the window until the
  window is sized, which also saves laying it out and drawing it twice.
- A tool's name line (name, tag pills, domain) cannot wrap, and the window's
  width did not count it, so long names lost their pills and domain. The
  window now grows until the longest name line fits, by at most 500 px of
  text width.
- Without `rsvg-convert` every SVG icon showed as `[?]`: the missing program
  raised before cairosvg or ImageMagick were tried. A missing converter now
  falls through to the next, and when none works the installer says once on
  stderr what to install.
- The icon lookup now also searches the `status`, `preferences`, `applets`,
  `emblems`, `emotes` and `animations` directories of a theme, so icons such
  as Breeze's `weather-clear-night` and `dialog-warning` are found.

## [1.6.0] - 2026-10-17

### Added
- `--startup-time [RUNS]`: starts the window RUNS times as new processes,
  each stopping at the first drawn frame, and prints how long each startup
  phase took (imports, discovery and its `--advertise` probes, `Tk()`, row
  building with icon loading, layout, first draw). The measured runs skip the
  orphan warning, the startup auto-update and the upgrade check, so they
  rewrite no shortcut and upgrade nothing. Action flags such as `--apply` and
  `--refresh`, which every run would repeat, and `--tui` are refused with it.
  Module `cli_tools_kit.startup_timing`.
- An MCP column. A tool that advertises `mcp_name` and `mcp_command` (the argv
  that starts its stdio server) gets an MCP checkbox, and the installer
  registers that command with each agent harness on the host. Built in:
  Claude Code (`claude mcp add-json` / `remove`, user scope) and opencode
  (`opencode mcp add`; removing edits its JSONC config and keeps the
  comments, and a symlinked config stays a symlink). Wrappers pass others with
  `run(mcp_targets=[...])`. A box that starts ticked adds no new harness on
  Apply; unticking removes the server from every harness that has it; a box
  that starts unticked and stays so changes nothing, also when a config could
  not be read. The text screen follows the same rules, and its MCP target line
  chooses where a newly ticked server is added. `--apply` takes
  `--mcp-target KEYS`; `--list` and `--uninstall-all` cover the servers.
  `testing.validate_advertise` checks that `mcp_command` holds non-empty
  strings and absolute paths. Module `cli_tools_kit.mcp_servers`.
- Skills for opencode: `tui_installer.opencode_target()`. opencode reads
  `~/.claude/skills`, so a skill there counts as installed for it; otherwise
  it gets its own copy under `~/.config/opencode/skills`, which is written
  again on the next Apply once a `.py` or `.md` file of the tool changed.
  Removing the skill fails with a message while opencode still finds it in
  `~/.claude/skills` or `~/.agents/skills`. `SkillTarget` has a new optional
  `available` field. An exception from a skill target counts as an error of
  that one step instead of ending the Apply.
- `--list` shows the skill of every tool that advertises `skill_name`: the
  keys of the skill targets that have it (`claude`, `opencode`, a wrapper's
  own), "update available" when one is stale, or "not installed".

### Changed
- The window's Skill column now uses the built-in Claude Code and opencode
  targets instead of only `~/.claude/skills`, each where the host has the
  harness. A wrapper's own `skill_targets` (such as AutomatedAlchemy's
  fauclaude target) still apply on the text screen only.
- `run(skill_targets=[])` now means no skill targets, as `mcp_targets=[]`
  means no harnesses. Before, an empty list meant the built-in targets.
- Discovery keeps each tool's `--advertise` answer in
  `<cache dir>/advertise-cache.json` and probes a tool again only when a file
  in its directory, the installed copy of its skill, the kit version or the
  Python interpreter changed. In `data/`, `logs/`, `cache/` and the
  virtualenv and cache directories only their existence counts, so a tool
  that wrote its state there since the last start is not probed again. On a
  41-tool tree discovery takes 0.01 s instead of 0.25 s when nothing changed,
  plus the time of one probe (0.1 to 0.3 s) when some tools have to be probed
  again. Symlinked directories are followed. Code a tool imports from outside
  its own directory is not watched; `--refresh` probes every tool again.

### Fixed
- `testing.validate_advertise` rejected the documented plugin record: the tag
  `Plugin` was unknown and it asked for an `alias`. It now accepts
  `claude_plugin` and `claude_marketplace`, and reports a plugin without its
  marketplace.
- The window's status line was plain blue (red on errors), which was hard to
  read on the dark themes. It now uses the theme's success and error colours.
- A click on "✓ Up to date" reported "Done: 1 updated" every time, because the
  installer's own shortcut was counted whether or not it changed. It now
  counts only when the file was created or changed, and a pass that changes
  nothing says "Already up to date, nothing changed".
- Hovering "✓ Up to date" shows a tooltip that says what the check covers.
  Before, the tooltip appeared only when updates were pending.
- A summary with errors ("Done: …, 2 errors") was logged with a `warning` tag
  that had no colour, so it showed as plain text. It now shows in the
  theme's warning colour.
- The window took 0.2 to 0.5 s of its start, depending on the host's load, to
  find the tool icons: every icon ran `gsettings` for the icon theme and tried
  up to 2,600 file paths, most of them in directories that do not exist. The
  theme is now read once and missing directories are remembered until the
  next Apply or theme change, which brings it to 0.03 s for 37 icons. The
  lookup order and its results are unchanged.
- The tool grouping never found `GEMINI_API_KEY` in the grouped tree's `.env`.
  It looked two directories above its own module, which for an installed kit
  is `site-packages`, so it fell back to a local model or the capability
  tier. `build_groups` now reads that one variable from `<root>/.env` when
  the environment has none. It keeps the key inside the kit, not in
  `os.environ`, so the tools the installer starts do not inherit it, and it
  leaves the file's other variables alone.

## [1.5.1] - 2026-10-15

### Fixed
- The window took about 20 s to open for a 41-tool tree. While it was sized,
  every description re-wrapped itself on each layout change, which changed the
  layout again: 3482 re-wraps for 50 rows, 14 s. The re-wrapping now waits
  until the window is sized, as it already did for the second layout pass.

### Changed
- The `claude plugin list --json` listing is also saved in the identity's
  cache directory (`claude-plugins.json`), so a new start of the installer
  does not call `claude` (1.4 s) until Claude Code rewrites its plugin files
  or is updated.
- `gui_installer` loads `_shared.gemini` when the icon dialog asks for prompt
  variations, not at import (about 1.5 s).

## [1.5.0] - 2026-10-08

### Added
- Claude Code plugins as tools. A tool advertises `claude_plugin`
  (`name@marketplace`) and `claude_marketplace` (`owner/repo`, URL or path),
  and its `--install`/`--remove` call `cli_tools_kit.plugins.main`. The
  installer counts the row as installed when `claude plugin list --json` shows
  the plugin enabled in the user scope; the listing is cached until Claude Code
  rewrites its plugin files. Installing a plugin disables the other enabled
  plugins of the same name, and `--apply all` leaves plugin rows out. The login
  check skips plugin rows, since every `claude` call goes online. New tag
  `Plugin`. See PROTOCOL.md § Claude Code plugins.
- `run(plugin_targets=[...])` (`plugins.PluginTarget`) lists each plugin once
  per Claude Code config directory, for a wrapper whose users also run Claude
  Code under another `CLAUDE_CONFIG_DIR`. A directory that is not set up yet
  shows nothing installed and refuses installs.

## [1.4.0] - 2026-10-07

### Added
- `--check`, the login check, removes orphaned shortcuts and aliases: those
  whose tool's `main.py` is gone because the tool was deleted, archived or
  moved out of the tree. Before, only the window's start, `--cleanup --yes` and
  `--update-all` did, so a host where nobody opened the installer kept them. It
  runs after the shortcut reconcile, so a tool that only moved keeps its
  rewritten shortcut. It skips an orphan whose tool's parent directory is
  missing too (a whole tree absent at login), and it does nothing when
  `check_reconcile_shortcuts` is `False`.

### Changed
- `--update-all` no longer runs pip. It reinstalls every installed tool with
  `skip_deps=True`, as the `--check` reconcile already did, so it only refreshes
  shortcuts. Dependencies are installed by `--install`, `--upgrade` and the
  GUI's "Reinstall deps". A wrapper whose install hook builds missing tool venvs
  (WW3) no longer does that on `--update-all`.

### Fixed
- Text screen and `--apply`: a skill landed in `~/.claude/skills` even when the
  claude skill target was not chosen (only a wrapper's own target, or `none`).
  PROTOCOL.md lets a tool's `--install` write its skill there by itself, and
  the Apply step did not undo that. It now runs the tool's `--uninstall-skill`
  after the install when the skill directory did not exist before and no step
  writes the claude target for that tool.
- A cron autostart line broke when the interpreter or the tool's script path
  contained a space: cron hands the line to `/bin/sh`, which split the path.
  Both are now quoted with `shlex.quote`. A plain path stays unquoted, so lines
  already in a crontab still match.
- `ToolInstaller.install_dependencies` ran `pip install -r` on a
  `requirements.txt` that held only comments and blank lines, and pip warned
  about an empty file in the install log. It now skips pip for such a file.
- A tool installed by an installer with `LEGACY_IDENTITY` wrote its alias to
  `~/.probable_work_aliases` instead of `~/.tools_aliases`, so the installer
  listed it as not installed. `InstallerIdentity.from_env()` rebuilt the
  identity from the slug `probable.work` alone, which loses every name the
  legacy identity overrides (alias file, config and cache dir, the `~/.bashrc`
  comment label). It now returns `LEGACY_IDENTITY` for that slug.

## [1.3.0] - 2026-09-29

### Changed
- The window applies pending local updates (drifted shortcuts and aliases, no
  pip, no network) at every start. It used to do that only with "Auto-update on
  startup" ticked. The Operation Log opens only when something was applied.

### Removed
- The "Auto-update on startup" checkbox, the "Refresh Status" button and the
  separator that stood before it. `settings.get_auto_update_on_startup` and
  `settings.set_auto_update_on_startup` are gone with the checkbox; the
  `auto_update_on_startup` key in an existing settings file is ignored.

## [1.2.0] - 2026-09-29

### Removed
- The "Check on login" checkbox in the window's footer. The login check itself
  stays: `--enable-autostart-check` and `--disable-autostart-check` switch it,
  and an entry that is already on keeps running `--check` at login.

## [1.1.1] - 2026-09-29

### Fixed
- Upgrade: after pulling the installer's own checkout, the kit step ran
  `pip install --upgrade -r requirements.txt` even when that file still pinned
  an older kit exactly, so the upgrade downgraded the kit it ran on. It now asks
  pip first and leaves the kit alone unless the pin allows a newer version.

## [1.1.0] - 2026-09-29

### Added
- Upgrades: when the window or the text screen opens, the installer checks in
  the background whether its own checkout or a tool repo it cloned is behind its
  upstream, and whether pip would install a newer cli-tools-kit within the
  installer's pin. A strip above the table (the `u` key on the text screen)
  pulls, upgrades the kit, reinstalls the tools of each pulled repo and starts
  the installer again. `--upgrade` does the same headless. The network is used
  at most once a day; `--check` still never touches it. New module `upgrade`,
  new `run(upgrade_repos=...)`, filled by `sources.run_installer`, and a
  `pullable` list argument on `sources.resolve_sources`.

### Fixed
- The window opened narrower than its footer: it was sized from the tool table
  alone and capped at 800 px, so "Reinstall deps", "Refresh Status" and "Apply
  Changes" were cut off. It now takes the width every row needs, within 90% of
  the monitor, and cannot be dragged narrower than the footer. The height is
  measured with the descriptions wrapped to that width instead of a guessed
  230 px for the fixed rows.
- The table's right-hand columns had fixed pixel widths, so "✗ Not installed"
  was cut off at display scalings above 96 dpi. They now grow with the scaling
  and fit their texts.
- "Apply Changes" is packed first, so a window narrower than the footer loses
  the left-hand controls before it.

## [1.0.0] - 2026-09-27

The first stable release. From here the public surface in README § Stability
follows Semantic Versioning, so consumers pin `cli-tools-kit>=1.0,<2`.

### Added
- `run(hooks=InstallHooks(...))`, also through `sources.run_installer`: the
  supported way for a wrapper to replace how one tool is installed, removed or
  given its skill. Assigning `gui_installer.install_tool` and friends still works.
- `CronInstaller.remove_unmarked(match)`: drop hand-written cron lines a tool is
  migrating away from, never touching a tagged line.
- `ToolInstaller.variants(desktop_file=None)`: the public name of `_select`.
- `host.harden_stdio()`, `host.child_env()` and `host.symbol()`.
- `cli_tools_kit.testing.assert_advertises(script)`: a tool's own test that its
  `--advertise` answer follows PROTOCOL.md.
- CI on GitHub Actions: ruff, pytest on Linux and Windows for Python 3.10 to
  3.13, a GUI smoke test under xvfb, and an install from the built wheel.
- `--apply` also takes names separated by spaces: `--apply a b`.

### Changed
- The engine is split out of `gui_installer` into `state`, `settings`,
  `discovery`, `install`, `sweep`, `autostart`, `icons` and `cli`.
  `gui_installer` keeps the window and forwards every moved name, so reading
  or assigning `gui_installer.IDENTITY`, `gui_installer.install_tool` and the
  rest works as before.

### Fixed
- `--update-all` and `--cleanup --yes` exited 0 when a tool or an orphan
  failed. They now exit 1, like `--apply`.
- A tool's skill was written even when the tool itself failed to install in
  the same run. It is now skipped, with a line saying so.
- Enabling a cron autostart while `crontab -l` failed (permissions, a locked
  spool) replaced the whole crontab with that one line. It now fails instead.
- Windows: `--list` crashed with UnicodeEncodeError once a tool was installed,
  whenever its output went to a pipe or a file (cp1252 has no ✓). It now prints
  `[x]` there, and `[✓]` where the output can carry it.
- Windows: a tool printing an emoji died in its own `print` while the installer
  captured its output. Tool subprocesses now write UTF-8 and the kit reads UTF-8.

## [0.8.4] - 2026-09-27

### Fixed
- Reverted the shared tool venvs that 0.8.3 shipped. With them, `--install` ran
  in a venv built from the tool's `requirements.txt` alone, without
  cli-tools-kit, and failed with ModuleNotFoundError for every tool with
  dependencies. They return in a later release once the venv also gets the kit.

## [0.8.3] - 2026-09-27 [YANKED]

Yanked: tool installs fail with ModuleNotFoundError. Use 0.8.4.

### Fixed
- The GUI crashed at startup with `NameError: name 'tool' is not defined` for a
  grouped tool (several variants on one script) with an Auto-Start box.
  Introduced in 0.8.0.
- A failed AI icon generation raised NameError instead of showing its error.

### Changed
- Each tool ran in a venv shared per upstream repo (see 0.8.4).

## [0.8.2] - 2026-09-17

### Added
- The login update check autostarts on Windows too, as a Startup-folder shortcut.

## [0.8.1] - 2026-09-17

### Fixed
- Emoji icons render on Windows and macOS and are no longer cut off; theme and
  accent buttons draw their emoji as an image.

## [0.8.0] - 2026-09-16 (not on PyPI)

### Added
- Conditional autostart: a tool advertises `autostart_conditions`
  (`time_window`, `network`), the user sets the values through the ⚙ beside
  its Auto-Start box, and `cli-tools-kit-autostart-gate` checks them at login.

## [0.7.1] - 2026-09-16

### Fixed
- Local path pins in `installer.local.toml` apply to org-derived sources too.

## [0.7.0] - 2026-09-16 (not on PyPI)

### Added
- Org sources in `installer.toml`: `org`, `topic`, `include`, `exclude`, with a
  one-day cache and fallbacks.

## [0.6.4] - 2026-09-16

### Fixed
- The manager's Windows shortcut carries its icon; the install location is
  remembered on Windows.

## [0.6.3] - 2026-09-10

### Fixed
- The window icon is passed in several sizes.

## [0.6.2] - 2026-09-10

### Fixed
- The desktop icon applies to the running window.

## [0.6.1] - 2026-09-10

### Fixed
- The installer asks where the tools go; the table keeps its width across a
  theme switch.

## [0.6.0] - 2026-09-10

### Changed
- Renamed from `cli-tool-kit` / `cli_tool_kit` to `cli-tools-kit` /
  `cli_tools_kit`, the first release on PyPI. Wider default discovery.

# Changelog

All notable changes to ovpull. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project follows
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

`__version__` in `ovpull.py` is the single source of truth: `pyproject.toml` reads
it at build time, and `tests/test_ovpull.py` fails when this file and the code
disagree. Bumping a version means adding an entry here in the same commit.

## [Unreleased]

## [1.3.1] - 2026-12-04

### Fixed

- `--push` on a diverged history crashed on Windows: the default merge message was
  built from `os.uname()`, which only exists on Unix. It now uses
  `socket.gethostname()`, and the suite deletes `os.uname` while merging to keep
  that honest — the only Unix-only call in the file.

## [1.3.0] - 2026-12-04

### Added

- `--long-paths` reports whether the system still refuses paths over 260
  characters; `--long-paths-on` / `--long-paths-off` lift and restore that limit
  on Windows (`LongPathsEnabled` under
  `HKLM\SYSTEM\CurrentControlSet\Control\FileSystem`) and set git's own
  `core.longpaths` at the same time. Enabling is machine-wide, so it needs
  elevation: Windows shows a UAC prompt, declining it changes nothing, and the
  value is read back before the run claims success. Already-running programs keep
  the old limit until they restart.
- On macOS and Linux `--long-paths` answers that there is no 260-character limit
  to lift, and the two setters refuse instead of pretending to work.

## [1.2.0] - 2026-12-04

First version intended for PyPI. The earlier ones were distributed as a git clone
only, so there are no tags before this one.

### Added

- `--version`, printing the version baked into the module.
- `-b/--branch` now defaults to the branch the clone actually tracks, instead of
  assuming `master`.

### Fixed

- `--update`, `--status` and `--push` died with
  `fatal: couldn't find remote ref master` on any project that clones on `main` —
  which is what current Overleaf projects do.
- A local feature branch has no remote twin, but its name was used as the remote
  ref. The branch to sync is now resolved from the clone: the upstream HEAD
  tracks first, then the only branch the remote offers, then the branch HEAD is on.

## [1.1.1] - 2026-12-04

### Fixed

- A token file in `.env` form (`GIT_TOKEN=olp_...`) was read as the literal string
  `GIT_TOKEN=olp_...`, so the git route failed with `could not read Password`.
  `read_token()` now parses `KEY=value`, prefers a key whose name contains
  `TOKEN`, strips a leading `export` and matching quotes, and still lets
  `$OVERLEAF_GIT_TOKEN` win. `--token-file ~/Downloads/overleaf.env` works as-is.

## [1.1.0] - 2026-12-04

### Changed

- Names the zip route invents are cleaned and capped: Overleaf's
  ` - Overleaf, Online LaTeX Editor` tail is removed, percent-escapes are decoded
  (`%20` no longer becomes `20`), and the base name is capped at 60 characters cut
  on a word boundary. A 122-character project title used to become a
  122-character folder plus a `.zip` beside it.
- Archive members longer than 160 characters, or whose relative path exceeds 220,
  are shortened in place with the extension kept; collisions get `-2`, `-3`. The
  pull reports `renamed: N`.

### Fixed

- The title cleanup matched an older spelling of Overleaf's suffix
  (`- Online LaTeX Editor Overleaf`) and never fired on the current one, so the
  whole tail silently became part of every pulled folder name.
- `filename*=UTF-8''...%20...` was not percent-decoded before slugifying.
- A single over-long archive member aborted `extractall()` and left a
  half-extracted tree; members are now written one at a time.

### Security

- Extraction refuses `..` and absolute members, and reports them as `skipped`
  instead of writing outside the destination folder.

## [1.0.0] - 2026-10-11

First usable version, distributed as a git clone.

### Added

- `ovpull <link> [dest]`, with the route picked from the link and the credentials:
  **git** (Overleaf premium/institutional licence plus an `olp_…` token) and
  **zip** (anonymous; Playwright drives the browser that Overleaf's download
  endpoint requires).
- Git route: clone, `--update`, `--status` (fetch and report only), `--push`,
  `-m/--message`, `-b/--branch`, and a merge commit for a diverged history.
- `--zip` / `--git` to force a route, `--print-url`, `--json`, `-q`.
- `--install` / `--uninstall`: symlink into `~/.local/bin`, a `.cmd` shim in
  `%USERPROFILE%\.local\bin` on Windows, `--bin-dir`, `--overwrite`.
- `launchers/`: a double-click Claude Code session that continues the same
  conversation instead of starting a new one, for macOS, Linux and Windows.
- `--launcher` (on by default) copies those launchers into the pulled project and
  writes `.claude/ovpull.json` plus `/overleaf-status`, `/overleaf-pull`,
  `/overleaf-push` (`/overleaf-refresh` for a read-only link). `--no-launcher`
  opts out, `--launcher-from` points at another copy.
- Packaging for `pipx`/`uv`: the console script `ovpull` and the `browser` extra.
- Offline test suite covering link parsing, the full git sync against a bare
  repository with `receive.denyNonFastForwards=true`, the launcher scripts, and
  the naming rules.

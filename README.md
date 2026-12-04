# ovpull

[![ci](https://github.com/Nebulino/ovpull/actions/workflows/ci.yml/badge.svg)](https://github.com/Nebulino/ovpull/actions/workflows/ci.yml)
[![pypi](https://img.shields.io/pypi/v/ovpull.svg)](https://pypi.org/project/ovpull/)
[![python](https://img.shields.io/badge/python-3.9%20%7C%203.10%20%7C%203.11%20%7C%203.12%20%7C%203.13%20%7C%203.14%20%7C%203.15-blue.svg)](pyproject.toml)
[![license](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

Pull an Overleaf project down from a link — one command, two routes.

```
ovpull <link> [dest]
```

* **git route** — for accounts with Overleaf **premium / institutional** git access
  (which is what hands out an `olp_…` token). Clones the project once, then
  `--update` fast-forwards your copy to whatever the co-authors did in the web
  editor, and `--push` sends your local commits back. Real incremental sync.
* **zip route** — for everyone else. It opens a **read-only share link** in a real
  browser and saves the project `.zip` from inside that session. No account, no
  token, no premium.

The link type decides the route; both accept exactly what you copy out of Overleaf.

## Quick start

Whoever clones this repo:

```sh
git clone https://github.com/Nebulino/ovpull && cd ovpull
./install.sh                                  # macOS / Linux
# Windows: install.bat (double-click) or  powershell -ExecutionPolicy Bypass -File .\install.ps1
ovpull https://www.overleaf.com/read/<token> ./papers --launcher
```

`install.sh` / `install.bat` simply call `ovpull.py --install`: they put the
`ovpull` command on the `PATH` (a symlink into `~/.local/bin`, a `.cmd` shim in
`%USERPROFILE%\.local\bin` on Windows), tell you if that folder is not on `PATH`,
and stage the launcher scripts so `--launcher` works from any directory later.
Prefer a package manager? `pipx install .` (or `uv tool install .`) registers the
same `ovpull` command through the console script, and the distribution carries the
launcher scripts inside it, so `--launcher` works there too.

## Install

```sh
# git route only: nothing to install, plain Python 3.9+ stdlib
python3 ovpull.py --help

# zip route: needs a browser automation layer
python3 -m pip install playwright   # with the interpreter you run ovpull with
#   ...and nothing else: an installed Google Chrome / Edge is used as-is.
#   (playwright install chromium works too if you prefer a bundled browser.)

# call it from anywhere: symlinks the script into ~/.local/bin (a .cmd shim in
# %USERPROFILE%\.local\bin on Windows) and tells you if that folder is not on PATH
python3 ovpull.py --install
python3 ovpull.py --uninstall      # undo
python3 ovpull.py --install --bin-dir /usr/local/bin
```

If the interpreter that runs `ovpull` has no Playwright, the zip route re-runs
itself with another Python on `PATH` that does (or with `OVPULL_PYTHON=<exe>`).

## Updating an install

`ovpull` is one file, and the command is only a pointer to it: a symlink in
`~/.local/bin` on macOS/Linux, a `.cmd` shim in `%USERPROFILE%\.local\bin` on
Windows. So updating means updating **the checkout** — there is nothing to
reinstall, and the shim itself never needs to be rewritten.

Find the checkout the command actually runs:

```sh
readlink -f "$(command -v ovpull)"        # macOS / Linux
```

```powershell
Get-Content (Get-Command ovpull).Source   # Windows: the shim, whose last line names ovpull.py
```

Then update that folder and prove it still works:

```sh
git -C <checkout-dir> pull --ff-only
python3 <checkout-dir>/tests/test_ovpull.py    # must end with ALL PASS
```

On Windows the first line is `git -C <checkout-dir> pull --ff-only` too, and the
second is `python <checkout-dir>\tests\test_ovpull.py`.

A fix published on GitHub is **not live** until this pull happens: the command
keeps running whatever the checkout on that machine holds.

| installed how | update with |
|---|---|
| `--install` (symlink or `.cmd` shim) | `git pull --ff-only` in the checkout, as above |
| `pipx install .` | `pipx reinstall ovpull` |
| `uv tool install .` or another package manager | reinstall it the way you installed it — a local path has no index version to upgrade to |
| run straight as `python3 ovpull.py` | already the file you edit — nothing to do |

If you moved the checkout, point the command at its new home:
`ovpull --install --overwrite`.

Updating the tool does not touch projects already on disk: to bring a project the
new naming, pull it again (`--update` fast-forwards onto the rename commit).

## Use

```sh
# share link -> files on disk (no account needed)
ovpull https://www.overleaf.com/read/jpkfdbgsnbsj ./papers

# project link -> git clone (needs the token, see below)
ovpull https://www.overleaf.com/project/6970f8756ffc675a957579fb ./paper
ovpull https://git.overleaf.com/6970f8756ffc675a957579fb

# later: pull the co-authors' edits / send yours
ovpull <same link> ./paper --update
ovpull <same link> ./paper --status
ovpull <same link> ./paper --push -m "Sync my edits"

# force a route, or get machine-readable output
ovpull <read link> --zip --json
ovpull <project link> --print-url

# version
ovpull --version

# the Claude double-click launchers land in the pulled project by default
ovpull <link> ./papers
ovpull <link> ./papers --no-launcher   # ...or leave the project exactly as it came
```

Destination defaults: git route → `./<project-id>`, zip route → the current
directory (it writes `<Title>.zip` and extracts it into `<Title>/`). `<Title>` is
the project name with Overleaf's ` - Overleaf, Online LaTeX Editor` tail removed,
percent-escapes decoded (`%20` → space) and capped at 60 characters, cut on a word
boundary — so a long thesis title does not turn into a 120-character folder.

`-b/--branch` defaults to the branch the clone already tracks, so it only needs to
be given to sync some other branch: current projects clone on `main`, older ones on
`master`, and a local branch with no remote twin syncs the branch it came from.

## The token (git route only)

Overleaf → *Account Settings → Git Integration → Generate token* (shown once).
Store it so it never touches your shell history or the repo:

```sh
mkdir -p ~/.config/ovpull && umask 077 && printf '%s\n' 'olp_XXXXXXXXXXXXXXXX' > ~/.config/ovpull/token
```

`$OVERLEAF_GIT_TOKEN` works too and wins over the file. `--token-file` takes
either that bare file or an `.env`-shaped one: the first entry whose key contains
`TOKEN` is used, quotes and a leading `export` are handled, so a downloaded
`overleaf.env` holding `GIT_TOKEN=olp_…` works as
`ovpull <link> --token-file ~/Downloads/overleaf.env`. The token is handed to
git through a throw-away `GIT_ASKPASS` helper that is deleted right after, so it
never lands in `.git/config`, in `ps`, or in a commit.

**The premium gate is real:** free Overleaf accounts have no git remote and no
token, so there is no way around it — use the zip route there.

## Why the zip route needs a browser

`https://www.overleaf.com/project/<id>/download/zip` answers a plain HTTP client
(`curl`, `requests`) with **403 `{"message":"restricted"}`**, even after the
read-only session cookie has been collected. The same URL returns
`200 application/zip` when it is requested from *inside* a browser page that has
loaded the read link. So the browser is part of the mechanism, not a convenience
wrapper. A read link also cannot be git-cloned at all: it carries a share token,
not a project id.

## Claude launcher — one persistent session per project

`launchers/` opens a Claude Code session in this repo and, from the second time
on, returns to **the same conversation** instead of starting a new one.

| OS | double-click this | or from a shell |
|---|---|---|
| macOS | `launchers/launch-claude.command` | `./launchers/launch-claude.sh` |
| Linux | — | `./launchers/launch-claude.sh` |
| Windows | `launchers/launch-claude.bat` | `.\launchers\launch-claude.ps1` |

```
<launcher> --new              # start a fresh conversation instead of continuing
<launcher> --dry-run          # print what would run, launch nothing
<launcher> --model opus       # everything else is forwarded to claude
```

How it decides: if `~/.claude/projects/<this-folder>/` already holds a transcript,
it runs `claude --continue`; otherwise it runs `claude` plain. The working
directory is always the repo root, so the session is scoped to this project.
The `.bat` bypasses the execution policy for that one call only (nothing on the
machine is changed) and keeps its window open; `CLAUDE_LAUNCHER_HOLD=0` turns
that pause off for scripting. Set `CLAUDE_BIN` if `claude` is not on `PATH`.

Both sides are covered by tests that never start a real session — a stub binary
plays Claude:

```sh
bash tests/test_launchers.sh                                              # macOS / Linux
powershell -NoProfile -ExecutionPolicy Bypass -File tests\test_launchers.ps1   # Windows
```

### Putting the launcher inside a pulled project

`ovpull` copies this `launchers/` folder into the project it just pulled, so the
double-click lives where the work is — it is the default, no flag needed:

```sh
ovpull https://www.overleaf.com/read/<token> ./papers
```

`--no-launcher` leaves the project untouched. `--launcher` says it explicitly, and
in that case a `launchers/` folder that is *not* ours stops the run instead of
being silently skipped.

On a **git clone** the paths are also written to `.git/info/exclude`, which is
local-only: the project's history is untouched, the working tree stays clean, and
`ovpull --update` keeps working. Use `--launcher-from <dir>` if the scripts live
somewhere else.

### Ask the session to push, instead of guessing

`--launcher` also drops `.claude/ovpull.json` (what this folder is: link, project
id, branch, route, path to `ovpull`) and three slash commands into the project, so
the Claude session started there knows how to act on it:

| command | what it does |
|---|---|
| `/overleaf-status` | fetch and report `up-to-date` / `behind` / `local-ahead` / `diverged` — changes nothing on disk |
| `/overleaf-pull` | `--update`: fast-forward onto the co-authors' Overleaf edits |
| `/overleaf-push` | shows `git status` + `git log` first, asks you, then runs `--push` |

Claude Code asks for permission before running a Bash command, so the yes/no is
always yours; the generated file additionally tells it to show what would go, and
to warn when a push would have to create a merge. A read-only (`/read/<token>`)
project gets `/overleaf-refresh` instead — there is no history there to push.

## Tests

```sh
python3 tests/test_ovpull.py                    # link parsing + git logic, offline
OVPULL_TEST_ZIP=1 python3 tests/test_ovpull.py  # + the real zip route (network)
```

The git tests run against a local bare repo configured with
`receive.denyNonFastForwards=true`, which reproduces Overleaf's rule that only a
forward step is accepted. They cover: clone, no-op, fast-forward, plain push,
diverged histories (merged, then pushed as a forward step), a control case
proving a bare non-fast-forward push *is* refused, and refusal on a dirty tree.

## Environment

| Variable | Meaning |
|---|---|
| `OVERLEAF_GIT_TOKEN` | the `olp_…` token (overrides the file) |
| `OVPULL_TOKEN_FILE` | where the token lives (default `~/.config/ovpull/token`) |
| `OVPULL_GIT_BASE` | git host (default `https://git.overleaf.com`; set it for on-premises Overleaf) |
| `OVPULL_WEB_BASE` | web host (default `https://www.overleaf.com`) |
| `OVERLEAF_GIT_USER` | git username, default `git` |

## Windows and the 260-character path limit

Windows refuses any path longer than 260 characters unless the machine lifts that
limit. `ovpull` keeps the names it invents short, but a deep destination folder
plus a deep project still adds up, so the limit can be switched off deliberately:

```sh
ovpull --long-paths        # report: the OS value, and git's core.longpaths
ovpull --long-paths-on     # lift it, and set git's core.longpaths true
ovpull --long-paths-off    # put the 260-character limit back
```

`--long-paths-on` changes a machine-wide value
(`HKLM\SYSTEM\CurrentControlSet\Control\FileSystem\LongPathsEnabled`), so it needs
elevation: if the current shell is not elevated, Windows shows a UAC prompt and
declining it changes nothing — the run then fails with the `reg add` command you
can run yourself. The value is read back before anything reports success, and
programs that are already running keep the old limit until they restart.

On macOS and Linux there is no such limit: `--long-paths` says so, and the two
setters refuse instead of pretending to work.

## Limits, honestly

* One-shot for the zip route: it re-downloads, it does not merge.
* Long names inside the archive are shortened to fit (a component over 160 chars,
  a relative path over 220), the extension is kept, and the pull reports
  `renamed: N` instead of failing half-way. Contents are never touched — but a
  shortened `.tex` name no longer matches the `\input{}`/`\includegraphics{}`
  that pointed at it, so check `renamed` before you compile.
* The zip route needs Playwright (or a working headless Chrome/Edge).
* `--update`/`--push` refuse to run on a dirty working tree instead of guessing.
* A diverged history is reconciled with a **merge** commit, which is still a
  fast-forward step from Overleaf's point of view; genuine conflicts abort with
  the working tree untouched.
* Overleaf does not preserve the exec bit and has no Git LFS.

## License

MIT.

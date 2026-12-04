#!/usr/bin/env python3
"""
ovpull - pull an Overleaf project down from a link.

Two routes, picked automatically from the link and from what credentials
are available:

  git  (Overleaf premium / institutional licence + an `olp_...` git token)
       git clone / fetch+merge, optional push back. Incremental, keeps
       real version history.

  zip  (no account needed)
       opens a read-only share link in a real browser (Playwright) and
       fetches the project .zip from inside that session.
       Note: Overleaf answers a plain HTTP client (curl, requests) with
       403 "restricted" for this URL, so the browser step is required
       here, not a convenience.

The token is never a command-line argument, never in the remote URL and
never written into the repo: it comes from $OVERLEAF_GIT_TOKEN or from
~/.config/ovpull/token (chmod 600) and reaches git through a throw-away
GIT_ASKPASS helper that is deleted as soon as git is done.

Examples
--------
  ovpull https://www.overleaf.com/project/6970f8756ffc675a957579fb
  ovpull https://www.overleaf.com/read/jpkfdbgsnbsj ./paper      # zip route
  ovpull https://git.overleaf.com/6970f8756ffc675a957579fb --update
  ovpull <project-id> --status
  ovpull <project-id> --push -m "Sync local edits"
  ovpull <link> --zip --dest ./inbox
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import sysconfig
import tempfile
import zipfile
from pathlib import Path
from urllib.parse import unquote

# Single source of truth for the version: pyproject reads it at build time and
# the test suite fails if CHANGELOG.md disagrees. Bump it with the changelog.
__version__ = "1.4.0"

PID_RE = re.compile(r"[0-9a-f]{24}")
READ_RE = re.compile(r"overleaf\.[a-z.]+/read/([A-Za-z0-9._~-]{4,})", re.I)
PROJECT_RE = re.compile(r"(?:overleaf\.[a-z.]+/project/|git\.overleaf\.[a-z.]+/)([0-9a-f]{24})", re.I)
BARE_RE = re.compile(r"^[0-9a-f]{24}$", re.I)


class OvError(Exception):
    """Anything the user can act on."""


def web_base() -> str:
    return os.environ.get("OVPULL_WEB_BASE", "https://www.overleaf.com").rstrip("/")


def git_base() -> str:
    return os.environ.get("OVPULL_GIT_BASE", "https://git.overleaf.com").rstrip("/")


def token_file() -> Path:
    return Path(os.environ.get("OVPULL_TOKEN_FILE", "~/.config/ovpull/token")).expanduser()


def log(msg: str) -> None:
    print(msg, flush=True)


# --------------------------------------------------------------------------
# link parsing
# --------------------------------------------------------------------------

def parse_link(link: str) -> dict:
    """Normalise any Overleaf share link into {'kind', 'project_id'|'read_token', 'url'}."""
    s = link.strip().strip('"').strip("'").split("#", 1)[0].strip()
    if not s:
        raise OvError("empty link")
    if BARE_RE.match(s):
        pid = s.lower()
        return {"kind": "project", "project_id": pid, "url": f"{web_base()}/project/{pid}"}
    m = READ_RE.search(s)
    if m:
        tok = m.group(1)
        return {"kind": "read", "read_token": tok, "project_id": None,
                "url": f"{web_base()}/read/{tok}"}
    m = PROJECT_RE.search(s)
    if m:
        pid = m.group(1).lower()
        return {"kind": "project", "project_id": pid, "url": f"{web_base()}/project/{pid}"}
    raise OvError(
        f"unrecognised Overleaf link: {link!r}\n"
        f"  expected {web_base()}/project/<id>, git.<host>/<id> or {web_base()}/read/<token>"
    )


# --------------------------------------------------------------------------
# git plumbing
# --------------------------------------------------------------------------

def run_git(args, cwd=None, env=None, check=True, no_helper=False):
    cmd = ["git"]
    if no_helper:                      # our token wins over a stale keychain entry
        cmd += ["-c", "credential.helper="]
    cmd += list(args)
    full_env = os.environ.copy()
    full_env["GIT_TERMINAL_PROMPT"] = "0"
    if env:
        full_env.update(env)
    p = subprocess.run(cmd, cwd=cwd, env=full_env, text=True, capture_output=True, check=False)
    if check and p.returncode != 0:
        detail = (p.stderr or p.stdout).strip()
        raise OvError(f"git {' '.join(args)} failed:\n{detail}")
    return p


class Creds:
    """GIT_ASKPASS shim holding the token; removed on exit."""

    def __init__(self, token: str | None):
        self.token = token
        self._path: str | None = None

    def __enter__(self):
        if not self.token:
            return {}
        fd, path = tempfile.mkstemp(prefix="ovpull-askpass-", suffix=".sh")
        with os.fdopen(fd, "w") as fh:
            fh.write('#!/bin/sh\nprintf "%s\\n" "$OVPULL_GIT_TOKEN"\n')
        os.chmod(path, 0o700)
        self._path = path
        return {"GIT_ASKPASS": path, "OVPULL_GIT_TOKEN": self.token}

    def __exit__(self, *exc):
        if self._path and os.path.exists(self._path):
            os.remove(self._path)
        return False


def _unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def read_token(path: Path) -> str | None:
    """The token as a bare line, or the token entry of a .env file
    (`GIT_TOKEN=olp_...`, `export OVERLEAF_GIT_TOKEN="olp_..."`)."""
    env_token = os.environ.get("OVERLEAF_GIT_TOKEN", "").strip()
    if env_token:
        return env_token
    if path.exists():
        mode = path.stat().st_mode & 0o777
        if mode & 0o077:
            log(f"! {path} is readable by others - run: chmod 600 {path}")
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if "=" in line:                          # an .env, not a bare token
                key, _, value = line.partition("=")
                key = key.strip().removeprefix("export ").strip().upper()
                if "TOKEN" in key and _unquote(value):
                    return _unquote(value)
                continue                             # another setting: keep looking
            return _unquote(line)
    return None


def remote_url(pid: str, user: str) -> str:
    base = git_base()
    if base.startswith("http"):
        host = re.sub(r"^https?://", "", base)
        return f"https://{user}@{host}/{pid}"
    return f"{base}/{pid}"


def remotes(dest: Path) -> dict:
    p = run_git(["-C", str(dest), "remote", "-v"], check=False)
    found: dict[str, str] = {}
    for line in p.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 2:
            found.setdefault(parts[0], parts[1])
    return found


def ensure_remote(dest: Path, pid: str, user: str, env: dict) -> str:
    """Return the name of the Overleaf remote, creating it if needed."""
    found = remotes(dest)
    if "overleaf" in found:
        return "overleaf"
    for name, url in found.items():                     # a clone that kept the url it came from
        if url.rstrip("/").endswith(pid):
            return name
    host = re.sub(r"^https?://", "", git_base()).split("/")[0]
    if host:
        for name, url in found.items():
            if host in url:
                return name
    run_git(["-C", str(dest), "remote", "add", "overleaf", remote_url(pid, user)],
            env=env, no_helper=bool(env))
    return "overleaf"


def rev(dest: Path, spec: str) -> str:
    return run_git(["-C", str(dest), "rev-parse", spec]).stdout.strip()


def current_branch(dest: Path, remote: str | None = None) -> str | None:
    """The branch to sync with, best first: the upstream HEAD tracks (so a local
    feature branch still pulls the branch it came from), the only branch the
    remote offers, then the branch HEAD is on. Overleaf projects are not always
    on `master`, and a local branch has no remote twin at all - assuming either
    made every fetch fail with "couldn't find remote ref ..."."""
    up = run_git(["-C", str(dest), "rev-parse", "--abbrev-ref", "--symbolic-full-name",
                  "@{upstream}"], check=False)
    tracked = up.stdout.strip()
    if up.returncode == 0 and "/" in tracked:
        return tracked.split("/", 1)[1]

    p = run_git(["-C", str(dest), "rev-parse", "--abbrev-ref", "HEAD"], check=False)
    here = p.stdout.strip()
    if p.returncode or not here or here == "HEAD":
        return None
    if remote:
        r = run_git(["-C", str(dest), "for-each-ref", "--format=%(refname:short)",
                     f"refs/remotes/{remote}"], check=False)
        offered = [b.split("/", 1)[1] for b in r.stdout.split()
                   if "/" in b and not b.endswith("/HEAD")]
        if here not in offered and len(offered) == 1:
            return offered[0]                    # a local branch: sync the one it came from
    return here


def is_ancestor(dest: Path, older: str, newer: str) -> bool:
    return run_git(["-C", str(dest), "merge-base", "--is-ancestor", older, newer],
                   check=False).returncode == 0


def dirty(dest: Path) -> bool:
    return bool(run_git(["-C", str(dest), "status", "--porcelain"]).stdout.strip())


def clone(pid: str, dest: Path, user: str, env: dict) -> None:
    run_git(["clone", remote_url(pid, user), str(dest)], env=env, no_helper=bool(env))
    # one stable remote name, so --update/--push behave the same on a fresh clone
    if "overleaf" not in remotes(dest) and "origin" in remotes(dest):
        run_git(["-C", str(dest), "remote", "rename", "origin", "overleaf"], env=env,
                no_helper=bool(env))


# --------------------------------------------------------------------------
# git route
# --------------------------------------------------------------------------

def git_pull(dest: Path, pid: str, branch: str, user: str, env: dict,
             push: bool = False, message: str | None = None, dry: bool = False) -> dict:
    """Fetch, then fast-forward / merge / push so both sides converge."""
    if not (dest / ".git").exists():
        raise OvError(f"{dest} is not a git repository")
    if dirty(dest):
        raise OvError(f"{dest} has uncommitted changes - commit or stash them first")
    remote = ensure_remote(dest, pid, user, env)
    run_git(["-C", str(dest), "fetch", "--quiet", remote, branch], env=env, no_helper=bool(env))
    tracking = f"{remote}/{branch}"
    ours, theirs = rev(dest, "HEAD"), rev(dest, tracking)

    result = {"route": "git", "dest": str(dest), "branch": branch, "remote": remote,
              "head": ours[:12], "remote_head": theirs[:12]}
    if ours == theirs:
        result["action"] = "up-to-date"
        return result

    if is_ancestor(dest, ours, theirs):                     # Overleaf is ahead
        if dry:                                            # --status must change nothing
            result["action"] = "behind"
            result["hint"] = "Overleaf has commits you do not - run --update to fast-forward"
            return result
        run_git(["-C", str(dest), "merge", "--ff-only", tracking], env=env, no_helper=bool(env))
        result["action"] = "fast-forwarded"
        result["head"] = rev(dest, "HEAD")[:12]
        return result

    if not push:
        result["action"] = "local-ahead" if is_ancestor(dest, theirs, ours) else "diverged"
        result["hint"] = ("local commits are ahead - rerun with --push to send them"
                          if result["action"] == "local-ahead"
                          else "histories diverged - rerun with --push (creates a merge) "
                               "or cherry-pick manually")
        return result

    # push
    if is_ancestor(dest, theirs, ours):                    # plain fast-forward
        run_git(["-C", str(dest), "push", remote, f"HEAD:refs/heads/{branch}"],
                env=env, no_helper=bool(env))
        result["action"] = "pushed"
    else:                                                  # diverged: merge, then push
        msg = message or f"Sync from {socket.gethostname()}"
        merge = run_git(["-C", str(dest), "merge", "--no-edit", "-m", msg, tracking],
                        env=env, no_helper=bool(env), check=False)
        if merge.returncode != 0:
            detail = (merge.stderr or merge.stdout).strip()
            run_git(["-C", str(dest), "merge", "--abort"], check=False)
            real_conflict = "CONFLICT" in detail or "Automatic merge failed" in detail
            raise OvError(
                ("merge conflicts - resolve them by hand, then push again"
                 if real_conflict else "git could not merge the two histories")
                + (f"\n{detail}" if detail else ""))
        run_git(["-C", str(dest), "push", remote, f"HEAD:refs/heads/{branch}"],
                env=env, no_helper=bool(env))
        result["action"] = "merged-and-pushed"
    result["head"] = rev(dest, "HEAD")[:12]
    result["remote_head"] = rev(dest, f"{remote}/{branch}")[:12]
    return result


def git_status(dest: Path, pid: str, branch: str, user: str, env: dict) -> dict:
    """Report only: fetches (that is unavoidable) but never touches the working copy."""
    return git_pull(dest, pid, branch, user, env, push=False, dry=True)


# --------------------------------------------------------------------------
# zip route (no account needed)
# --------------------------------------------------------------------------

PLAYWRIGHT_PYTHONS = ("python3.14", "python3.13", "python3.12", "python3.11",
                      "python3.10", "python3", "python")


def python_with_playwright() -> str | None:
    """Another interpreter on this machine that can do the browser step."""
    forced = os.environ.get("OVPULL_PYTHON")
    if forced:
        return forced
    try:
        mine = Path(sys.executable).resolve()
    except OSError:
        mine = None
    for name in PLAYWRIGHT_PYTHONS:
        exe = shutil.which(name)
        if not exe:
            continue
        try:
            if mine and Path(exe).resolve() == mine:
                continue                       # that is the one that just failed
        except OSError:
            pass
        probe = subprocess.run([exe, "-c", "import playwright"], capture_output=True, check=False)
        if probe.returncode == 0:
            return exe
    return None


# --------------------------------------------------------------------------
# names: everything we write stays short enough for any filesystem
# --------------------------------------------------------------------------

NAME_LIMIT = 60                 # base name of the folder and the .zip we create
COMPONENT_LIMIT = 160           # one component of a path inside the pulled tree
PATH_LIMIT = 220                # a member's relative path inside the pulled tree

# Overleaf appends its own name to the tab title and to the download name, so a
# project called "Tesi" arrives as "Tesi - Overleaf, Online LaTeX Editor". The
# wording changed over time, so both spellings are matched - leaving this on the
# name is what made pulled folders long.
TITLE_SUFFIX = re.compile(
    r"\s*[-\u2013\u2014]\s*(?:Overleaf(?:,\s*Online LaTeX Editor)?"
    r"|Online LaTeX Editor Overleaf)\s*$", re.IGNORECASE)
GENERIC_TITLES = {"Overleaf", "Online LaTeX Editor Overleaf"}


def strip_title_noise(text: str) -> str:
    """Drop the ` - Overleaf, Online LaTeX Editor` tail Overleaf appends."""
    return TITLE_SUFFIX.sub("", (text or "").strip()).strip()


def slugify(text: str, limit: int = NAME_LIMIT) -> str:
    """A filesystem-safe base name: percent-decoded, suffix-free, length-capped."""
    s = strip_title_noise(unquote(text or ""))
    s = re.sub(r"[^\w.\- ]+", "", s, flags=re.UNICODE).strip()
    s = re.sub(r"\s+", "-", s).strip("-._")
    if len(s) > limit:                      # cut on a word boundary, never mid-word
        cut = s[:limit].rstrip("-._")
        if "-" in cut:
            cut = cut.rsplit("-", 1)[0].rstrip("-._") or s[:limit].rstrip("-._")
        s = cut
    return s or "overleaf-project"


def fit_component(name: str, room: int) -> str:
    """Shrink one path component to `room` chars, keeping its extension."""
    if len(name) <= room:
        return name
    stem, dot, ext = name.rpartition(".")
    if not dot or not 0 < len(ext) <= 12:   # no useful extension: hard cut
        stem, ext = name, ""
    keep = max(8, room - (len(ext) + 1 if ext else 0))
    return f"{stem[:keep].rstrip('-._ ')}{'.' + ext if ext else ''}"


def fit_path(name: str, room: int = PATH_LIMIT) -> str:
    """Keep a .zip member within `room` chars - the file name first, then the
    folders, innermost out. Overleaf projects with very long names otherwise
    fail to extract: a component over 255 bytes is refused on macOS and the
    whole path over 260 chars is refused on Windows."""
    parts = [p for p in name.replace("\\", "/").split("/") if p not in ("", ".")]
    if not parts:
        return ""
    parts = [fit_component(p, COMPONENT_LIMIT) for p in parts]
    if len("/".join(parts)) <= room:
        return "/".join(parts)
    parts[-1] = fit_component(parts[-1], 48)
    for i in range(len(parts) - 2, -1, -1):
        if len("/".join(parts)) <= room:
            break
        parts[i] = fit_component(parts[i], 24)
    joined = "/".join(parts)
    if len(joined) > room:                  # pathological: cut what is left, at the tail
        head = "/".join(parts[:-1])
        room_left = max(8, room - (len(head) + 1))
        parts[-1] = fit_component(parts[-1], room_left)
    return "/".join(parts)


def unique_member(rel: str, seen: set) -> str:
    """Two members can shorten onto the same name - keep both."""
    if rel not in seen:
        seen.add(rel)
        return rel
    p = Path(rel)
    parent = "" if p.parent.as_posix() == "." else f"{p.parent.as_posix()}/"
    n = 2
    while f"{parent}{p.stem}-{n}{p.suffix}" in seen:
        n += 1
    rel = f"{parent}{p.stem}-{n}{p.suffix}"
    seen.add(rel)
    return rel


def fetch_zip(link: str) -> dict:
    """Open `link` in a real browser and pull the project .zip from that session."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:  # pragma: no cover - environment dependent
        if not os.environ.get("OVPULL_REEXEC"):
            better = python_with_playwright()
            if better:
                # the shebang picked an interpreter without Playwright - hand over
                print(f"ovpull: the browser step needs Playwright; re-running with {better}",
                      file=sys.stderr, flush=True)
                os.environ["OVPULL_REEXEC"] = "1"
                os.execv(better, [better, str(Path(__file__).resolve()), *sys.argv[1:]])
        raise OvError(
            "the zip route needs a browser automation layer:\n"
            "  python3 -m pip install playwright      # with the python you run ovpull with\n"
            "  (an installed Google Chrome / Edge is used as-is, no browser download)\n"
            "  or set OVPULL_PYTHON to an interpreter that already has playwright"
        ) from exc

    base = web_base()
    attempts: tuple[dict[str, str], ...] = ({"channel": "chrome"}, {"channel": "msedge"}, {})
    errors: list[str] = []
    with sync_playwright() as pw:
        browser = None
        for kwargs in attempts:
            try:
                browser = pw.chromium.launch(headless=True, **kwargs)
                break
            except Exception as exc:                      # noqa: BLE001
                errors.append(f"{kwargs or 'bundled chromium'}: {str(exc).splitlines()[0]}")
        if browser is None:
            raise OvError("could not launch a browser:\n  " + "\n  ".join(errors))

        ctx = browser.new_context()
        page = ctx.new_page()
        try:
            page.goto(link, wait_until="domcontentloaded", timeout=90_000)
            match = re.search(rf"/project/({PID_RE.pattern})", page.url)
            if not match:
                try:
                    page.wait_for_url(re.compile(rf"/project/{PID_RE.pattern}"), timeout=60_000)
                except Exception as exc:
                    raise OvError(
                        f"{link} did not resolve to a project (got {page.url}).\n"
                        "  The read link may have expired, or it needs you to sign in first."
                    ) from exc
                match = re.search(rf"/project/({PID_RE.pattern})", page.url)
                if not match:
                    raise OvError(
                        f"{link} did not resolve to a project (got {page.url}).\n"
                        "  The page loaded but carries no project id - a sign-in wall or an "
                        "Overleaf change."
                    )
            pid = match.group(1)
            resp = ctx.request.get(f"{base}/project/{pid}/download/zip", timeout=180_000)
            if not resp.ok:
                raise OvError(
                    f"Overleaf refused the .zip ({resp.status} {resp.status_text}).\n"
                    "  The read link may have expired, the owner may have switched downloads "
                    "off, or the project may require a signed-in account."
                )
            body = resp.body()
            label = ""                                   # Overleaf names the download for us
            disposition = resp.headers.get("content-disposition", "") or ""
            found = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)', disposition)
            if found:
                label = found.group(1).strip()
                if label.lower().endswith(".zip"):
                    label = label[:-4]
            for _ in range(10):                          # the tab carries the name a beat later
                label = strip_title_noise(unquote(label))
                if label:
                    break
                candidate = strip_title_noise(page.title() or "")
                if candidate and candidate not in GENERIC_TITLES:
                    label = candidate
                    break
                page.wait_for_timeout(1000)
        finally:
            ctx.close()
            browser.close()

    if not body.startswith(b"PK"):
        raise OvError("the download was not a .zip (Overleaf returned an HTML page)")
    return {"project_id": pid, "title": label or pid,
            "name": slugify(label) if label else f"overleaf-{pid[:8]}",
            "size": len(body), "body": body}


def write_zip(payload: dict, dest_root: Path) -> dict:
    name = payload["name"]
    dest_root.mkdir(parents=True, exist_ok=True)
    archive = dest_root / f"{name}.zip"
    archive.write_bytes(payload["body"])
    target = dest_root / name
    target.mkdir(parents=True, exist_ok=True)
    written: list[str] = []
    renamed: dict[str, str] = {}
    skipped: list[str] = []
    seen: set[str] = set()
    with zipfile.ZipFile(archive) as zf:
        members = [m for m in zf.namelist() if not m.endswith("/")]
        for member in members:
            raw = member.replace("\\", "/")
            if raw.startswith("/") or ".." in Path(raw).parts:
                skipped.append(member)               # never write outside the folder
                continue
            rel = fit_path(raw) or Path(raw).name
            rel = unique_member(rel, seen)
            if rel != raw:
                renamed[raw] = rel
            out = target / rel
            out.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(member) as src, open(out, "wb") as dst:
                shutil.copyfileobj(src, dst)         # one member at a time, so a long
            written.append(rel)                      # name cannot sink the whole pull
    result = {"route": "zip", "dest": str(target), "zip": str(archive),
              "title": payload["title"], "project_id": payload["project_id"],
              "files": len(written), "size": payload["size"]}
    if renamed:
        result["renamed"] = len(renamed)
        result["_renamed_map"] = renamed             # detailed, kept out of --json
    if skipped:
        result["skipped"] = len(skipped)
        result["_skipped"] = skipped
    return result


def zip_route(link: str, dest_root: Path) -> dict:
    return write_zip(fetch_zip(link), dest_root)


# --------------------------------------------------------------------------
# optional: drop the double-click Claude launchers into the pulled project
# --------------------------------------------------------------------------

LAUNCHER_FILES = ("launch-claude.sh", "launch-claude.command",
                  "launch-claude.ps1", "launch-claude.bat")


def data_dir() -> Path:
    """Where --install stages the launchers, so they are found from anywhere."""
    explicit = os.environ.get("OVPULL_DATA_DIR")
    if explicit:
        return Path(explicit).expanduser()
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~\\AppData\\Local")
        return Path(base) / "ovpull" / "launchers"
    base = os.environ.get("XDG_DATA_HOME") or "~/.local/share"
    return Path(base).expanduser() / "ovpull" / "launchers"


def bundled_launchers(roots: list[Path] | None = None) -> Path | None:
    """Launchers shipped inside the installed package: a wheel data-files entry
    lands in `<prefix>/share/ovpull/launchers`. A git checkout has them in
    `./launchers` instead, which `launcher_source` tries first."""
    if roots is None:
        roots = [Path(sys.prefix), Path(sys.base_prefix)]
        data = sysconfig.get_path("data")
        if data:
            roots.append(Path(data))
    for base in roots:
        candidate = base / "share" / "ovpull" / "launchers"
        if all((candidate / name).is_file() for name in LAUNCHER_FILES):
            return candidate
    return None


def launcher_source(explicit: str | None = None) -> Path:
    """Find the launcher scripts: explicit flag, $OVPULL_LAUNCHERS, next to the
    script (a repo clone or the symlink to it), shipped with the installed
    package, or the copy --install staged."""
    if explicit:                                    # an explicit path must be right
        src = Path(explicit).expanduser()
        missing = [f for f in LAUNCHER_FILES if not (src / f).is_file()]
        if missing:
            raise OvError(f"launcher files not found in {src} (missing: {', '.join(missing)})")
        return src

    candidates: list[Path] = []
    if os.environ.get("OVPULL_LAUNCHERS"):
        candidates.append(Path(os.environ["OVPULL_LAUNCHERS"]).expanduser())
    candidates.append(Path(__file__).resolve().parent / "launchers")
    bundled = bundled_launchers()
    if bundled:
        candidates.append(bundled)
    candidates.append(data_dir())
    tried = []
    for src in candidates:
        missing = [f for f in LAUNCHER_FILES if not (src / f).is_file()]
        if not missing:
            return src
        tried.append(f"{src}" + (f"  (missing {', '.join(missing)})" if missing else ""))
    raise OvError("launcher files not found. Looked in:\n  " + "\n  ".join(tried) +
                  "\n  clone the ovpull repo, run `ovpull --install`, or use --launcher-from")


def _claude_context(dest: Path, link: str | None, project_id: str | None,
                    branch: str, route: str | None) -> list[str]:
    """Write .claude/ovpull.json + slash commands so the session in this folder
    knows what the folder is and how to pull/push it - and can be asked to."""
    claude_dir = dest / ".claude"
    commands = claude_dir / "commands"
    commands.mkdir(parents=True, exist_ok=True)
    me = Path(__file__).resolve()
    marker = {
        "generated_by": "ovpull --launcher",
        "route": route,
        "link": link,
        "project_id": project_id,
        "branch": branch,
        "project_dir": str(dest),
        "ovpull": str(me),
    }
    (claude_dir / "ovpull.json").write_text(json.dumps(marker, indent=2) + "\n", encoding="utf-8")
    written = [".claude/ovpull.json"]

    call = f'python3 "{me}" "{link}" "{dest}"'
    header = (
        f"This folder (`{dest}`) was pulled from Overleaf with **ovpull** -- route `{route}`,"
        f" branch `{branch}`.\n"
        f"Recorded in `.claude/ovpull.json`.\n\n"
    )
    tail = (
        "\nReport what actually happened (the CLI prints `action`, `head`, `remote_head`, or an"
        " error) - never invent output. Never pass `--force`, and never touch files outside"
        " this folder. Reply in the language the user writes in.\n"
    )

    docs = {}
    if route == "git":
        docs["overleaf-status.md"] = (
            "---\n"
            "description: Check whether Overleaf is ahead of, or behind, this local copy\n"
            "---\n" + header +
            "Run this and report the result:\n\n"
            f"    {call} --status\n"
            "\nIt fetches and reports only (`up-to-date`, `behind`, `local-ahead`, `diverged`) and"
            " changes nothing on disk." + tail
        )
        docs["overleaf-pull.md"] = (
            "---\n"
            "description: Bring the co-authors' Overleaf edits into this local copy\n"
            "---\n" + header +
            "Run this and report the result:\n\n"
            f"    {call} --update\n"
            "\nIt refuses to run if there are uncommitted changes (tell the user which files and"
            " let them decide), and it fast-forwards when Overleaf is ahead." + tail
        )
        docs["overleaf-push.md"] = (
            "---\n"
            "description: Send local commits to Overleaf, after showing what would go\n"
            "---\n" + header +
            "1. Show the user what is about to go, running:\n\n"
            f"    git -C \"{dest}\" status --short --branch\n"
            f"    git -C \"{dest}\" log --oneline -5\n"
            "\n2. Ask the user to confirm before pushing.\n"
            "3. If they confirm, run:\n\n"
            f"    {call} --push\n"
            "\nIf the histories diverged, that creates a merge commit (still a forward step for"
            " Overleaf) - say so before running it." + tail
        )
    else:
        docs["overleaf-refresh.md"] = (
            "---\n"
            "description: Re-download this Overleaf project as a fresh .zip\n"
            "---\n" + header +
            "This copy came from a read-only link, so there is no git history: refreshing means"
            " downloading the project again (files are overwritten, local edits are lost).\n\n"
            "Before running it, list the files newer than the download and ask the user to"
            " confirm. Then run:\n\n"
            f"    {call} --zip\n" + tail
        )

    for name, text in docs.items():
        path = commands / name
        if path.exists():                      # never clobber a command that is already there
            continue
        path.write_text(text, encoding="utf-8")
        written.append(f".claude/commands/{name}")
    return written


def _install_launcher_quietly(dest: Path, explicit: str | None, strict: bool, **kwargs) -> dict:
    """install_launcher for the CLI: a cosmetic step must not sink the pull."""
    try:
        return install_launcher(dest, explicit, strict=strict, **kwargs)
    except OvError as exc:
        if strict:
            raise
        return {"launcher": "skipped", "launcher_files": 0, "claude_files": 0,
                "launcher_git_excluded": False, "launcher_note": str(exc).splitlines()[0]}


def install_launcher(dest: Path, explicit: str | None = None, *, link: str | None = None,
                     project_id: str | None = None, branch: str = "master",
                     route: str | None = None, strict: bool = True) -> dict:
    """Make the pulled project Claude-ready.

    - copies the double-click launchers into <dest>/launchers
    - writes <dest>/.claude/ovpull.json and a few /overleaf-* slash commands, so a
      Claude session started in this folder can be asked to check, pull or push
    - on a git clone both paths are added to .git/info/exclude: that file is local
      only, so the project's history is untouched, the tree stays clean and
      --update keeps working
    """
    src = launcher_source(explicit)
    target = dest / "launchers"
    if target.exists() and any(target.iterdir()):
        ours = any((target / name).is_file() for name in LAUNCHER_FILES)
        if not ours:
            if strict:
                raise OvError(f"{target} already exists and is not empty - left untouched")
            return {"launcher": "skipped", "launcher_files": 0, "claude_files": 0,
                    "launcher_git_excluded": False,
                    "launcher_note": f"{target} already exists and is not ours - left untouched"}
    target.mkdir(parents=True, exist_ok=True)
    for name in LAUNCHER_FILES:
        to = target / name
        shutil.copyfile(src / name, to)
        if name.endswith((".sh", ".command")):
            to.chmod(0o755)                      # double-clickable on macOS/Linux

    claude_files = _claude_context(dest, link, project_id, branch, route)

    excluded: list[str] = []
    if (dest / ".git").is_dir():
        wanted = ["launchers/", ".claude/"]
        exclude = dest / ".git" / "info" / "exclude"
        exclude.parent.mkdir(parents=True, exist_ok=True)
        text = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
        excluded = [w for w in wanted if w not in text.split()]
        if excluded:
            with exclude.open("a", encoding="utf-8") as fh:
                if text and not text.endswith("\n"):
                    fh.write("\n")
                fh.write("# added by ovpull --launcher: keep the tree clean for git pulls\n")
                for entry in excluded:
                    fh.write(f"{entry}\n")
    return {"launcher": str(target), "launcher_files": len(LAUNCHER_FILES),
            "claude_files": len(claude_files), "launcher_git_excluded": excluded or False}


# --------------------------------------------------------------------------
# put `ovpull` on PATH
# --------------------------------------------------------------------------

def bin_dir() -> Path:
    explicit = os.environ.get("OVPULL_BIN_DIR")
    if explicit:
        return Path(explicit).expanduser()
    if os.name == "nt":
        return Path(os.path.expandvars(r"%USERPROFILE%\.local\bin"))
    return Path("~/.local/bin").expanduser()


def on_path(directory: Path) -> bool:
    try:
        want = directory.resolve()
    except OSError:
        return False
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if not entry:
            continue
        try:
            if Path(entry).expanduser().resolve() == want:
                return True
        except OSError:
            continue
    return False


def path_hint(directory: Path) -> str:
    if os.name == "nt":
        return (f"{directory} is not on your PATH. Add it once, in PowerShell:\n"
                f"  [Environment]::SetEnvironmentVariable('Path',"
                f" [Environment]::GetEnvironmentVariable('Path','User') + ';{directory}', 'User')")
    shell = os.environ.get("SHELL", "/bin/sh")
    rc = "~/.zshrc" if shell.endswith("zsh") else "~/.bashrc"
    return (f"{directory} is not on your PATH. Add it to {rc}:\n"
            f'  export PATH="{directory}:$PATH"')


def _runs_python(command: list[str]) -> bool:
    try:
        probe = subprocess.run([*command, "--version"], capture_output=True, text=True,
                               timeout=30, check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    return probe.returncode == 0 and "python" in (probe.stdout + probe.stderr).lower()


def windows_python() -> str:
    """Pick the interpreter the Windows shim should call.

    Windows is full of python-shaped traps: the `python.exe` in WindowsApps is a
    Store alias (opens the Store when the app is absent) and scoop leaves shims
    behind after a package is removed. So every candidate is asked to answer
    `--version` first, and only a working one is written into the shim.
    """
    options: list[list[str]] = []
    py = shutil.which("py")
    if py:
        options.append([py, "-3"])                   # the official launcher, if present
    for name in ("python", "python3"):
        exe = shutil.which(name)
        if exe and "WindowsApps" not in exe:
            options.append([exe])
    for pattern in (r"C:\Python3*\python.exe",
                    r"%LOCALAPPDATA%\Programs\Python\Python3*\python.exe"):
        for hit in sorted(glob.glob(os.path.expandvars(pattern)), reverse=True):
            options.append([hit])
    alias = shutil.which("python")                    # last resort: the Store alias
    if alias:
        options.append([alias])
    for command in options:
        if _runs_python(command):
            return " ".join(f'"{part}"' if " " in part else part for part in command)
    return "python"


def install_command(directory: Path | None = None, overwrite: bool = False) -> dict:
    """Symlink (or, on Windows, shim) this script into a PATH folder."""
    me = Path(__file__).resolve()
    target_dir = directory or bin_dir()
    target_dir.mkdir(parents=True, exist_ok=True)

    if os.name == "nt":
        shim = target_dir / "ovpull.cmd"
        python = windows_python()
        payload = f'@echo off\r\n{python} "{me}" %*\r\n'
        if shim.exists() and not overwrite:
            current = shim.read_text(encoding="utf-8", errors="replace")
            if str(me) not in current:
                raise OvError(f"{shim} already exists and is not ours - remove it or pass --overwrite")
        with shim.open("w", encoding="utf-8", newline="") as fh:   # CRLF: write_text's
            fh.write(payload)                                     # newline= is 3.10+
    else:
        shim = target_dir / "ovpull"
        if shim.is_symlink() and shim.resolve() == me:
            pass                                   # already ours: idempotent
        elif shim.exists() and not overwrite:
            raise OvError(f"{shim} already exists and is not ours - remove it or pass --overwrite")
        else:
            if shim.is_symlink() or shim.exists():
                shim.unlink()
            try:
                shim.symlink_to(me)
            except OSError:                        # no symlink support: copy instead
                shutil.copyfile(me, shim)
        shim.chmod(0o755)

    staged = ""
    try:                                              # so `--launcher` works from anywhere
        src = launcher_source(None)
        if src.resolve() != data_dir().resolve():
            data_dir().mkdir(parents=True, exist_ok=True)
            for name in LAUNCHER_FILES:
                shutil.copyfile(src / name, data_dir() / name)
            staged = str(data_dir())
    except OvError:
        staged = ""                                   # no launchers around: fine, --launcher will say so

    ok = on_path(target_dir)
    return {"installed": str(shim), "runs": str(me), "bin_dir": str(target_dir),
            "launchers": staged or "not found next to the script (--launcher needs them)",
            "on_path": ok, "path_hint": "" if ok else path_hint(target_dir),
            "uninstall": "ovpull --uninstall"}


def uninstall_command(directory: Path | None = None) -> dict:
    target_dir = directory or bin_dir()
    removed = []
    for name in ("ovpull", "ovpull.cmd"):
        candidate = target_dir / name
        if candidate.is_symlink() or candidate.exists():
            candidate.unlink()
            removed.append(str(candidate))
    return {"removed": removed or "nothing found", "bin_dir": str(target_dir)}


# --------------------------------------------------------------------------
# windows: the 260-character path limit, and switching it off
# --------------------------------------------------------------------------

LONG_PATH_KEY = r"SYSTEM\CurrentControlSet\Control\FileSystem"
LONG_PATH_VALUE = "LongPathsEnabled"


def _winreg():
    import winreg
    return winreg


def git_long_paths() -> str:
    """Is git told to accept long paths? (`core.longpaths`, user level.)"""
    p = run_git(["config", "--global", "--get", "core.longpaths"], check=False)
    return p.stdout.strip() or "unset"


def long_paths_status() -> dict:
    """Whether the OS still refuses paths over 260 characters. Only Windows does:
    macOS and Linux have no such limit, and there is nothing to switch there."""
    if os.name != "nt":
        limit = "PATH_MAX 1024" if sys.platform == "darwin" else "PATH_MAX 4096"
        return {"platform": sys.platform, "supported": False, "enabled": None,
                "note": f"no 260-character limit to lift on this system ({limit})"}
    wr = _winreg()
    try:
        with wr.OpenKey(wr.HKEY_LOCAL_MACHINE, LONG_PATH_KEY) as key:
            value, _ = wr.QueryValueEx(key, LONG_PATH_VALUE)
        enabled = bool(value)
        note = "" if enabled else "processes still refuse paths over 260 characters"
    except FileNotFoundError:
        enabled = False
        note = "the value is absent, which Windows treats as off"
    except OSError as exc:
        enabled = None
        note = f"could not read the value: {exc}"
    return {"platform": "windows", "supported": True, "enabled": enabled,
            "git_longpaths": git_long_paths(), "note": note}


def _elevate_long_paths(value: int) -> None:
    """Change the machine-wide value with the user's consent: Windows shows a UAC
    prompt, and declining it is a clear no - we then fail instead of pretending."""
    args = (f'add "HKLM\\{LONG_PATH_KEY}" /v {LONG_PATH_VALUE} '
            f'/t REG_DWORD /d {value} /f')
    p = subprocess.run(
        ["powershell", "-NoProfile", "-Command",
         f"Start-Process reg.exe -Verb RunAs -Wait -ArgumentList '{args}'"],
        capture_output=True, text=True, check=False)
    if p.returncode != 0:
        raise OvError(
            "Windows did not allow the change (the UAC prompt was declined, or it failed).\n"
            f"  Run this in an elevated terminal instead:\n"
            f"    reg add \"HKLM\\{LONG_PATH_KEY}\" /v {LONG_PATH_VALUE} /t REG_DWORD /d {value} /f")


def set_long_paths(enabled: bool) -> dict:
    """Lift (or restore) the 260-character limit for this machine, and tell git."""
    if os.name != "nt":
        raise OvError("long paths are a Windows limit (260 characters) - nothing to switch "
                      "on this system")
    wr = _winreg()
    value = 1 if enabled else 0
    elevated = False
    try:
        with wr.OpenKey(wr.HKEY_LOCAL_MACHINE, LONG_PATH_KEY, 0, wr.KEY_SET_VALUE) as key:
            wr.SetValueEx(key, LONG_PATH_VALUE, 0, wr.REG_DWORD, value)
    except PermissionError:
        _elevate_long_paths(value)
        elevated = True

    state = long_paths_status()
    if state["enabled"] is not enabled:            # never claim a change that did not land
        raise OvError(f"the registry still reports LongPathsEnabled={state['enabled']}: "
                      "no change was applied")

    git_state = "unchanged"
    try:                                           # git keeps its own switch
        run_git(["config", "--global", "core.longpaths", "true" if enabled else "false"])
        git_state = "true" if enabled else "false"
    except OvError:
        git_state = "could not be set (is git installed?)"

    return {"platform": "windows", "supported": True, "enabled": enabled,
            "git_longpaths": git_state, "elevated": elevated,
            "note": "already-running programs keep the old limit until they restart"}


# --------------------------------------------------------------------------
# cli
# --------------------------------------------------------------------------

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        prog="ovpull",
        description="Pull an Overleaf project from a link (git route or anonymous .zip route).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Token: $OVERLEAF_GIT_TOKEN or ~/.config/ovpull/token (chmod 600).",
    )
    ap.add_argument("link", nargs="?", help="Overleaf link or project id")
    ap.add_argument("dest", nargs="?", default=None,
                    help="destination folder (git route: repo dir; zip route: parent folder)")
    ap.add_argument("-u", "--update", action="store_true", help="update an existing clone instead of cloning")
    ap.add_argument("--push", action="store_true", help="send local commits to Overleaf")
    ap.add_argument("--status", action="store_true", help="report local/remote state, change nothing")
    ap.add_argument("--zip", dest="force_zip", action="store_true", help="force the anonymous .zip route")
    ap.add_argument("--git", dest="force_git", action="store_true", help="force the git route")
    ap.add_argument("-b", "--branch", default=None,
                    help="Overleaf branch (default: the branch the project already uses)")
    ap.add_argument("-m", "--message", default=None, help="commit message for the sync commit")
    ap.add_argument("--user", default=os.environ.get("OVERLEAF_GIT_USER", "git"),
                    help="git username for git.overleaf.com (default: git)")
    ap.add_argument("--token-file", default=None, help="read the git token from this file")
    ap.add_argument("--launcher", dest="launcher", action="store_const", const="on",
                    default="default",
                    help="make the pulled project Claude-ready (default: on) - double-click "
                         "launchers plus /overleaf-status|pull|push commands for the session there")
    ap.add_argument("--no-launcher", dest="launcher", action="store_const", const="off",
                    help="pull the project and touch nothing else")
    ap.add_argument("--launcher-from", default=None,
                    help="directory holding the launcher scripts (default: ./launchers next to ovpull.py)")
    ap.add_argument("--install", action="store_true",
                    help="put `ovpull` on PATH so it runs from any directory")
    ap.add_argument("--uninstall", action="store_true", help="remove it again")
    ap.add_argument("--long-paths", action="store_true",
                    help="report whether this system still refuses paths over 260 characters")
    ap.add_argument("--long-paths-on", action="store_true",
                    help="lift that limit (Windows only; needs elevation, so expect a UAC prompt)")
    ap.add_argument("--long-paths-off", action="store_true",
                    help="put the 260-character limit back (Windows only)")
    ap.add_argument("--bin-dir", default=None,
                    help="where to install (default: ~/.local/bin, or "
                         "%%USERPROFILE%%\\.local\\bin on Windows)")
    ap.add_argument("--overwrite", action="store_true",
                    help="replace a file already sitting at that path")
    ap.add_argument("--print-url", action="store_true", help="print the git URL (no token) and exit")
    ap.add_argument("--json", action="store_true", help="machine-readable summary")
    ap.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    ap.add_argument("-q", "--quiet", action="store_true")
    args = ap.parse_args(argv)

    def emit(payload: dict) -> None:
        if args.json:
            print(json.dumps({k: v for k, v in payload.items() if not k.startswith("_")}))
        elif not args.quiet:
            for key, value in payload.items():
                if not key.startswith("_"):
                    log(f"{key}: {value}")

    def note(msg: str) -> None:
        """progress chatter - kept off stdout when the caller wants JSON."""
        print(msg, file=sys.stderr if args.json else sys.stdout, flush=True)

    try:
        where = Path(args.bin_dir).expanduser() if args.bin_dir else None
        if args.long_paths_on and args.long_paths_off:
            raise OvError("pick one: --long-paths-on or --long-paths-off")
        if args.long_paths_on or args.long_paths_off:
            emit(set_long_paths(args.long_paths_on))
            return 0
        if args.long_paths:
            emit(long_paths_status())
            return 0
        if args.install or args.uninstall:
            result = (install_command(where, overwrite=args.overwrite) if args.install
                      else uninstall_command(where))
            if result.get("path_hint"):
                note(result["path_hint"])
            emit({k: v for k, v in result.items() if v != ""})
            return 0
        if not args.link:
            raise OvError("no link given - run `ovpull <link>`, or `ovpull --install` to put it on PATH")

        info = parse_link(args.link)
        token = read_token(Path(args.token_file).expanduser() if args.token_file else token_file())

        if args.print_url:
            if not info["project_id"]:
                raise OvError("a read-only /read/<token> link has no git URL - use the project link")
            log(remote_url(info["project_id"], args.user))
            return 0

        use_zip = args.force_zip or (info["kind"] == "read" and not args.force_git)
        if use_zip:
            if args.status or args.push:
                raise OvError("--status/--push do not apply to the .zip route")
            dest_root = Path(args.dest).expanduser() if args.dest else Path.cwd()
            if not args.quiet:
                note(f"opening {info['url']} in a browser ...")
            result = zip_route(info["url"], dest_root)
            if args.launcher != "off":
                result.update(_install_launcher_quietly(
                    Path(result["dest"]), args.launcher_from, strict=args.launcher == "on",
                    link=info["url"], project_id=result["project_id"], route="zip"))
            emit(result)
            return 0

        if info["kind"] == "read":
            raise OvError("a /read/<token> link cannot be cloned with git - use the project link "
                           "or drop --git to take the .zip route")

        pid = info["project_id"]
        dest = Path(args.dest).expanduser() if args.dest else Path.cwd() / pid

        def branch_of() -> str:
            """-b, else the branch this copy syncs with, else Overleaf's old default."""
            if args.branch:
                return args.branch
            known = remotes(dest)
            remote = ("overleaf" if "overleaf" in known else
                      next((n for n, u in known.items() if u.rstrip("/").endswith(pid)), None))
            return current_branch(dest, remote) or "master"

        with Creds(token) as env:
            if not token and not args.quiet:
                note("! no git token found: $OVERLEAF_GIT_TOKEN or ~/.config/ovpull/token\n"
                     "! the git route is an Overleaf premium feature - grabbing the token needs one")
            if args.status:
                emit(git_status(dest, pid, branch_of(), args.user, env))
                return 0
            if args.update or (dest / ".git").exists():
                result = git_pull(dest, pid, branch_of(), args.user, env,
                                  push=args.push, message=args.message)
                if args.launcher != "off":
                    result.update(_install_launcher_quietly(
                        dest, args.launcher_from, strict=args.launcher == "on", link=info["url"],
                        project_id=pid, branch=branch_of(), route="git"))
                emit(result)
                return 0
            if args.push:
                raise OvError("--push needs an existing clone (or use --update)")
            if dest.exists() and any(dest.iterdir()):
                raise OvError(f"{dest} exists and is not empty - pick another destination or use --update")
            if not args.quiet:
                note(f"cloning {remote_url(pid, args.user)} -> {dest}")
            clone(pid, dest, args.user, env)
            result = {"route": "git", "action": "cloned", "dest": str(dest),
                      "project_id": pid, "branch": branch_of()}
            if args.launcher != "off":
                result.update(_install_launcher_quietly(
                    dest, args.launcher_from, strict=args.launcher == "on", link=info["url"],
                    project_id=pid, branch=branch_of(), route="git"))
            emit(result)
        return 0
    except OvError as exc:
        print(f"ovpull: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())

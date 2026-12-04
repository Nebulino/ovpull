#!/usr/bin/env python3
"""Smoke tests for ovpull: link parsing + the whole git sync logic against a
local bare repository that mimics Overleaf's fast-forward-only rule."""
import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
os.environ.setdefault("OVPULL_WEB_BASE", "https://www.overleaf.com")
# the suite must not depend on the machine's git identity: CI runners have none
os.environ.setdefault("GIT_AUTHOR_NAME", "ovpull tests")
os.environ.setdefault("GIT_AUTHOR_EMAIL", "tests@ovpull.invalid")
os.environ.setdefault("GIT_COMMITTER_NAME", "ovpull tests")
os.environ.setdefault("GIT_COMMITTER_EMAIL", "tests@ovpull.invalid")

import ovpull  # noqa: E402

PID = "6970f8756ffc675a957579fb"
FAILS = []


def check(label, cond, extra=""):
    print(("ok   " if cond else "FAIL ") + label + (f"  [{extra}]" if extra and not cond else ""))
    if not cond:
        FAILS.append(label)


def git(*args, cwd=None, check=True):
    p = subprocess.run(["git", *args], cwd=cwd, text=True, capture_output=True)
    if check and p.returncode:
        raise RuntimeError(f"git {' '.join(args)}: {p.stderr}")
    return p


def write(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


# ---------------------------------------------------------------- link parsing
print("== link parsing ==")
for link, kind, expected in [
    (f"https://www.overleaf.com/project/{PID}", "project", PID),
    (f"https://git.overleaf.com/{PID}", "project", PID),
    (f"  \"https://www.overleaf.com/project/{PID}#abc\"  ", "project", PID),
    (PID, "project", PID),
    ("https://www.overleaf.com/read/jpkfdbgsnbsj", "read", "jpkfdbgsnbsj"),
    ("https://www.overleaf.com/read/jpkfdbgsnbsj#0e7df0", "read", "jpkfdbgsnbsj"),
]:
    got = ovpull.parse_link(link)
    key = "project_id" if kind == "project" else "read_token"
    check(f"parse {link.strip()[:52]!r}", got["kind"] == kind and got[key] == expected, str(got))
try:
    ovpull.parse_link("https://example.com/hello")
    check("reject foreign url", False)
except ovpull.OvError:
    check("reject foreign url", True)

# ------------------------------------------------------------- git sync logic
print("\n== git route against a fast-forward-only 'Overleaf' ==")
tmp = Path(tempfile.mkdtemp(prefix="ovpull-test-"))
origin = tmp / "origin" / PID          # stands in for git.overleaf.com/<pid>
origin.mkdir(parents=True)
git("init", "--bare", "--initial-branch=master", str(origin))
# Overleaf only accepts a forward step - reproduce that rule
git("-C", str(origin), "config", "receive.denyNonFastForwards", "true")

# seed the "Overleaf" project with one commit (co-author edits in the web UI)
seed = tmp / "seed"
git("init", "--initial-branch=master", str(seed))
write(seed / "main.tex", "\\documentclass{article}\n\\begin{document}Hello\\end{document}\n")
git("-C", str(seed), "add", ".")
git("-C", str(seed), "-c", "user.email=a@b.c", "-c", "user.name=seed", "commit", "-qm", "Overleaf: initial")
coauthor = git("-C", str(seed), "rev-parse", "HEAD").stdout.strip()
git("-C", str(seed), "remote", "add", "origin", str(origin))
git("-C", str(seed), "push", "-q", "origin", "master")

# point ovpull at the fake host
os.environ["OVPULL_GIT_BASE"] = str(origin.parent)
os.environ["OVPULL_TOKEN_FILE"] = str(tmp / "no-token")

dest = tmp / "clone"
with ovpull.Creds(None) as env:
    ovpull.clone(PID, dest, "git", env)
check("clone creates the working copy", (dest / "main.tex").exists())

# 1. nothing to do
with ovpull.Creds(None) as env:
    st = ovpull.git_pull(dest, PID, "master", "git", env)
check("clean tree reports up-to-date", st["action"] == "up-to-date", st)

# 2. co-author pushes in the web editor -> we fast-forward
write(seed / "extra.tex", "co-author file\n")
git("-C", str(seed), "add", ".")
git("-C", str(seed), "-c", "user.email=a@b.c", "-c", "user.name=seed", "commit", "-qm", "Overleaf: co-author edit")
coauthor2 = git("-C", str(seed), "rev-parse", "HEAD").stdout.strip()
git("-C", str(seed), "push", "-q", "origin", "master")
with ovpull.Creds(None) as env:
    st = ovpull.git_pull(dest, PID, "master", "git", env)
check("fast-forwards onto the co-author commit",
      st["action"] == "fast-forwarded" and (dest / "extra.tex").exists()
      and ovpull.rev(dest, "HEAD") == coauthor2, st)

# 3. local commit -> plain fast-forward push
write(dest / "mine.tex", "my work\n")
git("-C", str(dest), "add", ".")
git("-C", str(dest), "-c", "user.email=m@x.y", "-c", "user.name=me", "commit", "-qm", "local work")
with ovpull.Creds(None) as env:
    st = ovpull.git_pull(dest, PID, "master", "git", env, push=True)
origin_head = git("-C", str(origin), "rev-parse", "master").stdout.strip()
remote_now = subprocess.run(["git", "ls-remote", str(origin), "master"], text=True,
                            capture_output=True).stdout.split()[0]
check("local commit reaches Overleaf by fast-forward",
      st["action"] == "pushed" and remote_now == origin_head, f"{st} remote={remote_now[:12]}")

# 4. both sides moved -> merge commit, still a forward step -> accepted
def seed_sync():
    """the web editor picks up whatever was just pushed to 'Overleaf'."""
    git("-C", str(seed), "fetch", "-q", "origin")
    git("-C", str(seed), "reset", "-q", "--hard", "origin/master")


seed_sync()
write(seed / "extra.tex", "co-author v2\n")
git("-C", str(seed), "add", ".")
git("-C", str(seed), "-c", "user.email=a@b.c", "-c", "user.name=seed", "commit", "-qm", "Overleaf: another edit")
git("-C", str(seed), "push", "-q", "origin", "master")
write(dest / "mine2.tex", "more local work\n")
git("-C", str(dest), "add", ".")
git("-C", str(dest), "-c", "user.email=m@x.y", "-c", "user.name=me", "commit", "-qm", "local work 2")
with ovpull.Creds(None) as env:
    st = ovpull.git_pull(dest, PID, "master", "git", env, push=True)
new_remote = subprocess.run(["git", "ls-remote", str(origin), "master"], text=True,
                            capture_output=True).stdout.split()[0]
check("diverged histories merge and push (fast-forward for Overleaf)",
      st["action"] == "merged-and-pushed"
      and subprocess.run(["git", "-C", str(origin), "merge-base", "--is-ancestor",
                          coauthor2, new_remote]).returncode == 0, st)

# 4b. the merge message must not need a Unix-only call: Windows has no os.uname
seed_sync()
write(seed / "extra2.tex", "co-author v3\n")
git("-C", str(seed), "add", ".")
git("-C", str(seed), "-c", "user.email=a@b.c", "-c", "user.name=seed",
    "commit", "-qm", "Overleaf: third edit")
git("-C", str(seed), "push", "-q", "origin", "master")
write(dest / "mine3.tex", "even more local work\n")
git("-C", str(dest), "add", ".")
git("-C", str(dest), "-c", "user.email=m@x.y", "-c", "user.name=me",
    "commit", "-qm", "local work 3")
saved_uname = getattr(os, "uname", None)
if saved_uname is not None:
    del os.uname                                  # what Windows looks like
try:
    with ovpull.Creds(None) as env:
        st = ovpull.git_pull(dest, PID, "master", "git", env, push=True)
    check("merging does not need os.uname (Windows has none)",
          st["action"] == "merged-and-pushed", str(st))
finally:
    if saved_uname is not None:
        os.uname = saved_uname

# 5. sanity: a plain non-fast-forward push is indeed refused by the fake Overleaf
seed_sync()
write(seed / "x.tex", "x\n")
git("-C", str(seed), "add", ".")
git("-C", str(seed), "-c", "user.email=a@b.c", "-c", "user.name=seed", "commit", "-qm", "web edit")
git("-C", str(seed), "push", "-q", "origin", "master")
write(dest / "mine3.tex", "third\n")
git("-C", str(dest), "add", ".")
git("-C", str(dest), "-c", "user.email=m@x.y", "-c", "user.name=me", "commit", "-qm", "local 3")
push = git("-C", str(dest), "push", str(origin), "HEAD:master", check=False)
check("(control) bare non-ff push is rejected by the fake Overleaf",
      push.returncode != 0 and re.search(r"reject|non-fast-forward|fetch first", push.stderr, re.I),
      push.stderr.strip()[:120])
with ovpull.Creds(None) as env:
    st = ovpull.git_pull(dest, PID, "master", "git", env, push=True)
check("ovpull recovers by merging", st["action"] == "merged-and-pushed", st)

# 6. dirty tree is refused rather than silently mangled
write(dest / "main.tex", "uncommitted\n")
try:
    with ovpull.Creds(None) as env:
        ovpull.git_pull(dest, PID, "master", "git", env)
    check("dirty working tree refused", False)
except ovpull.OvError as exc:
    check("dirty working tree refused", "uncommitted" in str(exc))

# 7. CLI: --print-url never leaks a token, read link without --git takes the zip route
check("--print-url", ovpull.main([f"https://www.overleaf.com/project/{PID}", "--print-url", "-q"]) == 0)
rc = ovpull.main(["https://www.overleaf.com/read/jpkfdbgsnbsj", "--git"])
check("read link + --git is rejected with a clear message", rc == 2)

# ------------------------------------------------------------ launcher install
print("\n== Claude launcher dropped into the pulled project ==")
dest2 = tmp / "clone-with-launcher"
rc = ovpull.main([f"https://www.overleaf.com/project/{PID}", str(dest2), "--launcher", "-q"])
check("CLI clones and installs the launchers", rc == 0
      and (dest2 / "launchers" / "launch-claude.sh").exists()
      and (dest2 / "launchers" / "launch-claude.bat").exists(), rc)
check("the shell launcher is executable",
      os.access(dest2 / "launchers" / "launch-claude.sh", os.X_OK))
check("install is listed in .git/info/exclude",
      "launchers/" in (dest2 / ".git" / "info" / "exclude").read_text().split())
clean = git("-C", str(dest2), "status", "--porcelain").stdout.strip() == ""
check("the git tree stays clean (so --update keeps working)", clean)
with ovpull.Creds(None) as env:
    st = ovpull.git_pull(dest2, PID, "master", "git", env)
check("--update still reports up-to-date afterwards", st["action"] == "up-to-date", st)
marker = json.loads((dest2 / ".claude" / "ovpull.json").read_text())
check("the .claude marker records this project",
      marker["project_id"] == PID and marker["route"] == "git" and marker["branch"] == "master"
      and Path(marker["project_dir"]) == dest2 and Path(marker["ovpull"]).is_file(), marker)
for name in ("overleaf-status.md", "overleaf-pull.md", "overleaf-push.md"):
    check(f".claude/commands/{name} written", (dest2 / ".claude" / "commands" / name).is_file())
push_md = (dest2 / ".claude" / "commands" / "overleaf-push.md").read_text()
check("the push command tells the session to ask first", "confirm" in push_md)
check("the push command carries the real invocation", "--push" in push_md and PID in push_md)

# run exactly what the generated command tells Claude to run
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    rc_status = ovpull.main([str(marker["link"]), str(dest2), "--status", "--json"])
check("the recorded command actually works",
      rc_status == 0 and json.loads(buf.getvalue().strip().splitlines()[-1])["action"] == "up-to-date",
      buf.getvalue())

# --status must never move anything, even when Overleaf is ahead
seed_sync()
write(seed / "late.tex", "late arrival\n")
git("-C", str(seed), "add", ".")
git("-C", str(seed), "-c", "user.email=a@b.c", "-c", "user.name=seed", "commit", "-qm", "web edit after status")
git("-C", str(seed), "push", "-q", "origin", "master")
head_before = ovpull.rev(dest2, "HEAD")
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    ovpull.main([str(marker["link"]), str(dest2), "--status", "--json"])
status = json.loads(buf.getvalue().strip().splitlines()[-1])
check("--status reports 'behind' without touching the copy",
      status["action"] == "behind" and ovpull.rev(dest2, "HEAD") == head_before, status)
check("...and says what to do about it", "update" in status.get("hint", ""))

print("\n== the launcher is on by default ==")
dest3 = tmp / "clone-default"
rc = ovpull.main([f"https://www.overleaf.com/project/{PID}", str(dest3), "-q"])
check("a plain pull installs the launchers too",
      rc == 0 and (dest3 / "launchers" / "launch-claude.sh").exists()
      and (dest3 / ".claude" / "commands" / "overleaf-push.md").is_file(), rc)
dest4 = tmp / "clone-bare"
rc = ovpull.main([f"https://www.overleaf.com/project/{PID}", str(dest4), "--no-launcher", "-q"])
check("--no-launcher leaves the project alone",
      rc == 0 and not (dest4 / "launchers").exists() and not (dest4 / ".claude").exists(), rc)

# somebody else's launchers/ folder must never be clobbered by the default path
foreign = tmp / "foreign"
(foreign / "launchers").mkdir(parents=True)
(foreign / "launchers" / "something-else.txt").write_text("not ours\n")
auto = ovpull._install_launcher_quietly(foreign, None, strict=False, link="https://x/read/t",
                                        project_id=PID, route="zip")
check("a foreign launchers/ is skipped, not clobbered",
      auto["launcher"] == "skipped" and (foreign / "launchers" / "something-else.txt").exists(), auto)
check("...and the reason is reported, not hidden", "already exists" in auto["launcher_note"], auto)
try:
    ovpull.install_launcher(foreign, strict=True)
    check("...but an explicit --launcher refuses instead", False)
except ovpull.OvError as exc:
    check("...but an explicit --launcher refuses instead", "already exists" in str(exc))

info = ovpull.install_launcher(dest2)              # our own copy: just refreshed
check("installing over our own launchers refreshes them",
      info["launcher_files"] == 4 and (dest2 / "launchers" / "launch-claude.sh").exists(), info)
try:
    ovpull.install_launcher(dest2, explicit=str(tmp / "nowhere"))
    check("missing launcher source gives a clear error", False)
except ovpull.OvError as exc:
    check("missing launcher source gives a clear error", "not found" in str(exc))

# ---------------------------------------------------------------- PATH install
print("\n== putting `ovpull` on PATH ==")
bindir = tmp / "bin"
res = ovpull.install_command(bindir)
shim = Path(res["installed"])
check("install creates the command", shim.exists() and os.access(shim, os.X_OK), res)
if os.name != "nt":
    check("it points at this script", shim.is_symlink() and shim.resolve() == Path(ovpull.__file__).resolve())
out = subprocess.run(([str(shim)] if os.name != "nt" else ["cmd", "/c", str(shim)])
                     + ["--print-url", f"https://www.overleaf.com/project/{PID}"],
                     text=True, capture_output=True)
check("the installed command actually runs", out.returncode == 0 and PID in out.stdout, out.stderr)
check("installing twice is harmless", Path(ovpull.install_command(bindir)["installed"]) == shim)
other = tmp / "bin2"
other.mkdir()
(other / ("ovpull.cmd" if os.name == "nt" else "ovpull")).write_text("not ours\n")
try:
    ovpull.install_command(other)
    check("a foreign file at that path is refused", False)
except ovpull.OvError as exc:
    check("a foreign file at that path is refused", "already exists" in str(exc))
check("--overwrite replaces it",
      Path(ovpull.install_command(other, overwrite=True)["installed"]).exists())
check("uninstall removes the command",
      ovpull.uninstall_command(bindir)["removed"] != "nothing found" and not shim.exists())
check("no link and no --install is a clear error", ovpull.main([]) == 2)

# --install stages the launchers too, so --launcher works from anywhere
staged = tmp / "staged"
os.environ["OVPULL_DATA_DIR"] = str(staged)
try:
    info = ovpull.install_command(tmp / "bin3")
    check("--install stages the launcher scripts", info["launchers"] == str(staged)
          and (staged / "launch-claude.sh").exists(), info)
    saved_file = ovpull.__file__
    saved_bundled = ovpull.bundled_launchers
    ovpull.__file__ = str(tmp / "elsewhere" / "ovpull.py")   # pretend no launchers next to us
    ovpull.bundled_launchers = lambda *a, **k: None          # and none inside an installed package
    try:
        found = ovpull.launcher_source()
    finally:
        ovpull.__file__ = saved_file
        ovpull.bundled_launchers = saved_bundled
    check("they are found with no launchers next to the script", Path(found) == staged, found)
finally:
    os.environ.pop("OVPULL_DATA_DIR", None)

# the one command a fresh clone runs (POSIX: install.sh is a shell script)
if os.name != "nt":
    os.environ["OVPULL_DATA_DIR"] = str(tmp / "staged2")
    try:
        sh_out = subprocess.run(["bash", str(HERE / "install.sh"), "--bin-dir", str(tmp / "shbin")],
                                text=True, capture_output=True)
    finally:
        os.environ.pop("OVPULL_DATA_DIR", None)
    check("install.sh installs the command in one go",
          sh_out.returncode == 0 and (tmp / "shbin" / "ovpull").exists(), sh_out.stderr[-300:])
else:
    print("skipped install.sh (a POSIX script; Windows uses install.ps1)")

print("\n== --help ==")
helped = subprocess.run([sys.executable, str(HERE / "ovpull.py"), "--help"], text=True,
                        capture_output=True)
check("--help exits 0 and mentions the install flag",
      helped.returncode == 0 and "--install" in helped.stdout, helped.stderr[-300:])

print("\n== choosing the interpreter for the Windows shim ==")
if os.name == "nt":
    real = ovpull.windows_python()                   # the runner has a real launcher
    check("a real `py` launcher is found on Windows", "py" in real.lower(), real)
else:
    wbin = tmp / "winbin"
    wbin.mkdir()
    broken = wbin / "python3"
    broken.write_text("#!/bin/sh\nexit 1\n")         # a stale scoop-style shim
    broken.chmod(0o755)
    launcher = wbin / "py"
    launcher.write_text('#!/bin/sh\n[ "$1" = "-3" ] && shift\n[ "$1" = "--version" ] && echo "Python 3.12.9"\n')
    launcher.chmod(0o755)
    saved = os.environ.get("PATH", "")
    try:
        os.environ["PATH"] = str(wbin)                # only these exist for the probe
        picked = ovpull.windows_python()
    finally:
        os.environ["PATH"] = saved
    check("a working py -3 wins over a broken shim", picked.endswith("-3") and "py" in picked, picked)
    launcher.unlink()                                # only the broken shim is left
    try:
        os.environ["PATH"] = str(wbin)
        picked = ovpull.windows_python()
    finally:
        os.environ["PATH"] = saved
    check("nothing usable falls back to plain `python`", picked == "python", picked)

print("\n== picking a python that has playwright ==")
if os.name != "nt":
    fakebin = tmp / "pybin"
    fakebin.mkdir()
    fake = fakebin / "python3.14"
    fake.write_text('#!/bin/sh\nexit 0\n')                   # says yes to every probe
    fake.chmod(0o755)
    saved_path = os.environ.get("PATH", "")
    try:
        os.environ["PATH"] = f"{fakebin}{os.pathsep}{saved_path}"
        check("finds another interpreter on PATH", ovpull.python_with_playwright() == str(fake))
    finally:
        os.environ["PATH"] = saved_path
else:
    print("skipped the fake-interpreter probe (it needs POSIX shell scripts)")
os.environ["OVPULL_PYTHON"] = "/opt/forced/python"
check("OVPULL_PYTHON wins over detection", ovpull.python_with_playwright() == "/opt/forced/python")
del os.environ["OVPULL_PYTHON"]

print("\n== default branch: a project on `main` is not on `master` ==")
PID2 = "6970f8756ffc675a957579fc"
main_origin = tmp / "mainorigin" / PID2
main_origin.mkdir(parents=True)
git("init", "--bare", "--initial-branch=main", str(main_origin))
seedm = tmp / "seedmain"
git("init", "--initial-branch=main", str(seedm))
write(seedm / "paper.tex", "x\n")
git("-C", str(seedm), "add", ".")
git("-C", str(seedm), "-c", "user.email=a@b.c", "-c", "user.name=seed",
    "commit", "-qm", "Overleaf: initial")
git("-C", str(seedm), "remote", "add", "origin", str(main_origin))
git("-C", str(seedm), "push", "-q", "origin", "main")
saved_base = os.environ.get("OVPULL_GIT_BASE")
os.environ["OVPULL_GIT_BASE"] = str(main_origin.parent)
destm = tmp / "clonemain"
with ovpull.Creds(None) as env:
    ovpull.clone(PID2, destm, "git", env)
check("current_branch reads the clone's branch",
      ovpull.current_branch(destm) == "main", str(ovpull.current_branch(destm)))
check("current_branch is None outside a repo",
      ovpull.current_branch(tmp / "not-a-repo") is None)
with ovpull.Creds(None) as env:
    st = ovpull.git_pull(destm, PID2, ovpull.current_branch(destm) or "master", "git", env)
check("sync works on a main-branch project", st["action"] == "up-to-date", str(st))
assumed_wrong = False
with ovpull.Creds(None) as env:
    try:
        ovpull.git_pull(destm, PID2, "master", "git", env)
    except ovpull.OvError:
        assumed_wrong = True
check("...while assuming master still fails (the bug this guards)", assumed_wrong)
git("-C", str(destm), "checkout", "-q", "-b", "feature")
check("a local branch with no upstream syncs its base",
      ovpull.current_branch(destm, "overleaf") == "main",
      str(ovpull.current_branch(destm, "overleaf")))
git("-C", str(destm), "checkout", "-q", "main")
if saved_base is None:
    del os.environ["OVPULL_GIT_BASE"]
else:
    os.environ["OVPULL_GIT_BASE"] = saved_base

print("\n== launchers shipped with the package ==")
prefix = tmp / "prefix"
bundled = prefix / "share" / "ovpull" / "launchers"
bundled.mkdir(parents=True)
for name in ovpull.LAUNCHER_FILES:
    write(bundled / name, "#!/bin/sh\n")
check("a wheel data-files copy is found",
      ovpull.bundled_launchers([prefix]) == bundled, str(ovpull.bundled_launchers([prefix])))
check("an empty prefix has nothing to offer",
      ovpull.bundled_launchers([tmp / "no-such-prefix"]) is None)
(bundled / "launch-claude.bat").unlink()
check("a partial copy is ignored, not half-used",
      ovpull.bundled_launchers([prefix]) is None)
pyproject_text = (HERE / "pyproject.toml").read_text(encoding="utf-8")
check("pyproject ships them as wheel data",
      "share/ovpull/launchers" in pyproject_text and "launch-claude.sh" in pyproject_text)

print("\n== windows long paths ==")
lp = ovpull.long_paths_status()
if os.name == "nt":
    check("status reads the registry",
          lp["supported"] is True and lp["enabled"] in (True, False), str(lp))
else:
    check("status says this system has no such limit",
          lp["supported"] is False and lp["enabled"] is None
          and "no 260-character limit" in lp["note"], str(lp))
    refused = False
    try:
        ovpull.set_long_paths(True)
    except ovpull.OvError:
        refused = True
    check("setting it off Windows refuses instead of lying", refused)
buf = io.StringIO()
try:
    with contextlib.redirect_stdout(buf):
        code = ovpull.main(["--long-paths"])
except SystemExit as exc:
    code = exc.code
check("--long-paths needs no link and exits 0", code == 0, str(code))
check("--long-paths prints the platform", "platform:" in buf.getvalue(), buf.getvalue()[:80])
err = io.StringIO()
try:
    with contextlib.redirect_stderr(err):
        code = ovpull.main(["--long-paths-on"])
except SystemExit as exc:
    code = exc.code
if os.name == "nt":
    check("--long-paths-on is wired on Windows", code in (0, 2), str(code))
else:
    check("--long-paths-on refuses off Windows",
          code == 2 and "Windows limit" in err.getvalue(), f"{code}: {err.getvalue()[:70]}")
err2 = io.StringIO()
try:
    with contextlib.redirect_stderr(err2):
        code = ovpull.main(["--long-paths-on", "--long-paths-off"])
except SystemExit as exc:
    code = exc.code
check("both setters at once is refused",
      code == 2 and "pick one" in err2.getvalue(), f"{code}: {err2.getvalue()[:60]}")

print("\n== version and changelog stay in step ==")
buf = io.StringIO()
try:
    with contextlib.redirect_stdout(buf):
        ovpull.main(["--version"])
except SystemExit as exc:
    check("--version exits 0", exc.code == 0, str(exc.code))
printed = buf.getvalue().strip()
check("--version prints the module version",
      printed == f"ovpull {ovpull.__version__}", printed)
changelog = (HERE / "CHANGELOG.md").read_text(encoding="utf-8")
versions = re.findall(r"^## \[(\d+\.\d+\.\d+)\]", changelog, re.MULTILINE)
check("the changelog has version headings", bool(versions), changelog[:40])
check("the newest changelog entry is the module version",
      bool(versions) and versions[0] == ovpull.__version__,
      f"{versions[:2]} vs {ovpull.__version__}")
pyproject = (HERE / "pyproject.toml").read_text(encoding="utf-8")
check("pyproject reads the version from the module",
      'dynamic = ["version"]' in pyproject and 'version = { attr = "ovpull.__version__" }' in pyproject)

print("\n== token: a bare file or an .env ==")
saved_tok = os.environ.pop("OVERLEAF_GIT_TOKEN", None)
tok = tmp / "tok"
write(tok, "olp_baretoken\n")
tok.chmod(0o600)
check("bare token file", ovpull.read_token(tok) == "olp_baretoken", str(ovpull.read_token(tok)))
envf = tmp / "overleaf.env"
write(envf, "# my token\nOTHER=1\nGIT_TOKEN=olp_fromenv\n")
envf.chmod(0o600)
check(".env GIT_TOKEN read", ovpull.read_token(envf) == "olp_fromenv",
      str(ovpull.read_token(envf)))
envq = tmp / "quoted.env"
write(envq, 'export OVERLEAF_GIT_TOKEN="olp_quoted"\n')
envq.chmod(0o600)
check("export + quotes", ovpull.read_token(envq) == "olp_quoted", str(ovpull.read_token(envq)))
envn = tmp / "nokey.env"
write(envn, "OVERLEAF_GIT_URL=https://git.overleaf.com\n")
envn.chmod(0o600)
check("no TOKEN key anywhere -> None", ovpull.read_token(envn) is None,
      str(ovpull.read_token(envn)))
os.environ["OVERLEAF_GIT_TOKEN"] = "olp_envwins"
check("$OVERLEAF_GIT_TOKEN still wins", ovpull.read_token(envf) == "olp_envwins")
if saved_tok is None:
    del os.environ["OVERLEAF_GIT_TOKEN"]
else:
    os.environ["OVERLEAF_GIT_TOKEN"] = saved_tok

print("\n== names: short, clean and extractable ==")
check("title suffix dropped",
      ovpull.slugify("Tesi di Laurea - Overleaf, Online LaTeX Editor") == "Tesi-di-Laurea",
      ovpull.slugify("Tesi di Laurea - Overleaf, Online LaTeX Editor"))
check("older suffix dropped too",
      ovpull.slugify("Paper - Online LaTeX Editor Overleaf") == "Paper",
      ovpull.slugify("Paper - Online LaTeX Editor Overleaf"))
check("percent-encoded label decoded",
      ovpull.slugify("Il%20mio%20progetto") == "Il-mio-progetto",
      ovpull.slugify("Il%20mio%20progetto"))
long_title = "Analisi e ottimizzazione delle prestazioni di un sistema distribuito " * 3
slug = ovpull.slugify(long_title)
check("long title capped", len(slug) <= ovpull.NAME_LIMIT, f"{len(slug)}: {slug}")
check("no dangling separator", not slug.endswith(("-", ".", "_")), slug)
check("emoji-only title still yields a name",
      ovpull.slugify("\U0001F40E") == "overleaf-project", ovpull.slugify("\U0001F40E"))
check("component keeps its extension",
      ovpull.fit_component("a" * 300 + ".tex", 40).endswith(".tex"),
      ovpull.fit_component("a" * 300 + ".tex", 40))
check("a normal path is left alone",
      ovpull.fit_path("sections/intro.tex") == "sections/intro.tex",
      ovpull.fit_path("sections/intro.tex"))

print("\n== zip route: a long name is shortened, never fatal ==")
zpath = tmp / "longnames.zip"
long_file = "capitolo-" + "molto-lungo-" * 20 + ".tex"          # over 255 bytes alone
long_dir = "sezione-" + "interminabile-" * 12
with zipfile.ZipFile(zpath, "w") as zf:
    zf.writestr("main.tex", "\\documentclass{article}")
    zf.writestr(f"{long_dir}/{long_file}", "\\section{x}")
    zf.writestr("../escape.txt", "nope")
res = ovpull.write_zip({"name": ovpull.slugify("Tesi " + "x" * 200), "title": "Tesi",
                        "project_id": PID, "size": zpath.stat().st_size,
                        "body": zpath.read_bytes()}, tmp / "longout")
root = Path(res["dest"])
files = sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())
check("every member extracted", res["files"] == 2, str(res))
check("the long name was shortened", res.get("renamed") == 1, str(res.get("_renamed_map")))
check("no component over the limit",
      all(len(part) <= ovpull.COMPONENT_LIMIT for f in files for part in f.split("/")),
      str(files))
check("no path over the budget",
      all(len(f) <= ovpull.PATH_LIMIT for f in files), str(files))
check("nothing escapes the pull folder",
      not (tmp / "longout" / "escape.txt").exists()
      and not (tmp / "escape.txt").exists() and res.get("skipped") == 1, str(files))
check("contents survive the rename",
      "\\documentclass{article}" in (root / "main.tex").read_text(encoding="utf-8")
      and any(f.endswith(".tex") and "/" in f for f in files), str(files))
check("folder name capped", len(root.name) <= ovpull.NAME_LIMIT, root.name)

print("\n== zip route (real Overleaf read link, needs network) ==")
if os.environ.get("OVPULL_TEST_ZIP") == "1":
    out = tmp / "zipout"
    res = ovpull.zip_route("https://www.overleaf.com/read/jpkfdbgsnbsj", out)
    tex = list(Path(res["dest"]).glob("*.tex"))
    check(f"downloaded and extracted {res['files']} files", res["files"] > 0 and tex,
          str(res))
    check("zip is a real archive", zipfile.is_zipfile(res["zip"]))
    launcher = ovpull.install_launcher(Path(res["dest"]), link="https://www.overleaf.com/read/jpkfdbgsnbsj",
                                       project_id=res["project_id"], route="zip")
    check("--launcher works on the zip route too",
          Path(launcher["launcher"], "launch-claude.sh").exists()
          and os.access(Path(launcher["launcher"], "launch-claude.sh"), os.X_OK))
    check("the zip route gets a refresh command, not a push one",
          Path(res["dest"], ".claude", "commands", "overleaf-refresh.md").is_file()
          and not Path(res["dest"], ".claude", "commands", "overleaf-push.md").exists())
else:
    print("skipped (set OVPULL_TEST_ZIP=1 to run against the network)")

print("\n" + ("ALL PASS" if not FAILS else f"{len(FAILS)} FAILED: {FAILS}"))
sys.exit(1 if FAILS else 0)

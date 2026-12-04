# Contributing to ovpull

Thanks for looking. This is a small tool with a small surface, so the rules are
short and mostly about not breaking the two things that matter: **names** and
**tokens**.

## Working on it

```sh
git clone https://github.com/Nebulino/ovpull
cd ovpull
python3 tests/test_ovpull.py        # must end with ALL PASS, offline
bash tests/test_launchers.sh        # or tests/test_launchers.ps1 on Windows
```

The git route needs nothing beyond Python 3.9+ and git. The anonymous `.zip` route
additionally needs Playwright (`pip install playwright`), but the suite exercises it
only with `OVPULL_TEST_ZIP=1`, so you do not need it to work on the code.

`ruff` and `mypy` are configured in `pyproject.toml` and run in CI:

```sh
ruff check .
mypy
```

## Adding a check

The suite is a plain script: `check(label, condition, extra)` prints `ok` or `FAIL`
and a final `ALL PASS`. There is no framework to learn and no fixture to register,
so a new behaviour means three lines next to the related ones, above the
network-gated section at the bottom.

Anything platform-specific must stay guarded (`if os.name != "nt":`), because CI
runs the same command on Linux, macOS and Windows.

## Rules that are not negotiable

- **Never rename a project's own content files.** A renamed `.tex` stops matching
  the `\input{}` or `\includegraphics{}` that pointed at it. Only the folder and
  archive names the tool invents may change, plus archive members that are
  pathologically over-long, and those must be reported as `renamed: N`.
- **Cap every name the tool invents.** A page title is not a filename.
- **No token anywhere it can be read**: not in `argv`, not in `.git/config`, not in
  a log line, not in a commit, not in an error message. If a change makes a token
  printable, the change is wrong.
- **Extraction stays inside the destination**: refuse `..` and absolute members.
- **A failed check is reported, not hidden.** Never turn a real failure into a
  friendly summary.

## Version and changelog

`__version__` in `ovpull.py` is the only copy of the version; `pyproject.toml` reads
it and the suite fails when `CHANGELOG.md`'s newest heading disagrees. A change that
a user can notice gets:

1. an entry in `CHANGELOG.md` (Keep a Changelog sections: Added / Changed / Fixed /
   Security),
2. a matching `__version__` bump (SemVer: breaking / feature / fix).

Both in the same commit.

## Reporting

- Bugs: open an issue with the form, including `ovpull --version` and the full
  output (replace any token with `olp_***`).
- Leaked token or anything else sensitive: `SECURITY.md`, never a public issue.
- By contributing you agree to the [Code of Conduct](CODE_OF_CONDUCT.md).

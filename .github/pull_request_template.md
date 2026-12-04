Thanks for the patch. A few things this project checks before merging.

- [ ] `python3 tests/test_ovpull.py` ends with `ALL PASS`, and the launcher tests
      too (`bash tests/test_launchers.sh`, or the `.ps1` on Windows).
- [ ] New behaviour has a check. The suite is a plain script with
      `check(label, condition, extra)`, no framework, so it is three lines.
- [ ] `CHANGELOG.md` has an entry, and `__version__` in `ovpull.py` matches its
      newest heading. The suite fails when they disagree.
- [ ] Names the tool invents are still capped, and nothing renames a project's own
      content files: a renamed `.tex` breaks the `\input{}` that pointed at it.
- [ ] Nothing prints a token, and no token reaches `.git/config`, `ps`, or a commit.

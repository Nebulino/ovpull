# Security

## Reporting

Report privately, through
[GitHub security advisories](https://github.com/Nebulino/ovpull/security/advisories/new),
not in a public issue. Please say which version (`ovpull --version`), the system and
the Python version, and how to reproduce it. Expect an answer within a week.

## What counts as a security issue here

- A token (`olp_…`) leaking into a log, `.git/config`, `ps`, a commit, or a
  `.zip`/`.claude` file written into a pulled project.
- An archive member escaping the destination folder (`../`, absolute paths), or a
  symlink written through a `.zip`.
- Anything that runs a command built from a remote project's data (file names,
  titles, the download's `Content-Disposition`).

## If a token leaked

Rotate first, investigate second: Overleaf → *Account Settings → Git Integration →
revoke and generate a new token*, then store the new one with `chmod 600` (or in
`$OVERLEAF_GIT_TOKEN`). A revoked token is worthless to whoever saw it; the file is
not. If the leak is in this project's code or logs, report it as above.

## Supported versions

The latest published version gets fixes. There are no backports to older releases,
so upgrade rather than ask for one.

# Contributing

## Setup
```sh
brew install gitleaks lefthook uv   # or your platform's equivalent
uv sync
scripts/install-hooks.sh            # unsets an old core.hooksPath=.githooks, then runs `lefthook install`
```
lefthook (`lefthook.yml`) is the one hook mechanism. It runs the public check on commit and on push, and the
commit-message check (`scripts/check_commit_msg.py`) on every commit.

## Dependencies and tests
Core dependencies are `mcp>=2.3,<3` and `typer`; `rich` is optional; the lease layer stays dependency-free. Add
another dependency only with a stated reason. Public packages are fully typed and checked with `uv run mypy`
(strict); protocol code stays in `cli_svckit._mcp`.

Test tiers: the default run (`uv run --locked --all-extras -q pytest -q`) is fast and in-process: SDK in-memory
transport, fakes, fake clocks, `tmp_path`; no processes, sockets, sleeps or network. Real stdio/HTTP tests carry
`@pytest.mark.integration` and run with `pytest -m integration`. Test files are `tests/<area>/test_<area>_*.py`
with unique basenames. A provider's own tests can use the conformance kit (`cli_svckit.conformance`).
`.devcontainer/` is the pinned image devx runs the suite in.
Docs examples are tested: a `json schema=<name>` block must validate against `src/cli_svckit/schemas/<name>.json`
and every `python` block must compile.

## Run checks in the devcontainer
Open the repo in the devcontainer (`.devcontainer/`: Python 3.14, uv). These are the unit and lint commands devx runs:

```sh
uv sync --locked --all-extras
uv run --locked --all-extras pytest -q
uv run --locked --all-extras ruff check
```

## Public-repo guard
Every commit and push runs `scripts/check-public.sh` through lefthook:

- **gitleaks** for secrets;
- **generic system-info patterns** (home paths, private and CGNAT IPs, email addresses other than
  example.com / GitHub noreply, Cloudflare Access domains);
- **your personal patterns**, read from `~/.config/public-check/patterns` (or `$PUBLIC_CHECK_PATTERNS`).
  Put your own names, domains and host names there, one extended regex per line. That file is never
  committed: a committed deny-list would itself be the leak.

The pre-push hook (`scripts/check-push.sh`) re-checks every pushed commit, so a commit made with `--no-verify` is still caught.
CI runs the same checks over the tree and the full history.

A false positive goes in `.public-check-allow` as a narrow regex with a comment explaining it.

## Commits
Commit messages follow [Conventional Commits 1.0](https://www.conventionalcommits.org/en/v1.0.0/):

```
type(scope)!: description
```

- **Types** (lowercase): `feat`, `fix`, `docs`, `style`, `refactor`, `perf`, `test`, `build`, `ci`, `chore`, `revert`.
  The type drives the release version: `fix` is a patch, `feat` a minor, a breaking change a major.
- **Scope** is optional, in parentheses, never empty: `fix(cli): handle empty input`.
- **Description**: exactly one space after the colon, not empty. A blank line separates the header from the body.
- **Breaking changes**: put `!` before the colon (`feat(api)!: drop the old name`) or a `BREAKING CHANGE:` footer.
  While the project is 0.x, a breaking change bumps the minor version.
- Examples: `feat: add a health probe`, `fix(coord): release the lease on error`, `docs: explain rollback`.
- Always allowed: merge commits, `fixup!` / `squash!` / `amend!` commits and git's own `Revert "..."` message.
- Dependabot uses the prefix `build(deps):`.
- Check by hand: `python3 scripts/check_commit_msg.py --title "feat: x"` (or pass a message file).

The lefthook `commit-msg` hook runs this check locally. The `commits` workflow checks every commit of a pull
request and the pull-request title (the squash-merge title becomes the commit).

Author with your GitHub noreply address (`git config user.email <id>+<login>@users.noreply.github.com`).

## Releases
A release is a tag. Only maintainers tag.

1. Commits land on main as Conventional Commits.
2. `uv run cz bump --get-next` prints the next version from the commits since the last `v*` tag;
   `uv run cz changelog --incremental` writes the new `CHANGELOG.md` section.
3. A `chore(release): vX.Y.Z` commit with that section lands on main, and an annotated tag `vX.Y.Z` on it is
   pushed (`git tag -a vX.Y.Z -m "vX.Y.Z"`, `git push origin vX.Y.Z`).
4. The `release` workflow builds from the tag, checks that the built sdist and wheel carry exactly `X.Y.Z`, and
   publishes to PyPI with Trusted Publishing (environment `pypi`, OIDC `id-token: write`, no stored token).
   Running the workflow with `workflow_dispatch` on an existing tag re-publishes it.
5. Rollback: yank the release on PyPI and pin the previous version. Never move or reuse a published tag.

The package version is never edited by hand: hatch-vcs reads it from the tag at build time, and
`cli_svckit.__version__` comes from the installed package metadata (`0.0.0+unknown` when the package is not
installed).

## Compatibility
The [compatibility policy](docs/compatibility.md) protects the contract schemas, the lease format and the Python
API against the previous release. Before opening a pull request, run:

```sh
git fetch --tags
uv run --locked python scripts/compat_check.py
uv run --locked --all-extras -q pytest -q tests/test_compat_schemas.py tests/test_compat_lease.py
```

The cross-version test needs `SVCKIT_PREV_SRC` (see the policy page).

An allowed breaking change to the Python API (while 0.x) bumps the MINOR version and adds a `### Breaking` heading
listing it to the top `CHANGELOG.md` section. Contract and lease breakages need a new contract major or `"v": 2`
instead; see the policy page.

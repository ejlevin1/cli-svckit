#!/usr/bin/env bash
# Prepare for devx's managed pytest runner (it runs `uv run --no-sync`): install the locked extras. A checkout
# with no usable git metadata gets a placeholder version, which hatch-vcs needs to build the project.
set -euo pipefail
if ! git rev-parse --git-dir >/dev/null 2>&1; then export SETUPTOOLS_SCM_PRETEND_VERSION_FOR_CLI_SVCKIT=0.0.0; fi
uv sync --locked --all-extras

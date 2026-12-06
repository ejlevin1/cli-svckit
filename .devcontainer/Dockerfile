# Pinned image in which devx (and contributors) run the cli-svckit test suite.
# Every tool is pinned: the Python patch tag and the uv version.
FROM python:3.14.10-slim-bookworm AS suite

ARG UV_VERSION=0.13.9

RUN apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates procps \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir "uv==${UV_VERSION}"

# Tests use git in temp repos; the version comes from git tags (hatch-vcs).
RUN git config --system user.name "devcontainer" \
    && git config --system user.email "devcontainer@example.com" \
    && git config --system init.defaultBranch main \
    && git config --system --add safe.directory '*'

# uv never downloads a Python: it uses the image's 3.14.
ENV UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON_PREFERENCE=only-system

RUN useradd --create-home --uid 1000 --shell /bin/bash dev \
    # The runner mounts a volume on the venv dir; it must pre-exist owned by dev or uv sync fails.
    && mkdir -p /workspaces/cli-svckit/.venv \
    && chown -R dev:dev /workspaces

USER dev
WORKDIR /workspaces

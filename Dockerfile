FROM python:3.14-slim-trixie

# Metadata OCI
LABEL maintainer="maksimtech <github@maksimtech.com>"
LABEL org.opencontainers.image.title="ReleaseRadar"
LABEL org.opencontainers.image.description="GitHub repo lifecycle tracker — from issue open to release published"
LABEL org.opencontainers.image.source="https://github.com/maksimtech/releaseradar"
LABEL org.opencontainers.image.licenses="MIT"

# System packages, upgraded at build time: a Debian fix reaches the image
# through a rebuild and nobody has to chase it. Nothing is added: the CLI and
# the MCP server need Python alone.
RUN apt-get update && \
    apt-get upgrade -y && \
    apt-get clean && \
    rm -rf /var/lib/apt/lists/*

# Python environment
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Where the package comes from:
#   local (default, CI) → the code in this repository
#   pypi                → releaseradar==RELEASERADAR_VERSION from the index
ARG RELEASERADAR_SOURCE=local
ARG RELEASERADAR_VERSION=

# Upgrade pip: the copy in the base image has known CVEs.
RUN pip install --no-cache-dir --root-user-action=ignore -U pip

COPY pyproject.toml uv.lock README.md LICENSE /app/build/
COPY releaseradar/ /app/build/releaseradar/

# The dependencies are uv.lock's, on both branches: `uv export` writes them with
# their hashes, pip installs that list with `--require-hashes`, and releaseradar
# goes in after them with `--no-deps`. The ranges in pyproject.toml used to be
# resolved here on the day of the build, and the image of 2026.9 carried 21 of its
# 38 dependencies at another version than the lock's, which holds them under the
# 14-day rule: cryptography 51 among them, a major release the lock has not taken.
# `pip check` stops the build if the lock does not satisfy the releaseradar
# installed: to rebuild an old release from PyPI, build from its tag, whose lock
# goes with it.
#
# `--extra mcp` on the export: the extra is optional on PyPI, where a cron job
# running `releaseradar sync` wants none of the MCP SDK, and present in the image,
# where `docker run -i … mcp` has to be a working server. It is asked for there,
# once, because an extra on an install with `--no-deps` brings nothing.
#
# uv comes from its own image, pinned to a release and its digest, as a bind mount:
# it runs for the export and is in no layer of this image.
#
# `--only-binary :all:` on every install, so nothing is compiled while building this
# image: it is built for amd64 and arm64, and a dependency without an aarch64 wheel
# would be compiled under QEMU. Both branches used to retry without the flag, for a
# reason nobody had recorded; with the dependencies from the lock and releaseradar a
# pure-Python wheel installed with `--no-deps`, the retry could only install the
# same wheel again.
RUN --mount=from=ghcr.io/astral-sh/uv:0.13.9@sha256:d3b601f0c7b118bc1753febf7c41cc80981df678445e0254284eecf84db79a7d,source=/uv,target=/usr/local/bin/uv \
    uv export --frozen --no-dev --no-emit-project --no-header --extra mcp --format requirements.txt --project /app/build -o /app/build/requirements.txt && \
    pip install --no-cache-dir --root-user-action=ignore --only-binary :all: --require-hashes -r /app/build/requirements.txt && \
    case "${RELEASERADAR_SOURCE}" in \
        local) pip wheel --no-deps --no-cache-dir --wheel-dir /app/wheel /app/build && \
               pip install --no-cache-dir --root-user-action=ignore --only-binary :all: --no-deps /app/wheel/*.whl ;; \
        pypi) test -n "${RELEASERADAR_VERSION}" || { echo "RELEASERADAR_VERSION is required with RELEASERADAR_SOURCE=pypi" >&2; exit 1; } && \
              pip install --no-cache-dir --root-user-action=ignore --only-binary :all: --no-deps "releaseradar==${RELEASERADAR_VERSION}" ;; \
        *) echo "RELEASERADAR_SOURCE must be 'local' or 'pypi'" >&2; exit 1 ;; \
    esac && \
    pip check && \
    rm -rf /app/build /app/wheel

# Remove pip: the runtime does not need it, and the packages vendored inside it
# carry CVEs that no pin of ours can reach.
RUN pip uninstall pip -y --root-user-action=ignore

# A non-root user to run as
RUN useradd -m -u 1000 releaseradar && \
    mkdir -p /home/releaseradar/.releaseradar && \
    chown -R releaseradar:releaseradar /home/releaseradar

USER releaseradar

# SQLite state DB lives here
VOLUME ["/home/releaseradar/.releaseradar"]
WORKDIR /home/releaseradar/.releaseradar

# `releaseradar track owner/repo`, `releaseradar sync`, or — with `-i` — the
# MCP server: `docker run -i -v …:/home/releaseradar/.releaseradar maksimtech/releaseradar mcp`
ENTRYPOINT ["releaseradar"]
CMD ["--help"]

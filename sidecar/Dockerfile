# The bundled Go binaries (cosign, compose, buildx) are built from source
# below rather than downloaded: the upstream release binaries are built with
# an older Go and carry fixable HIGH findings (stdlib, golang.org/x/net,
# moby/go-archive) that the Trivy scans report. Building them here puts them on
# a current Go toolchain, and Dependabot keeps that base image current.
#
# Each tool is pinned by tag AND commit: the build fails if the tag no longer
# points at the expected commit. Bump both deliberately. The `go get` lines
# raise single modules above the upstream go.mod to versions with fixed
# advisories; the downloads are verified against sum.golang.org. On a tool
# bump, drop every override the new go.mod already meets (go get would
# otherwise downgrade a module that upstream has moved past).
#
# The stage runs on the build platform and cross-compiles (CGO off), so
# multi-arch builds do not compile under emulation. Git-mode installs build
# this image locally: the first build takes a few minutes longer.
#
# Base images are pinned by tag AND digest (the multi-arch index digest, from
# `docker buildx imagetools inspect <tag>`). Dependabot's docker ecosystem
# updates both together; on a manual bump replace both.
FROM --platform=$BUILDPLATFORM golang:1.27.5-trixie@sha256:9e90ede802d84ae4c908cea5ebd9751386bd5c925d94e51c45b38844341e4e50 AS gotools
ARG TARGETOS TARGETARCH
ENV CGO_ENABLED=0 GOFLAGS=-trimpath GOTOOLCHAIN=local
WORKDIR /src
# fetch <repo> <tag> <commit>: shallow clone at the tag, check the commit.
RUN printf '%s\n' '#!/bin/sh' 'set -eu' \
      'dir="/src/${1#*/}"' \
      'git -c advice.detachedHead=false clone -q --depth 1 --branch "$2" "https://github.com/$1.git" "$dir"' \
      'actual=$(git -C "$dir" rev-parse HEAD)' \
      '[ "$actual" = "$3" ] || { echo "$1 $2 is $actual, expected $3" >&2; exit 1; }' \
      > /usr/local/bin/fetch \
    && chmod +x /usr/local/bin/fetch && mkdir /out

# cosign verifies release image signatures in image update mode
# (NODEGLOW_UPDATE_MODE=image, see image_update.py).
RUN fetch sigstore/cosign v3.1.7 b885999ed48e497e2d8992e9bb89a3b69eedf687 \
    && cd cosign \
    && GOOS=$TARGETOS GOARCH=$TARGETARCH go build \
       -ldflags "-s -w -buildid= -X sigs.k8s.io/release-utils/version.gitVersion=v3.1.7 -X sigs.k8s.io/release-utils/version.gitCommit=b885999ed48e497e2d8992e9bb89a3b69eedf687" \
       -o /out/cosign ./cmd/cosign

RUN fetch docker/compose v5.8.1 60046ef6022f64924562cb01806aaee0353ea5a1 \
    && cd compose \
    && go get golang.org/x/net@v0.64.0 \
    && GOOS=$TARGETOS GOARCH=$TARGETARCH go build \
       -ldflags "-s -w -X github.com/docker/compose/v5/internal.Version=v5.8.1" \
       -o /out/docker-compose ./cmd

# buildx: the backend image uses a named build context (ee/), which the
# classic builder rejects. buildx vendors its modules, hence `go mod vendor`.
RUN fetch docker/buildx v0.39.1 334b63fe2bb0f0e89a8fd067704a0d113f57ec25 \
    && cd buildx \
    && go get golang.org/x/net@v0.64.0 github.com/moby/go-archive@v0.3.0 \
    && go mod vendor \
    && GOOS=$TARGETOS GOARCH=$TARGETARCH go build \
       -ldflags "-s -w -X github.com/docker/buildx/version.Version=v0.39.1 -X github.com/docker/buildx/version.Revision=334b63fe2bb0f0e89a8fd067704a0d113f57ec25 -X github.com/docker/buildx/version.Package=github.com/docker/buildx" \
       -o /out/docker-buildx ./cmd/buildx

# ── Release deploy files ─────────────────────────────────────────────────────
# The release workflow passes a named build context "deploy" holding
# deploy/docker-compose.yml (= docker-compose.release.yml) and
# deploy/clickhouse/*, which replaces this stage. The image-mode updater copies
# them into the installation directory on update, so a release can change its
# compose file and the files are covered by the image signature. A plain
# `docker build sidecar/` (git-mode installs) gets this empty stage instead.
FROM python:3.15-slim@sha256:0f67aa500f18586fe4e9bb124c4431661e28e5254fddab76027fc8b8fc751b8a AS deploy
RUN mkdir -p /deploy

FROM python:3.15-slim@sha256:0f67aa500f18586fe4e9bb124c4431661e28e5254fddab76027fc8b8fc751b8a

# Docker CLI (the CLI-only static archive). The build fails unless the archive
# matches the pinned SHA-256 for its architecture. On a version bump take the
# new values from the `.sha256` file next to each archive on
# download.docker.com/linux/static/stable/<arch>/ and update all three ARGs.
ARG DOCKER_CLI_VERSION=29.10.2
ARG DOCKER_CLI_SHA256_X86_64=dad5400a24569ff4c5e2c37365016d1e77923fbcd28889af17016c5789c529f4
ARG DOCKER_CLI_SHA256_AARCH64=c3d7cb4ea087a2259ff8f472a19d23ba09446a2f680ae0be8fa1ff6a5959e02b
RUN apt-get update && apt-get install -y --no-install-recommends \
        git ca-certificates curl \
    && arch="$(uname -m)" \
    && case "$arch" in \
         x86_64) sha="$DOCKER_CLI_SHA256_X86_64" ;; \
         aarch64) sha="$DOCKER_CLI_SHA256_AARCH64" ;; \
         *) echo "no docker CLI checksum pinned for $arch" >&2; exit 1 ;; \
       esac \
    && curl -fsSL -o /tmp/docker-cli.tgz \
       "https://download.docker.com/linux/static/stable/$arch/docker-cli_${DOCKER_CLI_VERSION}.tgz" \
    && echo "$sha  /tmp/docker-cli.tgz" | sha256sum -c - \
    && tar xzf /tmp/docker-cli.tgz --strip-components=1 -C /usr/local/bin bin/docker \
    && rm /tmp/docker-cli.tgz \
    && apt-get purge -y curl && apt-get autoremove -y \
    && rm -rf /var/lib/apt/lists/*

# The updater uses only the Python standard library. pip and its vendored
# packages (an old setuptools) are not needed at runtime and only add findings.
RUN python -m pip uninstall -y --root-user-action=ignore pip

COPY --from=gotools /out/docker-compose /out/docker-buildx /usr/local/lib/docker/cli-plugins/
COPY --from=gotools /out/cosign /usr/local/bin/cosign
# Fail the image build, not the first update.
RUN docker compose version && docker buildx version && cosign version >/dev/null

# NOTE: Runs as root — required for Docker socket access and git operations.
# The sidecar is not exposed to external traffic (internal network only).

WORKDIR /app
COPY update-server.py orchestrator.py image_update.py ./
COPY --from=deploy /deploy /app/deploy

EXPOSE 9100
CMD ["python", "update-server.py"]

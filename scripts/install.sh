#!/bin/sh
# Nodeglow installer — install or upgrade a release installation.
#
#   Online (pulls signed images from GHCR):
#     curl -fsSLO https://github.com/jubacCH/Nodeglow/releases/latest/download/install.sh
#     sudo sh install.sh                      # latest release
#     sudo sh install.sh --version 1.2.0      # a specific release
#
#   Offline / air-gapped (images from a bundle, no network needed):
#     sudo sh install.sh --offline nodeglow-1.2.0-offline-amd64.tar.gz
#
# Running it again on an existing installation upgrades it: the database is
# dumped first, .env is kept (only NODEGLOW_VERSION changes), the release's
# compose file and ClickHouse config are replaced.
#
# Full documentation: docs/INSTALL.md. POSIX sh; keep it shellcheck-clean.

set -eu

REPO_SLUG="${NODEGLOW_REPO:-jubacCH/Nodeglow}"
DEFAULT_REGISTRY="ghcr.io/jubacch"
BACKEND_IMAGE="nodeglow-backend"
CERT_IDENTITY_RE='^https://github\.com/jubacCH/Nodeglow/\.github/workflows/release\.yml@refs/tags/v.*$'
OIDC_ISSUER="https://token.actions.githubusercontent.com"

INSTALL_DIR="/opt/nodeglow"
VERSION=""
OFFLINE_BUNDLE=""
REGISTRY=""
VERIFY="auto"        # auto | require | skip
ASSUME_YES=0
NO_START=0
FORCE=0

WORK_DIR=""
SRC_DIR=""
UPGRADE=0
CURRENT_VERSION=""

# ── Output ───────────────────────────────────────────────────────────────────

if [ -t 1 ]; then
    C_BOLD=$(printf '\033[1m'); C_RED=$(printf '\033[31m'); C_YEL=$(printf '\033[33m')
    C_GRN=$(printf '\033[32m'); C_OFF=$(printf '\033[0m')
else
    C_BOLD=""; C_RED=""; C_YEL=""; C_GRN=""; C_OFF=""
fi

info() { printf '%s==>%s %s\n' "$C_BOLD" "$C_OFF" "$*"; }
ok()   { printf '%s ok%s %s\n' "$C_GRN" "$C_OFF" "$*"; }
warn() { printf '%swarning:%s %s\n' "$C_YEL" "$C_OFF" "$*" >&2; }
die()  { printf '%serror:%s %s\n' "$C_RED" "$C_OFF" "$*" >&2; exit 1; }

usage() {
    cat <<'EOF'
Usage: install.sh [options]

  --version X.Y.Z        release to install (default: the latest release)
  --dir PATH             installation directory (default: /opt/nodeglow)
  --offline BUNDLE       install from an offline bundle (.tar.gz), no network
  --registry HOST/ORG    pull from a mirror instead of ghcr.io/jubacch
  --require-signature    fail unless cosign can verify the release signatures
  --skip-signature       do not verify signatures even if cosign is installed
  --force                allow installing an older version over a newer one
  --no-start             prepare everything, do not start the stack
  -y, --yes              do not ask for confirmation
  -h, --help             this help
EOF
}

# ── Helpers ──────────────────────────────────────────────────────────────────

have() { command -v "$1" >/dev/null 2>&1; }

cleanup() {
    clickhouse_keep_running
    clickhouse_interrupted
    if [ -n "$WORK_DIR" ] && [ -d "$WORK_DIR" ]; then
        rm -rf "$WORK_DIR"
    fi
}

confirm() {
    [ "$ASSUME_YES" = 1 ] && return 0
    if [ ! -t 0 ]; then
        # Piped into sh: no terminal to ask. Proceed, the summary was printed.
        return 0
    fi
    printf '%s [y/N] ' "$1"
    read -r answer || answer=""
    case "$answer" in
        y|Y|yes|YES) return 0 ;;
        *) die "aborted" ;;
    esac
}

random_hex() {
    # $1 = number of random bytes
    if have openssl; then
        openssl rand -hex "$1"
    else
        od -An -N"$1" -tx1 /dev/urandom | tr -d ' \n'
    fi
}

sha256_of() {
    if have sha256sum; then
        sha256sum "$1" | awk '{print $1}'
    else
        shasum -a 256 "$1" | awk '{print $1}'
    fi
}

# check_sum SUMS_FILE DIR NAME — the line for NAME in SUMS_FILE must match DIR/NAME
check_sum() {
    expected=$(awk -v n="$3" '{f=$2; sub(/^\*/, "", f); if (f == n) print $1}' "$1" | head -n1)
    [ -n "$expected" ] || die "$3 is not listed in $(basename "$1")"
    actual=$(sha256_of "$2/$3")
    [ "$expected" = "$actual" ] || die "checksum mismatch for $3 (expected $expected, got $actual)"
}

# check_all_sums DIR — every line of DIR/SHA256SUMS must match
check_all_sums() {
    [ -f "$1/SHA256SUMS" ] || die "no SHA256SUMS in $1"
    if have sha256sum; then
        (cd "$1" && sha256sum -c --quiet SHA256SUMS) || die "bundle contents do not match SHA256SUMS"
    else
        (cd "$1" && shasum -a 256 -c --quiet SHA256SUMS) || die "bundle contents do not match SHA256SUMS"
    fi
}

fetch() {
    # fetch URL DEST
    if have curl; then
        curl -fsSL --retry 3 -o "$2" "$1"
    elif have wget; then
        wget -q -O "$2" "$1"
    else
        die "need curl or wget to download $1"
    fi
}

# version_ge A B — true if A >= B (X.Y.Z, a -suffix sorts below the release)
version_ge() {
    awk -v a="$1" -v b="$2" 'BEGIN {
        na = split(a, pa, "-"); nb = split(b, pb, "-")
        split(pa[1], x, "."); split(pb[1], y, ".")
        for (i = 1; i <= 3; i++) {
            if (x[i] + 0 > y[i] + 0) exit 0
            if (x[i] + 0 < y[i] + 0) exit 1
        }
        if (na == 1 && nb > 1) exit 0
        if (na > 1 && nb == 1) exit 1
        exit (pa[2] >= pb[2]) ? 0 : 1
    }'
}

env_get() {
    # env_get FILE KEY — last assignment wins, quotes stripped
    [ -f "$1" ] || return 0
    sed -n "s/^[[:space:]]*\(export[[:space:]]\{1,\}\)\{0,1\}$2=//p" "$1" | tail -n1 \
        | sed -e 's/^"\(.*\)"$/\1/' -e "s/^'\(.*\)'$/\1/"
}

env_set() {
    # env_set FILE KEY VALUE — replace (deduplicated) or append, keep the rest
    tmp="$1.tmp.$$"
    awk -v k="$2" -v v="$3" '
        BEGIN { done = 0 }
        {
            line = $0; sub(/^[ \t]*export[ \t]+/, "", line)
            if (index(line, k "=") == 1) {
                if (!done) { print k "=" v; done = 1 }
                next
            }
            print
        }
        END { if (!done) print k "=" v }
    ' "$1" > "$tmp"
    chmod 600 "$tmp"
    mv "$tmp" "$1"
}

env_unset() {
    # env_unset FILE KEY — drop every assignment of KEY, keep the rest
    tmp="$1.tmp.$$"
    awk -v k="$2" '
        { line = $0; sub(/^[ \t]*(export[ \t]+)?/, "", line) }
        index(line, k "=") != 1 { print }
    ' "$1" > "$tmp"
    chmod 600 "$tmp"
    mv "$tmp" "$1"
}

dc() {
    # An explicit -f disables compose's automatic override merge; keep it.
    if [ -f "$INSTALL_DIR/docker-compose.override.yml" ]; then
        docker compose --project-directory "$INSTALL_DIR" -f "$INSTALL_DIR/docker-compose.yml" \
            -f "$INSTALL_DIR/docker-compose.override.yml" "$@"
    else
        docker compose --project-directory "$INSTALL_DIR" -f "$INSTALL_DIR/docker-compose.yml" "$@"
    fi
}

# ── ClickHouse versions ──────────────────────────────────────────────────────
# ClickHouse upgrades from one LTS release to the next: data last opened by
# 24.8 must be opened by 25.3, 25.8 and 26.3 before 26.8 starts on it, and it
# can never go back to an older version. LTS releases are YY.3 and YY.8.

CH_CONTAINER=""
CH_FROM=""            # newest version that may have opened the data, e.g. 24.8
CH_FROM_IMAGE=""
CH_TO=""
CH_TO_IMAGE=""
CH_STEPS=""           # images to start once in between, oldest first
CH_FROM_GOOD=""       # image of CH_FROM: where ClickHouse stays if nothing was started
CH_REOPEN=0           # 1: CH_FROM comes from the record and is started once more
CH_MOVE=0             # 1: ClickHouse must be moved (data or stopped container behind)
CH_UNSTARTED=0        # 1: the new compose file is in place, but no version was started yet
CH_WALKING=0          # 1: the walk started a version on the data, ClickHouse is not on CH_TO yet
CH_HELD=""            # during the walk: image of the newest version started on the data
# Progress of a walk, next to the compose file (the updater uses the same
# file): the newest version started on the data, written before each start.
# Removed when ClickHouse answers on the new version.
CH_MARKER=".clickhouse-data-version"
CH_STEP_LABEL="org.nodeglow.clickhouse-step-of"
CH_FROM_26_3_FILE="access/masking_policies.list"
CH_GUARDED_FROM="24.8"  # the version 2.0.0 ran: data no 26.3 has opened is moved from there
CH_WAIT_TRIES=450    # 2 s apart: how long a ClickHouse server may take to answer

ch_version() {
    # ch_version IMAGE → "26.8" for ...clickhouse-server:26.8-alpine, else empty
    tag=${1##*:}
    [ "$tag" != "$1" ] || return 0
    ver=${tag%%-*}
    major=${ver%%.*}
    minor=${ver#*.}
    minor=${minor%%.*}
    case "$major" in ''|*[!0-9]*) return 0 ;; esac
    case "$minor" in ''|*[!0-9]*) return 0 ;; esac
    printf '%s.%s\n' "$major" "$minor"
}

ch_code() {
    # ch_code 26.8 → 2608 (comparable)
    printf '%d\n' $(( ${1%%.*} * 100 + ${1#*.} ))
}

ch_image_at() {
    # ch_image_at IMAGE 25.3 → the same reference at another version, suffix
    # kept; a patch part (26.8.3.1-alpine) belongs to that release only.
    repo=${1%:*}
    tag=${1##*:}
    rest=${tag#"$(ch_version "$1")"}
    while :; do
        case "$rest" in
            .[0-9]*) rest=${rest#.}; rest=${rest#"${rest%%[!0-9]*}"} ;;
            *) break ;;
        esac
    done
    printf '%s:%s%s\n' "$repo" "$2" "$rest"
}

ch_lts_between() {
    # ch_lts_between 24.8 26.8 → 25.3 25.8 26.3 (strictly between, oldest first)
    from=$(ch_code "$1"); to=$(ch_code "$2")
    year=${1%%.*}
    while [ "$year" -le "${2%%.*}" ]; do
        for minor in 3 8; do
            code=$((year * 100 + minor))
            if [ "$code" -gt "$from" ] && [ "$code" -lt "$to" ]; then
                printf '%s.%s\n' "$year" "$minor"
            fi
        done
        year=$((year + 1))
    done
}

ch_compose_image() {
    # ch_compose_image FILE → the clickhouse-server image the file names
    sed -n 's/^[[:space:]]*image:[[:space:]]*["'\'']\{0,1\}\([^"'\''[:space:]]*clickhouse-server:[^"'\''[:space:]]*\).*/\1/p' \
        "$1" 2>/dev/null | head -n1
}

clickhouse_data_left() {
    # What holds ClickHouse data although there is no ClickHouse container,
    # e.g. after `docker compose down`, which keeps the volume. Empty if
    # nothing; anything it cannot rule out counts as data.
    src=$(sed -n 's|^[[:space:]]*-[[:space:]]*["'\'']\{0,1\}\([^:"'\''[:space:]]*\):/var/lib/clickhouse.*|\1|p' \
        "$INSTALL_DIR/docker-compose.yml" 2>/dev/null | head -n1)
    [ -n "$src" ] || return 0
    case "$src" in
        /*|.*|~*)
            dir=$src
            case "$dir" in /*) ;; *) dir="$INSTALL_DIR/$dir" ;; esac
            if [ -e "$dir" ]; then
                if ! entries=$(ls -A "$dir" 2>/dev/null) || [ -n "$entries" ]; then
                    printf 'host path %s\n' "$src"
                fi
            fi
            return 0 ;;
    esac
    # The project name compose gives the volume; the first "name" of the
    # rendered file, pretty-printed or not.
    project=$(dc config --format json 2>/dev/null | tr -d '\n' \
        | sed -n 's/^[[:space:]]*{[[:space:]]*"name":[[:space:]]*"\([^"]*\)".*/\1/p')
    if [ -z "$project" ]; then
        printf 'volume %s, whose compose project cannot be read\n' "$src"
        return 0
    fi
    if ! vols=$(docker volume ls -q --filter "label=com.docker.compose.project=$project" \
            --filter "label=com.docker.compose.volume=$src" 2>/dev/null); then
        printf 'volume %s_%s, which docker cannot list\n' "$project" "$src"
        return 0
    fi
    if [ -n "$vols" ]; then
        printf 'volume %s\n' "$(printf '%s\n' "$vols" | head -n1)"
    elif docker volume inspect "${project}_$src" >/dev/null 2>&1; then
        printf 'volume %s_%s\n' "$project" "$src"
    fi
}

clickhouse_no_container() {
    # No ClickHouse container, so nothing answers which version last opened
    # the data: the record of a walk says it, else the compose file in place.
    # If that is not the release's version and the data is still there,
    # refuse before anything changes; a fresh volume starts on CH_TO.
    installed_image=$(ch_compose_image "$INSTALL_DIR/docker-compose.yml")
    data_version=$(ch_version "$installed_image")
    marked=""
    if [ -f "$INSTALL_DIR/$CH_MARKER" ]; then
        marked=$(sed -n '1s/^\([0-9][0-9]*\.[0-9][0-9]*\)[[:space:]]*$/\1/p' "$INSTALL_DIR/$CH_MARKER")
        [ -n "$marked" ] \
            || die "$INSTALL_DIR/$CH_MARKER does not hold a ClickHouse version; nothing was changed"
        data_version=$marked
    fi
    [ "$data_version" != "$CH_TO" ] || return 0
    data=$(clickhouse_data_left)
    [ -n "$data" ] || return 0
    if [ -n "$data_version" ] && [ "$(ch_code "$CH_TO")" -lt "$(ch_code "$data_version")" ]; then
        die "this release runs ClickHouse $CH_TO, but the data ($data) was last opened by $data_version. ClickHouse cannot go back to an older version; nothing was changed"
    fi
    hint=""
    if [ -n "$marked" ] && [ "$(ch_version "$installed_image")" != "$marked" ]; then
        hint=" (the record $CH_MARKER says $marked: first set the clickhouse image in docker-compose.yml to $(ch_image_at "$CH_TO_IMAGE" "$marked"))"
    fi
    die "there is no ClickHouse container, but its data is kept ($data), so install.sh cannot tell which version last opened it. Start ClickHouse on the version the data is on$hint: cd $INSTALL_DIR && docker compose up -d --no-deps clickhouse. Then run install.sh again to move it to $CH_TO; nothing was changed"
}

clickhouse_data_before_26_3() {
    # True if the data of $CH_CONTAINER exists and no ClickHouse 26.3 or newer
    # has opened it: those create $CH_FROM_26_3_FILE when they start, 24.8 to
    # 25.8 do not (the same check as the guard in the compose files).
    rc=0
    docker run --rm --network none --volumes-from "$CH_CONTAINER" --entrypoint /bin/sh \
        "$CH_FROM_IMAGE" -c "cd /var/lib/clickhouse && [ -d metadata ] || exit 11; [ -e $CH_FROM_26_3_FILE ] && exit 11; exit 10" \
        >/dev/null 2>&1 || rc=$?
    case "$rc" in
        10) return 0 ;;
        11) return 1 ;;
    esac
    die "ClickHouse does not answer and its data cannot be looked into (docker run exited with $rc) to tell which version last opened it; nothing was changed"
}

clickhouse_plan() {
    # Before anything changes: which ClickHouse runs now, which the release
    # wants, and the LTS versions in between. Refuses a downgrade.
    CH_TO_IMAGE=$(ch_compose_image "$SRC_DIR/docker-compose.yml")
    CH_TO=$(ch_version "$CH_TO_IMAGE")
    CH_CONTAINER=$(dc ps -a -q clickhouse 2>/dev/null | head -n1 || true)
    [ -n "$CH_TO" ] || return 0
    if [ -z "$CH_CONTAINER" ]; then
        clickhouse_no_container
        return 0
    fi
    CH_FROM_IMAGE=$(docker inspect -f '{{.Config.Image}}' "$CH_CONTAINER" 2>/dev/null || true)
    CH_FROM=$(docker exec "$CH_CONTAINER" clickhouse-client --query 'SELECT version()' 2>/dev/null \
        | sed -n 's/^\([0-9][0-9]*\.[0-9][0-9]*\).*/\1/p' || true)
    image_from=$(ch_version "$CH_FROM_IMAGE")
    CH_REOPEN=0
    if [ -z "$CH_FROM" ]; then
        # Not running: the container's image, or the record of an earlier
        # walk if that is not older (the steps run in throwaway containers).
        # The record names the newest version started on the data; nothing
        # confirms that it finished opening it, so it is started once more.
        CH_FROM=$image_from
        marked=""
        if [ -f "$INSTALL_DIR/$CH_MARKER" ]; then
            marked=$(sed -n '1s/^\([0-9][0-9]*\.[0-9][0-9]*\)[[:space:]]*$/\1/p' "$INSTALL_DIR/$CH_MARKER")
            [ -n "$marked" ] \
                || die "$INSTALL_DIR/$CH_MARKER does not hold a ClickHouse version; nothing was changed"
        fi
        if [ -n "$CH_FROM" ] && [ "$(ch_code "$CH_FROM")" -ge 2603 ] \
            && { [ -z "$marked" ] || [ "$(ch_code "$marked")" -le 2603 ]; } \
            && clickhouse_data_before_26_3; then
            # The guard of the compose file keeps this ClickHouse off data
            # that no 26.3 or newer has opened: an older install.sh or a
            # plain `docker compose up -d` recreated the container without
            # the walk, or while a walk was interrupted. The record, if any,
            # names the newest version started on the data and is started
            # once more; without one it is 2.0.0's 24.8.
            if [ -n "$marked" ]; then
                CH_FROM=$marked
                CH_REOPEN=1
            else
                CH_FROM=$CH_GUARDED_FROM
            fi
            info "ClickHouse $image_from has not opened the data, which no 26.3 or newer has opened either; moving it from $CH_FROM"
        elif [ -n "$marked" ] && { [ -z "$CH_FROM" ] || [ "$(ch_code "$marked")" -ge "$(ch_code "$CH_FROM")" ]; }; then
            CH_FROM=$marked
            CH_REOPEN=1
        fi
    fi
    [ -n "$CH_FROM" ] \
        || die "cannot tell which ClickHouse version runs ($CH_FROM_IMAGE); nothing was changed"
    if [ "$(ch_code "$CH_TO")" -lt "$(ch_code "$CH_FROM")" ]; then
        die "this release runs ClickHouse $CH_TO, but the data was last opened by $CH_FROM. ClickHouse cannot go back to an older version; nothing was changed"
    fi
    if [ "$CH_FROM" = "$image_from" ]; then
        CH_FROM_GOOD=$CH_FROM_IMAGE
    else
        CH_FROM_GOOD=$(ch_image_at "$CH_TO_IMAGE" "$CH_FROM")
    fi
    CH_STEPS=""
    if [ "$CH_REOPEN" = 1 ] && [ "$(ch_code "$CH_FROM")" -lt "$(ch_code "$CH_TO")" ]; then
        CH_STEPS=" $(ch_image_at "$CH_TO_IMAGE" "$CH_FROM")"
    fi
    for v in $(ch_lts_between "$CH_FROM" "$CH_TO"); do
        CH_STEPS="$CH_STEPS $(ch_image_at "$CH_TO_IMAGE" "$v")"
    done
    CH_MOVE=0
    if [ "$CH_FROM" != "$CH_TO" ] \
        || { [ -n "$image_from" ] && [ "$(ch_code "$image_from")" -lt "$(ch_code "$CH_TO")" ]; }; then
        CH_MOVE=1
    fi
    [ "$CH_MOVE" = 1 ] || return 0
    info "ClickHouse $CH_FROM -> $CH_TO, starting each LTS release in between once:${CH_STEPS:- none}"
    if [ -n "$OFFLINE_BUNDLE" ]; then
        for image in $CH_STEPS; do
            grep -q "^$image " "$SRC_DIR/images.txt" 2>/dev/null \
                || docker image inspect "$image" >/dev/null 2>&1 \
                || die "the bundle does not contain $image, needed to move ClickHouse from $CH_FROM to $CH_TO one LTS at a time; docker load it and retry — nothing was changed"
        done
    fi
}

clickhouse_pull() {
    # Online: pull the in-between images before anything changes.
    [ -n "$CH_STEPS" ] && [ -z "$OFFLINE_BUNDLE" ] || return 0
    for image in $CH_STEPS; do
        docker pull --quiet "$image" >/dev/null \
            || die "could not pull $image, needed to move ClickHouse from $CH_FROM to $CH_TO one LTS at a time — nothing was changed"
    done
}

clickhouse_arm() {
    # Before the new compose file lands: until the walk starts a version on
    # the data, any exit pins the compose file back (clickhouse_keep_running).
    if [ "$CH_MOVE" = 1 ]; then CH_UNSTARTED=1; fi
}

clickhouse_start_once() {
    # clickhouse_start_once IMAGE VERSION: start IMAGE on the data of the
    # (stopped) ClickHouse container until it answers, then stop it again.
    name="nodeglow-clickhouse-step-$2"
    docker rm -f "$name" >/dev/null 2>&1 || true
    # No network: the step only needs `docker exec`, and the throwaway
    # server must not serve the data to anything on a bridge.
    docker run -d --name "$name" --network none --label "$CH_STEP_LABEL=$CH_CONTAINER" \
        --volumes-from "$CH_CONTAINER" "$1" >/dev/null \
        || return 1
    i=0
    while [ $i -lt "$CH_WAIT_TRIES" ]; do
        got=$(docker exec "$name" clickhouse-client --query 'SELECT version()' 2>/dev/null || true)
        case "$got" in
            "$2".*)
                # Remove it even if the stop fails: it must not keep the data open.
                stopped=0
                docker stop -t 120 "$name" >/dev/null || stopped=1
                docker rm -f "$name" >/dev/null || return 1
                return $stopped ;;
        esac
        case "$(docker inspect -f '{{.State.Status}}' "$name" 2>/dev/null)" in
            exited|dead) break ;;
        esac
        sleep 2
        i=$((i + 1))
    done
    docker logs --tail 15 "$name" >&2 2>&1 || true
    docker rm -f "$name" >/dev/null 2>&1 || true
    return 1
}

pin_clickhouse() {
    # pin_clickhouse IMAGE: point the compose file's ClickHouse image at IMAGE;
    # fails if the file does not name CH_TO_IMAGE on an image: line.
    grep -q "^[[:space:]]*image:[[:space:]]*[\"']\{0,1\}$CH_TO_IMAGE" "$INSTALL_DIR/docker-compose.yml" \
        || return 1
    sed "s|^\([[:space:]]*image:[[:space:]]*[\"']\{0,1\}\)$CH_TO_IMAGE|\1$1|" \
        "$INSTALL_DIR/docker-compose.yml" > "$WORK_DIR/compose.pinned" \
        && cat "$WORK_DIR/compose.pinned" > "$INSTALL_DIR/docker-compose.yml"
}

clickhouse_remove_steps() {
    # Step containers an interrupted run left on the data must not keep it open.
    ids=$(docker ps -a -q --filter "label=$CH_STEP_LABEL=$CH_CONTAINER") \
        || die "could not list earlier ClickHouse step containers"
    for id in $ids; do
        info "ClickHouse: removing step container $id of an interrupted run"
        docker stop -t 120 "$id" >/dev/null 2>&1 || true
        docker rm -f "$id" >/dev/null \
            || die "could not remove ClickHouse step container $id, which may still use the data"
    done
}

clickhouse_mark() {
    # clickhouse_mark 25.8: record that 25.8 is started on the data (before
    # it starts: a server may change the data before it answers)
    printf '%s\n' "$1" > "$INSTALL_DIR/$CH_MARKER.tmp" \
        && mv "$INSTALL_DIR/$CH_MARKER.tmp" "$INSTALL_DIR/$CH_MARKER"
}

clickhouse_listed() {
    # Prints the ClickHouse container id, nothing if there is none; fails if
    # docker cannot list it, asked three times (a failed step often comes
    # with a failing daemon).
    tries=0
    while :; do
        if listed=$(dc ps -a -q clickhouse 2>/dev/null); then
            printf '%s\n' "$listed" | head -n1
            return 0
        fi
        tries=$((tries + 1))
        [ $tries -lt 3 ] || return 1
        sleep 5
    done
}

# A 2.0.0 install.sh copies this file over itself while it runs and then
# reads on at byte 23897, which must be the "}" closing is_deploy_dir
# below: a lone "}" is a syntax error, so nothing else runs. Edits above
# move it; test_install_self_update.py fails then. Adjust this padding:
#------------------------------------------------------------------------------------------------
#------------------------------------------------------------------------------------------------
#------------------------------------------------------------------------------------------------
#------------------------------------------------------------------------------------------------
#------------------------------------------------------------------------------------------------
#------------------------------------------------------------------------------------------------
#------------------------------------------------------------------------------------------------
#------------------------------------------------------------------------------------------------
#------------------------------------------------------------------------------------------------
#------------------------------------------------------------------------------------------------
#------------------------------------------------------------------------------------------------
#------------------------------------------------------------------------------------------------
#----------------------------------------------------------------------
is_deploy_dir() {
    [ -f "$1/VERSION" ] && [ -f "$1/docker-compose.yml" ] && [ -f "$1/clickhouse/config.xml" ] \
        && [ -f "$1/clickhouse/init.sql" ]
}

clickhouse_hold() {
    # clickhouse_hold IMAGE MESSAGE: after a failure in the walk, nothing
    # older than IMAGE (the newest version started on the data) may run on it
    # again, even if IMAGE is the one that failed. Pin it, start ClickHouse
    # on it and stop with MESSAGE and the next step.
    CH_WALKING=0
    v=$(ch_version "$1")
    # Someone else (a parallel `docker compose up -d`) recreated ClickHouse
    # meanwhile, on the compose file's CH_TO: pinning lower would start an
    # older version on data CH_TO may have opened. Only a different container
    # that docker lists counts: if it cannot list it, pin IMAGE (never newer
    # than the data) and start nothing.
    if ! now=$(clickhouse_listed); then
        if [ "$1" != "$CH_TO_IMAGE" ] && ! pin_clickhouse "$1"; then
            die "$2. Docker cannot list the ClickHouse container and docker-compose.yml could not be changed: set its clickhouse image to $1 by hand, never older. Do NOT run docker compose up -d until docker compose ps -a clickhouse works again, then run install.sh again. Report the logs"
        fi
        die "$2. Docker cannot list the ClickHouse container, so ClickHouse was not started again; docker-compose.yml pins $1, the newest version started on the data. Do NOT run docker compose up -d until cd $INSTALL_DIR && docker compose ps -a clickhouse works again and shows which image ClickHouse runs: if it runs $CH_TO_IMAGE, set docker-compose.yml to that; otherwise run install.sh again. It continues from $v and never starts an older version"
    fi
    if [ -n "$now" ] && [ "$now" != "$CH_CONTAINER" ]; then
        die "$2. The ClickHouse container was recreated meanwhile; docker-compose.yml stays at $CH_TO_IMAGE and nothing else was started. Check docker compose ps clickhouse and docker compose logs clickhouse. Report the logs"
    fi
    if [ "$1" != "$CH_TO_IMAGE" ] && ! pin_clickhouse "$1"; then
        die "$2. ClickHouse $v is the newest version started on the data, but docker-compose.yml could not be changed: set its clickhouse image to $1 by hand, never older, then run: cd $INSTALL_DIR && docker compose up -d clickhouse. Report the logs"
    fi
    dc up -d --no-deps clickhouse >/dev/null 2>&1 \
        || die "$2. docker-compose.yml pins $1, the newest version started on the data, but ClickHouse did not start on it: check cd $INSTALL_DIR && docker compose logs clickhouse. Report the logs"
    die "$2. ClickHouse is starting on $1, the newest version started on the data, and docker-compose.yml pins it. Check docker compose logs clickhouse, fix the cause, then run install.sh again: it continues from $v and never starts an older version"
}

clickhouse_keep_running() {
    # On exit: if the new compose file is in place but no version was started
    # on the data yet (a failed pull, stop or step clean-up), the compose file
    # must not name CH_TO: the next `docker compose up -d` would start it on
    # data the LTS releases in between have not opened. Pin it to the version
    # the data is on; running install.sh again continues the move.
    [ "$CH_UNSTARTED" = 1 ] || return 0
    CH_UNSTARTED=0
    [ "$CH_FROM_GOOD" != "$CH_TO_IMAGE" ] || return 0
    # Stopped before the new compose file landed: nothing to undo.
    grep -q "^[[:space:]]*image:[[:space:]]*[\"']\{0,1\}$CH_TO_IMAGE" "$INSTALL_DIR/docker-compose.yml" 2>/dev/null \
        || return 0
    if pin_clickhouse "$CH_FROM_GOOD"; then
        printf '%s\n' "ClickHouse stays on $CH_FROM_GOOD, the version the data is on: docker-compose.yml pins it. Fix the cause above, then run install.sh again to continue the move to $CH_TO." >&2
    else
        printf '%s\n' "warning: docker-compose.yml names ClickHouse $CH_TO_IMAGE, but the data is still on $CH_FROM. Set its clickhouse image to $CH_FROM_GOOD by hand before any docker compose up, then run install.sh again." >&2
    fi
}

clickhouse_interrupted() {
    # On exit during the walk without clickhouse_hold (a lost SSH session,
    # Ctrl-C): the same rule, without starting anything. No step server may
    # stay on the data, and the compose file must name CH_HELD, the newest
    # version started on it, so that a plain `docker compose up -d` cannot
    # start CH_TO on data an LTS release in between has not opened.
    [ "$CH_WALKING" = 1 ] || return 0
    CH_WALKING=0
    held_v=$(ch_version "$CH_HELD")
    if [ "$CH_HELD" = "$CH_TO_IMAGE" ]; then
        # Every step ran; the compose file names CH_TO, which may be starting.
        printf '%s\n' "install.sh was interrupted while ClickHouse $CH_TO starts on the data. docker-compose.yml names $CH_TO_IMAGE, which may run on it now. Run install.sh again to finish the upgrade." >&2
        return 0
    fi
    if ids=$(docker ps -a -q --filter "label=$CH_STEP_LABEL=$CH_CONTAINER" 2>/dev/null); then
        for id in $ids; do
            docker rm -f "$id" >/dev/null 2>&1 \
                || printf '%s\n' "warning: could not remove ClickHouse step container $id, which may still use the data: docker rm -f $id" >&2
        done
    else
        printf '%s\n' "warning: could not list the ClickHouse step containers; remove any nodeglow-clickhouse-step-* container before starting ClickHouse: docker rm -f <name>" >&2
    fi
    # A parallel `docker compose up -d` recreated ClickHouse on CH_TO: pinning
    # lower would start an older version on data CH_TO may have opened.
    if now=$(dc ps -a -q clickhouse 2>/dev/null | head -n1) && [ -n "$now" ] \
            && [ "$now" != "$CH_CONTAINER" ]; then
        printf '%s\n' "install.sh was interrupted, and the ClickHouse container was recreated meanwhile; docker-compose.yml stays at $CH_TO_IMAGE. Check cd $INSTALL_DIR && docker compose ps clickhouse and docker compose logs clickhouse." >&2
        return 0
    fi
    if pin_clickhouse "$CH_HELD"; then
        printf '%s\n' "install.sh was interrupted while moving ClickHouse; ClickHouse is stopped. docker-compose.yml pins $CH_HELD, the newest version started on the data. Run install.sh again: it continues from $held_v to $CH_TO and never starts an older version." >&2
    else
        printf '%s\n' "warning: install.sh was interrupted while moving ClickHouse, and docker-compose.yml could not be changed: it names $CH_TO_IMAGE, but the data was last opened by $held_v. Set its clickhouse image to $CH_HELD by hand before any docker compose up, never older, then run install.sh again." >&2
    fi
}

clickhouse_walk() {
    # Move the data through every LTS release between CH_FROM and CH_TO.
    # start_or_prepare then recreates ClickHouse on CH_TO.
    [ "$CH_MOVE" = 1 ] || return 0
    clickhouse_remove_steps
    docker stop -t 120 "$CH_CONTAINER" >/dev/null || clickhouse_stop_failed
    # From here on a version gets started on the data: clickhouse_hold
    # decides where ClickHouse stays after a failure.
    # An interrupt does the same without starting (clickhouse_interrupted).
    CH_HELD=$CH_FROM_GOOD
    CH_WALKING=1
    CH_UNSTARTED=0
    held=$CH_FROM_GOOD
    for image in $CH_STEPS; do
        v=$(ch_version "$image")
        clickhouse_mark "$v" \
            || clickhouse_hold "$held" "cannot record the ClickHouse progress in $INSTALL_DIR/$CH_MARKER"
        held=$image
        CH_HELD=$image
        info "ClickHouse: starting $v once on the data"
        clickhouse_start_once "$image" "$v" \
            || clickhouse_hold "$held" "ClickHouse $v did not come up on the data (logs above)"
        ok "ClickHouse $v opened the data"
    done
    clickhouse_mark "$CH_TO" \
        || clickhouse_hold "$held" "cannot record the ClickHouse progress in $INSTALL_DIR/$CH_MARKER"
    # Every step opened the data: CH_TO may start on it now.
    CH_HELD=$CH_TO_IMAGE
}

clickhouse_done() {
    # Once the real container answers on CH_TO, its image says the rest and
    # the progress record goes. Waits up to 15 minutes (ClickHouse may load
    # its tables first); fails if it never answers on CH_TO.
    [ "$CH_MOVE" = 1 ] || return 0
    i=0
    while [ $i -lt "$CH_WAIT_TRIES" ]; do
        id=$(dc ps -q clickhouse 2>/dev/null | head -n1 || true)
        if [ -n "$id" ]; then
            case "$(docker exec "$id" clickhouse-client --query 'SELECT version()' 2>/dev/null || true)" in
                "$CH_TO".*) CH_WALKING=0; rm -f "$INSTALL_DIR/$CH_MARKER"; return 0 ;;
            esac
        fi
        sleep 2
        i=$((i + 1))
    done
    return 1
}

# ── Steps ────────────────────────────────────────────────────────────────────

parse_args() {
    while [ $# -gt 0 ]; do
        case "$1" in
            --version) [ $# -ge 2 ] || die "--version needs a value"; VERSION=${2#v}; shift 2 ;;
            --dir) [ $# -ge 2 ] || die "--dir needs a value"; INSTALL_DIR=$2; shift 2 ;;
            # Up to 2.0.0 there were two backend images; now there is one.
            --edition) [ $# -ge 2 ] || die "--edition needs a value"
                warn "--edition is no longer needed: there is one backend image; ignoring it"
                shift 2 ;;
            --offline) [ $# -ge 2 ] || die "--offline needs a bundle"; OFFLINE_BUNDLE=$2; shift 2 ;;
            --registry) [ $# -ge 2 ] || die "--registry needs a value"; REGISTRY=$2; shift 2 ;;
            --require-signature) VERIFY=require; shift ;;
            --skip-signature) VERIFY=skip; shift ;;
            --force) FORCE=1; shift ;;
            --no-start) NO_START=1; shift ;;
            -y|--yes) ASSUME_YES=1; shift ;;
            -h|--help) usage; exit 0 ;;
            *) usage >&2; die "unknown option: $1" ;;
        esac
    done
    case "$INSTALL_DIR" in
        /*) ;;
        *) INSTALL_DIR="$(pwd)/$INSTALL_DIR" ;;
    esac
    INSTALL_DIR=${INSTALL_DIR%/}
    if [ -n "$VERSION" ]; then
        printf '%s' "$VERSION" | grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z.-]+)?$' \
            || die "--version must look like 1.2.3 (got $VERSION)"
    fi
    if [ -n "$OFFLINE_BUNDLE" ] && [ -n "$REGISTRY" ]; then
        die "--registry and --offline exclude each other (bundles carry their images)"
    fi
}

check_prereqs() {
    info "Checking prerequisites"
    [ "$(uname -s)" = "Linux" ] || warn "not Linux: ICMP checks need a Linux Docker host (NET_RAW)"
    have docker || die "docker is not installed — https://docs.docker.com/engine/install/"
    docker compose version >/dev/null 2>&1 \
        || die "the Docker Compose v2 plugin is missing ('docker compose')"
    docker info >/dev/null 2>&1 \
        || die "cannot talk to the Docker daemon — run as root or as a member of the docker group"
    for tool in tar gzip awk sed; do
        have "$tool" || die "$tool is required"
    done
    have sha256sum || have shasum || die "sha256sum (coreutils) or shasum is required"
    have openssl || [ -r /dev/urandom ] || die "need openssl or /dev/urandom to generate secrets"
    if [ -z "$OFFLINE_BUNDLE" ]; then
        have curl || have wget || die "curl or wget is required (or use --offline)"
    fi
    if [ -r /proc/meminfo ]; then
        mem_kb=$(awk '/^MemTotal:/ {print $2}' /proc/meminfo)
        [ "${mem_kb:-0}" -ge 3500000 ] || warn "less than 4 GB RAM; see docs/OPERATIONS.md for sizing"
    fi
    parent=$INSTALL_DIR
    while [ ! -d "$parent" ]; do parent=$(dirname "$parent"); done
    [ -w "$parent" ] || die "$parent is not writable — run as root or choose --dir"
    free_kb=$(df -Pk "$parent" | awk 'NR == 2 {print $4}')
    [ "${free_kb:-0}" -ge 5000000 ] || warn "less than 5 GB free under $parent"
    if [ "$VERIFY" = require ] && ! have cosign; then
        die "--require-signature: cosign is not installed (https://docs.sigstore.dev/cosign/system_config/installation/)"
    fi
    ok "docker $(docker version --format '{{.Server.Version}}' 2>/dev/null || echo '?'), compose $(docker compose version --short 2>/dev/null || echo '?')"
}

can_verify() {
    case "$VERIFY" in
        skip) return 1 ;;
        require) return 0 ;;
        *) have cosign ;;
    esac
}

verify_sums_signature() {
    # verify_sums_signature DIR — DIR holds SHA256SUMS and SHA256SUMS.sigstore.json
    if ! can_verify; then
        warn "cosign not installed: release signature NOT verified (checksums still are)"
        return 0
    fi
    if [ ! -f "$1/SHA256SUMS.sigstore.json" ]; then
        [ "$VERIFY" = require ] && die "SHA256SUMS.sigstore.json not found next to SHA256SUMS"
        warn "no signature files next to SHA256SUMS: signature NOT verified"
        return 0
    fi
    cosign verify-blob \
        --bundle "$1/SHA256SUMS.sigstore.json" \
        --certificate-identity-regexp "$CERT_IDENTITY_RE" \
        --certificate-oidc-issuer "$OIDC_ISSUER" \
        "$1/SHA256SUMS" >/dev/null 2>&1 \
        || die "SHA256SUMS signature verification FAILED — do not install this release"
    ok "SHA256SUMS signed by the Nodeglow release workflow"
}

set_traps() {
    trap cleanup EXIT
    trap 'exit 130' INT TERM
    # dash does not run the EXIT trap for a signal it does not trap: a lost
    # SSH session (HUP) or a closed output pipe must still run cleanup, which
    # pins ClickHouse back (clickhouse_keep_running, clickhouse_interrupted).
    trap 'exit 129' HUP
    trap 'exit 141' PIPE
}

clickhouse_stop_failed() {
    # A failed `docker stop` may still have stopped ClickHouse, and with
    # `restart: unless-stopped` a container stopped on purpose stays down.
    # Start it again, but only if its own image is the version the data is on.
    if [ "$CH_FROM_GOOD" != "$CH_FROM_IMAGE" ]; then
        die "could not stop ClickHouse. It may be stopped now; it is not started again here because its container runs $CH_FROM_IMAGE, older than the data ($CH_FROM)"
    fi
    docker start "$CH_CONTAINER" >/dev/null 2>&1 \
        || die "could not stop ClickHouse. It may be stopped now: once docker answers again, run docker start $CH_CONTAINER"
    die "could not stop ClickHouse. It was started again on the same container"
}

latest_version() {
    fetch "https://api.github.com/repos/$REPO_SLUG/releases/latest" "$WORK_DIR/latest.json" \
        || die "could not ask GitHub for the latest release; pass --version"
    tag=$(sed -n 's/.*"tag_name"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$WORK_DIR/latest.json" | head -n1)
    [ -n "$tag" ] || die "no release found for $REPO_SLUG"
    printf '%s' "${tag#v}"
}

obtain_online() {
    [ -n "$VERSION" ] || VERSION=$(latest_version)
    base="https://github.com/$REPO_SLUG/releases/download/v$VERSION"
    archive="nodeglow-$VERSION-deploy.tar.gz"
    info "Downloading Nodeglow $VERSION"
    mkdir -p "$WORK_DIR/dl"
    fetch "$base/$archive" "$WORK_DIR/dl/$archive" || die "release v$VERSION not found ($base)"
    fetch "$base/SHA256SUMS" "$WORK_DIR/dl/SHA256SUMS" || die "SHA256SUMS missing in release v$VERSION"
    fetch "$base/SHA256SUMS.sigstore.json" "$WORK_DIR/dl/SHA256SUMS.sigstore.json" 2>/dev/null         || rm -f "$WORK_DIR/dl/SHA256SUMS.sigstore.json"
    verify_sums_signature "$WORK_DIR/dl"
    check_sum "$WORK_DIR/dl/SHA256SUMS" "$WORK_DIR/dl" "$archive"
    ok "checksum of $archive"
    tar -xzf "$WORK_DIR/dl/$archive" -C "$WORK_DIR"
    SRC_DIR="$WORK_DIR/nodeglow-$VERSION"
    is_deploy_dir "$SRC_DIR" || die "$archive does not contain a deploy directory"
}

obtain_offline() {
    [ -f "$OFFLINE_BUNDLE" ] || die "bundle not found: $OFFLINE_BUNDLE"
    bundle_dir=$(CDPATH='' cd -- "$(dirname -- "$OFFLINE_BUNDLE")" && pwd)
    bundle_name=$(basename -- "$OFFLINE_BUNDLE")
    info "Checking offline bundle $bundle_name"
    # Optional: the release's signed SHA256SUMS next to the bundle.
    if [ -f "$bundle_dir/SHA256SUMS" ] && grep -q " \*\{0,1\}$bundle_name\$" "$bundle_dir/SHA256SUMS"; then
        verify_sums_signature "$bundle_dir"
        check_sum "$bundle_dir/SHA256SUMS" "$bundle_dir" "$bundle_name"
        ok "bundle checksum matches the release's SHA256SUMS"
    elif [ "$VERIFY" = require ]; then
        die "--require-signature: put the release's SHA256SUMS and SHA256SUMS.sigstore.json next to the bundle"
    else
        warn "no release SHA256SUMS next to the bundle: verify it before transfer (docs/INSTALL.md)"
    fi
    tar -xzf "$OFFLINE_BUNDLE" -C "$WORK_DIR"
    SRC_DIR=$(find "$WORK_DIR" -mindepth 1 -maxdepth 1 -type d -name 'nodeglow-*-offline-*' | head -n1)
    if [ -z "$SRC_DIR" ] || ! is_deploy_dir "$SRC_DIR" || [ ! -f "$SRC_DIR/images.tar" ]; then
        die "$bundle_name is not a Nodeglow offline bundle"
    fi
    check_all_sums "$SRC_DIR"
    ok "bundle contents match their checksums"
    bundle_version=$(head -n1 "$SRC_DIR/VERSION")
    if [ -n "$VERSION" ] && [ "$VERSION" != "$bundle_version" ]; then
        die "--version $VERSION but the bundle holds $bundle_version"
    fi
    VERSION=$bundle_version
    bundle_backend=$(cat "$SRC_DIR/BACKEND_IMAGE" 2>/dev/null || echo "$BACKEND_IMAGE")
    [ "$bundle_backend" = "$BACKEND_IMAGE" ] \
        || die "this bundle carries $bundle_backend, an image of an older release; use a bundle built for $VERSION or later (scripts/make-offline-bundle.sh)"
}

detect_existing() {
    if [ -f "$INSTALL_DIR/.env" ]; then
        UPGRADE=1
        CURRENT_VERSION=$(env_get "$INSTALL_DIR/.env" NODEGLOW_VERSION)
        [ -n "$CURRENT_VERSION" ] \
            || die "$INSTALL_DIR/.env has no NODEGLOW_VERSION — this looks like a git-based install; see docs/INSTALL.md (migrating)"
        if [ "$FORCE" != 1 ] && ! version_ge "$VERSION" "$CURRENT_VERSION"; then
            die "installed is $CURRENT_VERSION, refusing to downgrade to $VERSION (database migrations are forward-only; --force to override)"
        fi
    fi
}

backup_before_upgrade() {
    if ! dc ps --status running -q db 2>/dev/null | grep -q .; then
        warn "database container not running: no pre-upgrade dump taken"
        return 0
    fi
    mkdir -p "$INSTALL_DIR/backups"
    stamp=$(date -u +%Y-%m-%dT%H-%M-%S)
    dump="$INSTALL_DIR/backups/pre-upgrade-$CURRENT_VERSION-$stamp.dump.gz"
    db_user=$(env_get "$INSTALL_DIR/.env" POSTGRES_USER); db_user=${db_user:-nodeglow}
    db_name=$(env_get "$INSTALL_DIR/.env" POSTGRES_DB); db_name=${db_name:-nodeglow}
    info "Dumping the database to $dump"
    failed="$WORK_DIR/dump.failed"
    { dc exec -T db pg_dump -U "$db_user" -Fc "$db_name" || : > "$failed"; } | gzip > "$dump"
    if [ -f "$failed" ] || ! gzip -t "$dump" 2>/dev/null; then
        rm -f "$dump"
        die "pg_dump failed — nothing was changed"
    fi
    chmod 600 "$dump"
    ok "pre-upgrade dump ($(du -h "$dump" | awk '{print $1}'))"
}

# The documented upgrade runs the copy in $INSTALL_DIR, which sh is still
# reading. cp would rewrite that file in place and the shell would continue at
# its old byte offset in the new content; mv gives it a new inode instead.
install_self() {
    src="$SRC_DIR/install.sh"
    dst="$INSTALL_DIR/install.sh"
    [ -f "$src" ] || return 0
    # Same file or same content: nothing to do (without cmp it just copies).
    if [ -f "$dst" ] && cmp -s "$src" "$dst"; then
        return 0
    fi
    tmp="$dst.new.$$"
    if cp "$src" "$tmp" 2>/dev/null && mv -f "$tmp" "$dst"; then
        return 0
    fi
    rm -f "$tmp"
    warn "could not update $dst; download the new install.sh from the release"
}

install_files() {
    mkdir -p "$INSTALL_DIR/clickhouse" "$INSTALL_DIR/data"
    if [ "$UPGRADE" = 1 ]; then
        stamp=$(date -u +%Y%m%dT%H%M%S)
        for f in docker-compose.yml clickhouse/config.xml clickhouse/init.sql; do
            [ -f "$INSTALL_DIR/$f" ] && cp -p "$INSTALL_DIR/$f" "$INSTALL_DIR/$f.bak-$stamp"
        done
        cp -p "$INSTALL_DIR/.env" "$INSTALL_DIR/.env.bak-$stamp"
    fi
    cp "$SRC_DIR/docker-compose.yml" "$INSTALL_DIR/docker-compose.yml"
    cp "$SRC_DIR/clickhouse/config.xml" "$INSTALL_DIR/clickhouse/config.xml"
    cp "$SRC_DIR/clickhouse/init.sql" "$INSTALL_DIR/clickhouse/init.sql"
    # ClickHouse 26.8 reads them as its own user, not as root: a umask of
    # 027 on the host would leave them unreadable and the server down.
    chmod 644 "$INSTALL_DIR/clickhouse/config.xml" "$INSTALL_DIR/clickhouse/init.sql"
    install_self
    printf '%s\n' "$VERSION" > "$INSTALL_DIR/VERSION"
}

# 2.0.0 had two backend images (NODEGLOW_BACKEND_IMAGE); now there is one.
# Drop the old names, so the compose default applies. Keep any other value, as it was.
switch_backend_image() {
    current=$(env_get "$1" NODEGLOW_BACKEND_IMAGE)
    case "$current" in
        "$BACKEND_IMAGE"|nodeglow-backend-community)
            env_unset "$1" NODEGLOW_BACKEND_IMAGE
            [ "$current" = "$BACKEND_IMAGE" ] || ok "switched from $current to $BACKEND_IMAGE (one backend image)" ;;
    esac
}

write_env() {
    env_file="$INSTALL_DIR/.env"
    if [ "$UPGRADE" = 1 ]; then
        env_set "$env_file" NODEGLOW_VERSION "$VERSION"
        [ -n "$(env_get "$env_file" HOST_PROJECT_DIR)" ] || env_set "$env_file" HOST_PROJECT_DIR "$INSTALL_DIR"
        [ -n "$REGISTRY" ] && env_set "$env_file" NODEGLOW_REGISTRY "$REGISTRY"
        switch_backend_image "$env_file"
        [ -n "$OFFLINE_BUNDLE" ] && env_set "$env_file" NODEGLOW_RELEASES_URL off
        ok "kept .env, NODEGLOW_VERSION=$VERSION"
        return 0
    fi
    releases_url=""
    [ -z "$OFFLINE_BUNDLE" ] || releases_url=off
    old_umask=$(umask)
    umask 077
    cat > "$env_file" <<EOF
# Nodeglow — generated by install.sh on $(date -u +%Y-%m-%dT%H:%M:%SZ)
# Keep a copy of this file somewhere safe: SECRET_KEY decrypts every stored
# credential and is NOT part of any database backup (docs/INSTALL.md).

# Release to run. The updater changes this when it installs a new release.
NODEGLOW_VERSION=$VERSION
NODEGLOW_REGISTRY=${REGISTRY:-$DEFAULT_REGISTRY}
# Host directory of this installation (the updater needs it).
HOST_PROJECT_DIR=$INSTALL_DIR

POSTGRES_DB=nodeglow
POSTGRES_USER=nodeglow
POSTGRES_PASSWORD=$(random_hex 24)
# The app connects as its own role, which owns no table and is subject to
# row-level security; migrations run as POSTGRES_USER. migrate.py creates
# the role with this password on the first start (docs/OPERATIONS.md,
# "Row-level security").
POSTGRES_APP_USER=nodeglow_app
POSTGRES_APP_PASSWORD=$(random_hex 24)
NODEGLOW_RLS=on
UPDATE_SIDECAR_TOKEN=$(random_hex 32)
SECRET_KEY=$(random_hex 32)
# Asked for once by the setup wizard on the first visit; unused afterwards.
NODEGLOW_SETUP_TOKEN=$(random_hex 12)

# Updates: stable | prerelease. "off" disables release checks (air-gapped).
NODEGLOW_UPDATE_CHANNEL=stable
NODEGLOW_RELEASES_URL=$releases_url
# Verify cosign signatures before the updater installs a release (fail closed).
NODEGLOW_VERIFY_SIGNATURES=1

# Network exposure: 127.0.0.1 when a reverse proxy on this host terminates TLS.
# UI_BIND=0.0.0.0
# SYSLOG_BIND=0.0.0.0

# Backups: daily pg_dump at 02:30 UTC into the "backups" volume.
# BACKUP_SCHEDULE=02:30
# BACKUP_RETENTION=5

# LOG_LEVEL=INFO
# LOG_FORMAT=text
EOF
    umask "$old_umask"
    chmod 600 "$env_file"
    ok "generated $env_file with fresh secrets"
}

load_or_pull_images() {
    if [ -n "$OFFLINE_BUNDLE" ]; then
        info "Loading images from the bundle (this takes a while)"
        docker load -i "$SRC_DIR/images.tar" >/dev/null
        ok "images loaded: $(wc -l < "$SRC_DIR/images.txt" | tr -d ' ')"
        return 0
    fi
    info "Pulling images"
    dc pull --quiet
    if can_verify; then
        registry=$(env_get "$INSTALL_DIR/.env" NODEGLOW_REGISTRY); registry=${registry:-$DEFAULT_REGISTRY}
        backend=$(env_get "$INSTALL_DIR/.env" NODEGLOW_BACKEND_IMAGE); backend=${backend:-$BACKEND_IMAGE}
        for image in "$backend" nodeglow-frontend nodeglow-updater; do
            cosign verify "$registry/$image:$VERSION" \
                --certificate-identity-regexp "$CERT_IDENTITY_RE" \
                --certificate-oidc-issuer "$OIDC_ISSUER" >/dev/null 2>&1 \
                || die "signature verification FAILED for $registry/$image:$VERSION"
        done
        ok "image signatures verified"
    fi
}

start_stack() {
    info "Starting Nodeglow $VERSION"
    dc up -d --remove-orphans
    printf 'waiting for the backend to become healthy '
    i=0
    while [ $i -lt 90 ]; do
        status=$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' nodeglow 2>/dev/null || echo missing)
        case "$status" in
            healthy) printf '\n'; ok "backend healthy"; return 0 ;;
            exited|dead) printf '\n'; dc logs --tail 50 nodeglow >&2 || true; die "the backend container stopped (logs above)" ;;
        esac
        printf '.'
        sleep 2
        i=$((i + 1))
    done
    printf '\n'
    warn "backend not healthy after 3 minutes — check: docker compose -f $INSTALL_DIR/docker-compose.yml logs nodeglow"
}

print_summary() {
    ui_bind=$(env_get "$INSTALL_DIR/.env" UI_BIND)
    case "${ui_bind:-0.0.0.0}" in
        0.0.0.0|"")
            host=$(hostname -I 2>/dev/null | awk '{print $1}')
            host=${host:-localhost} ;;
        *) host=$ui_bind ;;
    esac
    what=installed
    [ "$UPGRADE" != 1 ] || what=upgraded
    cat <<EOF

${C_BOLD}Nodeglow $VERSION is $what in $INSTALL_DIR${C_OFF}

  Open:        http://$host:8000
EOF
    if [ "$UPGRADE" = 1 ]; then
        cat <<EOF
  Upgraded:    $CURRENT_VERSION -> $VERSION (database dump in $INSTALL_DIR/backups/)
EOF
    else
        cat <<EOF
  First login: the setup wizard opens on the first visit and creates the
               admin account. It asks for this setup token:

                   $(sed -n 's/^NODEGLOW_SETUP_TOKEN=//p' "$INSTALL_DIR/.env" | head -n1)

EOF
    fi
    cat <<EOF

  Next steps:
    * Back up $INSTALL_DIR/.env (SECRET_KEY!) somewhere off this host.
    * Put TLS in front (reverse proxy) and set UI_BIND=127.0.0.1 in .env.
    * Copy the database dumps off the host: docs/OPERATIONS.md#backups
    * Manage:   cd $INSTALL_DIR && docker compose ps | logs | down
    * Updates:  Administration -> System status -> Software updates in the UI, or run
                sh $INSTALL_DIR/install.sh again (--offline BUNDLE when air-gapped).

EOF
}

main() {
    parse_args "$@"
    check_prereqs
    WORK_DIR=$(mktemp -d "${TMPDIR:-/tmp}/nodeglow-install.XXXXXX")
    set_traps

    script_dir=$(CDPATH='' cd -- "$(dirname -- "$0")" 2>/dev/null && pwd || echo "")
    if [ -n "$OFFLINE_BUNDLE" ]; then
        obtain_offline
    elif [ -z "$VERSION" ] && [ -n "$script_dir" ] && [ "$script_dir" != "$INSTALL_DIR" ] \
            && is_deploy_dir "$script_dir"; then
        # Run from an extracted deploy archive: use its files.
        SRC_DIR=$script_dir
        VERSION=$(head -n1 "$SRC_DIR/VERSION")
        info "Using the deploy files next to this script (version $VERSION)"
    else
        obtain_online
    fi

    detect_existing
    if [ "$UPGRADE" = 1 ]; then
        info "Upgrading $CURRENT_VERSION -> $VERSION in $INSTALL_DIR"
    else
        info "Installing $VERSION in $INSTALL_DIR"
    fi
    if [ "$UPGRADE" = 1 ]; then
        clickhouse_plan
    fi
    confirm "Continue?"

    mkdir -p "$INSTALL_DIR"
    if [ "$UPGRADE" = 1 ]; then
        clickhouse_pull
        backup_before_upgrade
        clickhouse_arm
    fi
    install_files
    write_env
    dc config --quiet || die "the compose file does not render with $INSTALL_DIR/.env"
    load_or_pull_images
    start_or_prepare
}

start_or_prepare() {
    # Also with --no-start: the compose file in place names the new
    # ClickHouse, and the `docker compose up -d` printed below must not start
    # it on data an LTS release in between has not opened yet.
    if [ "$UPGRADE" = 1 ]; then
        clickhouse_walk
    fi
    # ClickHouse alone first, until it answers on the new version: the full
    # `up` also starts the new updater, whose start-up check must find
    # ClickHouse on CH_TO, not still stopped on its old image.
    if [ "$CH_MOVE" = 1 ]; then
        # A failure here has its own message; CH_TO is the version to keep.
        dc up -d --no-deps clickhouse >/dev/null \
            || { CH_WALKING=0; die "could not start ClickHouse $CH_TO on the data; check: cd $INSTALL_DIR && docker compose logs clickhouse, then run: docker compose up -d"; }
        clickhouse_done \
            || { CH_WALKING=0; die "ClickHouse $CH_TO was started on the data but does not answer; nothing else was started. Check: cd $INSTALL_DIR && docker compose logs clickhouse, then run: docker compose up -d"; }
        if [ "$NO_START" = 1 ]; then
            ok "ClickHouse moved to $CH_TO and running; nothing else was started"
        else
            ok "ClickHouse moved to $CH_TO"
        fi
    fi
    if [ "$NO_START" = 1 ]; then
        ok "prepared; start with: cd $INSTALL_DIR && docker compose up -d"
        return 0
    fi
    start_stack
    print_summary
}

# NODEGLOW_INSTALL_SOURCED=1 loads the functions without running (tests).
# The exit keeps the shell from reading on if this file is rewritten in place
# while it runs.
[ "${NODEGLOW_INSTALL_SOURCED:-0}" = 1 ] || { main "$@"; exit $?; }

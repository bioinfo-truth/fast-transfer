#!/bin/sh
# Keep this function self-contained. deploy-client.py sends only this fixed
# section over SSH. Local calls pass a file to inspect or a header plus stdin.
# BEGIN FT RECEIVER
ft_receive() {
    set -efu
    umask 077
    export LC_ALL=C
    unset CDPATH
    [ "$(uname -s)" = Linux ] || exit 10
    package_kind() {
        magic=$(od -An -tx1 -N23 < "$1" | tr -d '[:space:]')
        case "$magic" in
            7f454c460201010[03]????????????????0[23]003e00*)
                [ "$(uname -m)" = x86_64 ] || return 10
                printf '%s\n' x86_64;;
            7f454c460201010[03]????????????????0[23]00b700*)
                [ "$(uname -m)" = aarch64 ] || return 10
                printf '%s\n' aarch64;;
            23212f7573722f62696e2f656e7620707974686f6e330a) printf '%s\n' zipapp;;
            *) return 10;;
        esac
    }
    if [ "$#" -eq 1 ]; then package_kind "$1"; return; fi
    if [ "$#" -eq 0 ]; then
        IFS= read -r mode
        IFS= read -r digest
        IFS= read -r version
    else
        mode=$1
        digest=$2
        version=$3
    fi
    valid_digest() {
        [ "${#1}" -eq 64 ] || return 1
        case "$1" in *[!0-9a-f]*) return 1;; esac
    }
    present() { [ -e "$1" ] || [ -L "$1" ]; }
    private_file() {
        [ -f "$1" ] && [ ! -L "$1" ] && [ "$(stat -c %u:%a:%h -- "$1")" = "$uid:$2:1" ] || exit 11
    }
    check_digest() {
        private_file "$1" 500
        hash=$(sha256sum < "$1") || exit 16
        [ "${hash%% *}" = "$digest" ] || exit 12
    }
    valid_digest "$digest" || exit 12
    case "$mode" in install|rollback) ;; *) exit 11;; esac
    case "$version" in ''|*[!a-zA-Z0-9.+_-]*) exit 13;; esac
    [ "${#version}" -le 64 ] || exit 13
    case "$HOME" in /*) ;; *) exit 11;; esac
    while [ "${HOME%/}" != "$HOME" ]; do HOME=${HOME%/}; done
    uid=$(id -u)
    [ -n "$HOME" ] && [ ! -L "$HOME" ] && cd -P "$HOME" || exit 11
    [ "$(pwd -P)" != / ] || exit 11
    [ "$(stat -c %u .)" = "$uid" ] || exit 11
    perm=$(stat -c %a .)
    [ "$((0$perm & 0022))" -eq 0 ] || exit 11
    root=.fast-transfer-client
    fresh=no
    if ! present "$root"; then
        [ "$mode" = install ] || exit 14
        mkdir -m 700 "$root" || exit 16
        fresh=yes
    fi
    [ ! -L "$root" ] && cd "$root" || exit 11
    [ "$(stat -c %u:%a .)" = "$uid:700" ] || exit 11
    exec 9<.
    flock -n 9 || exit 15
    if [ "$fresh" = yes ]; then (set -C; : > .managed-v1) || exit 11; fi
    private_file .managed-v1 600
    previous=
    if present ft; then
        [ -L ft ] || exit 11
        target=$(readlink -n ft && printf .) || exit 11
        target=${target%.}
        previous=${target#ft-}
        [ "$target" = "ft-$previous" ] && valid_digest "$previous" || exit 11
    fi

    stage=$(mktemp -d .stage-XXXXXXXXXX) || exit 16
    trap 'rm -rf -- "$stage"' EXIT
    trap 'exit 16' HUP INT TERM
    release=ft-$digest
    if [ "$mode" = install ]; then
        cat > "$stage/package" || exit 16
        chmod 500 "$stage/package" || exit 16
    else
        [ "$(wc -c)" -eq 0 ] || exit 12
    fi
    if present "$release"; then
        if [ "$mode" = install ]; then check_digest "$stage/package"; fi
        package=$release
    else
        [ "$mode" = install ] || exit 14
        package=$stage/package
    fi
    check_digest "$package"
    kind=$(package_kind "$package") || exit 10
    if [ "$kind" = zipapp ]; then
        env -i PATH="$PATH" python3 -ISB -c 'import sys; sys.exit(sys.version_info < (3, 10))' \
            </dev/null 9<&- || exit 17
    fi
    base=$(pwd -P)
    work=$base/$stage
    report=$(cd "$work" && env -i PATH="$PATH" HOME="$work" TMPDIR="$work" \
        XDG_STATE_HOME="$work" "$base/$package" --version --json </dev/null 9<&-) || exit 13
    check_digest "$package"
    case "$report" in
        "{\"schema_version\": 1, \"version\": \"$version\"}"|"{\"schema_version\":1,\"version\":\"$version\"}") ;;
        "{\"version\": \"$version\"}"|"{\"version\":\"$version\"}") ;;
        *) exit 13;;
    esac
    if [ "$package" != "$release" ]; then
        sync -- "$package" || exit 16
        ln -T -- "$package" "$release" || exit 16
        rm -- "$package" || exit 16
        sync -- . || exit 16
    fi
    if [ "$previous" != "$digest" ]; then
        ln -s -- "$release" "$stage/next" || exit 16
        mv -Tf -- "$stage/next" ft || exit 16
        sync -- . || exit 16
    fi
    if [ "$#" -ne 0 ]; then
        printf '%s\n' "$previous"
        return
    fi
    if [ -n "$previous" ]; then previous="\"$previous\""; else previous=null; fi
    printf '{"version":"%s","sha256":"%s","previous":%s}\n' "$version" "$digest" "$previous"
}
# END FT RECEIVER

set -uf
export LC_ALL=C
usage() {
    printf '%s\n' \
        'Usage: sh install-client.sh (--client FILE | --rollback) [--sha256 HEX] [--version VERSION] [--apply]' \
        'Preview only by default. Install to ~/.fast-transfer-client/ft on Linux.' \
        'Use --client for a local package, or --rollback --sha256 HEX for a retained package.' \
        'Activation needs --apply and the trusted release SHA-256 and version.'
}
fail() {
    printf '%s\n' "$1" >&2
    exit 1
}

mode= digest= version= package=/dev/null apply=no
if [ "$#" -eq 0 ]; then usage; exit 0; fi
while [ "$#" -gt 0 ]; do
    case "$1" in
        -h|--help) usage; exit 0;;
        --client|--version|--sha256)
            [ -n "${2-}" ] || fail 'Missing argument. See --help.'
            case "$1" in
                --client) [ -z "$mode" ] || fail 'Choose one package or --rollback.'
                    mode=install; package=$2;;
                --version) [ -z "$version" ] || fail 'Supply --version once.'
                    version=$2;;
                --sha256) [ -z "$digest" ] || fail 'Supply --sha256 once.'
                    digest=$2;;
            esac
            shift;;
        --rollback) [ -z "$mode" ] || fail 'Choose one package or --rollback.'
            mode=rollback;;
        --apply) [ "$apply" = no ] || fail 'Supply --apply once.'
            apply=yes;;
        *) fail 'Unknown option. See --help.';;
    esac
    shift
done
[ -n "$mode" ] || fail 'Select --client FILE or --rollback.'
if [ "$apply" = yes ]; then
    [ -n "$digest" ] && [ -n "$version" ] ||
        fail '--apply requires --sha256 and --version from a trusted release.'
fi
if [ -n "$digest" ]; then
    case "$digest" in *[!0-9a-fA-F]*) fail 'Expected a hexadecimal SHA-256.';; esac
    [ "${#digest}" -eq 64 ] || fail 'Supply all 64 characters of the SHA-256.'
    digest=$(printf '%s' "$digest" | tr A-F a-f) || fail 'Check the Linux core utilities.'
fi
if [ -n "$version" ]; then
    case "$version" in [!0-9]*|*[!a-zA-Z0-9.+_-]*) fail 'Invalid --version. Check the release number.';; esac
    [ "${#version}" -le 64 ] || fail 'Invalid --version. Check the release number.'
fi
if [ "$mode" = install ]; then
    action=Install
    [ ! -L "$package" ] && [ -f "$package" ] && [ -r "$package" ] ||
        fail 'Select a readable local file, without a symbolic link.'
    kind=$(ft_receive "$package" 2>/dev/null) || fail 'Select a matching Linux x86_64 or ARM64 client or a Python zipapp.'
    if [ "$kind" = zipapp ]; then kind='Python zipapp (3.10+)'; else kind="Linux $kind native"; fi
    hash=$(sha256sum < "$package") || fail 'Unable to calculate SHA-256 for the local file.'
    actual=${hash%% *}
    [ -z "$digest" ] || [ "$digest" = "$actual" ] || fail 'Local SHA-256 mismatch. Check the release.'
    digest=$actual
else
    action=Rollback
    kind='Retained package'
    [ -n "$digest" ] || fail '--rollback requires --sha256 of a retained package.'
fi
if [ "$apply" = no ]; then
    printf 'Plan only. No changes.\nAction   %s  /  %s\nEntry    ~/.fast-transfer-client/ft\n' "$action" "$kind"
    printf 'SHA-256  %s\nVersion  %s\n' "$digest" "${version:-check the release}"
    printf '%s\n' 'Confirm the release independently, then provide --sha256, --version and --apply.'
    exit 0
fi
[ -n "${HOME-}" ] || fail 'Set HOME to your own private home directory.'

# The receiver stages a fresh copy, validates it before and after the version
# probe, and returns the previous digest only after the atomic switch.
previous=$(ft_receive "$mode" "$digest" "$version" < "$package" 2>/dev/null)
case "$?" in
    0) ;;
    10) fail 'Check the package type and platform. Use a matching Linux x86_64 or ARM64 client.';;
    11) fail 'Unsafe HOME or unrelated installation. Check ownership and permissions.';;
    12) fail 'Package SHA-256 mismatch. Check the release before retrying.';;
    13) fail 'Client version check failed. Check --version, compatibility and execute permissions.';;
    14) fail 'No retained package with this SHA-256. Check the previous receipt.';;
    15) fail 'Another installation holds the lock. Check the active version before retrying.';;
    17) fail 'This zipapp needs Python 3.10 or newer. Select a native package.';;
    *) fail 'Installation could not be confirmed. Check free space, Linux tools and the active version.';;
esac
printf '%s verified. Active  ~/.fast-transfer-client/ft  %s\nSHA-256  %s\n' "$action" "$version" "$digest"
if [ -n "$previous" ] && [ "$previous" != "$digest" ]; then
    printf 'Previous SHA-256  %s\n' "$previous"
fi
printf '%s\n' 'Try  ~/.fast-transfer-client/ft demo --local'

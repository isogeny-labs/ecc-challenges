#!/bin/sh
# Download, build and start the ECC Challenges worker on Linux or macOS.
#
#   curl -fsSL https://ecc-challenges.com/install.sh | sh
#   curl -fsSL https://ecc-challenges.com/install.sh | ECC_CAMPAIGN=ecc2-131 sh
#
# Installs to ~/.local/ecc-challenges without root, asks for your API key once
# (saved to ~/.config/ecc-challenges/api-key, mode 0600) and offers to start a
# worker. Run it again to update. Settings: ECC_CAMPAIGN (default eccp-131),
# ECC_API_KEY (saves the key without prompting; the dashboard's copy-ready
# command sets it), ECC_PREFIX, ECC_STATE_DIR, ECC_REF (git ref, default tested
# release), ECC_START=no.
# Needs curl, tar, python3 3.10+ and a C++17 compiler; this script names the
# packages to install if one is missing. Source: deploy/native/install.sh at
# https://github.com/isogeny-labs/ecc-challenges
set -eu

repo=isogeny-labs/ecc-challenges
api=${ECC_API_URL:-https://ecc-challenges.com}
ref=${ECC_REF:-988b0cf7e326697a81615d6721ba83b935fec654}
campaign=${ECC_CAMPAIGN:-eccp-131}
prefix=${ECC_PREFIX:-$HOME/.local/ecc-challenges}
state=${ECC_STATE_DIR:-$HOME/ecc-data/$campaign}
keyfile=$HOME/.config/ecc-challenges/api-key
os=$(uname -s)

say() { printf '\033[1m==> %s\033[0m\n' "$*"; }
die() { printf 'error: %s\n' "$*" >&2; exit 1; }
# stdin is this script when piped from curl, so questions go to the terminal.
tty=no
if [ -r /dev/tty ] && [ -w /dev/tty ] && (: </dev/tty) 2>/dev/null; then tty=yes; fi

missing=
command -v curl >/dev/null 2>&1 || missing="$missing curl"
command -v tar >/dev/null 2>&1 || missing="$missing tar"
have_python() {
  "$1" -c 'import sys; sys.exit(sys.version_info < (3, 10))' >/dev/null 2>&1
}
python=${PYTHON:-}
if [ -n "$python" ]; then
  have_python "$python" || missing="$missing python3>=3.10"
else
  for candidate in python3 python3.14 python3.13 python3.12 python3.11 python3.10; do
    path=$(command -v "$candidate" 2>/dev/null || true)
    if [ -n "$path" ] && have_python "$path"; then
      python=$path
      break
    fi
  done
  [ -n "$python" ] || missing="$missing python3>=3.10"
fi
command -v g++ >/dev/null 2>&1 || command -v clang++ >/dev/null 2>&1 || missing="$missing c++-compiler"
if [ -n "$missing" ]; then
  echo "missing:$missing" >&2
  case "$os" in
    Darwin) echo "install with:  xcode-select --install   and Python 3.10+ from python.org or 'brew install python'" >&2 ;;
    *) if command -v apt-get >/dev/null 2>&1; then echo "install with:  sudo apt-get install -y curl tar python3 g++" >&2
       elif command -v dnf >/dev/null 2>&1; then echo "install with:  sudo dnf install -y curl tar python3 gcc-c++" >&2
       elif command -v pacman >/dev/null 2>&1; then echo "install with:  sudo pacman -S --needed curl tar python gcc" >&2
       elif command -v apk >/dev/null 2>&1; then echo "install with:  sudo apk add curl tar python3 g++" >&2
       fi ;;
  esac
  if [ -n "$python" ] && "$python" -V >/dev/null 2>&1; then
    echo "$python is $("$python" -V 2>&1); install Python 3.10+ and set PYTHON=/path/to/it" >&2
  fi
  echo "then run this command again" >&2
  exit 1
fi
export PYTHON="$python"

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT INT TERM
say "downloading $repo ($ref)"
curl -fsSL "https://codeload.github.com/$repo/tar.gz/$ref" | tar -xz -C "$work" --strip-components=1 \
  || die "could not download https://github.com/$repo at $ref"

say "building the worker into $prefix (a few minutes)"
sh "$work/deploy/native/install.sh" --prefix "$prefix" --no-systemd >"$work/build.log" 2>&1 || {
  tail -n 30 "$work/build.log" >&2
  die "build failed; the full log is above. Please open an issue at https://github.com/$repo/issues"
}
grep -E '"(backends|metal_devices|cuda_devices)"' "$work/build.log" 2>/dev/null || true

# The worker checks the same shape: ecc1_, 24 hex digits, _, 43 URL-safe characters.
valid_key() {
  printf '%s' "$1" | LC_ALL=C grep -Eq '^ecc1_[0-9a-f]{24}_[A-Za-z0-9_-]{43}$'
}
save_key() {
  mkdir -p "$(dirname "$keyfile")"
  (umask 077; printf '%s\n' "$1" >"$keyfile")
  chmod 0600 "$keyfile"
  say "saved the key to $keyfile"
}
if [ -n "${ECC_API_KEY:-}" ]; then
  # Copy-ready command from the dashboard: save the key, then hand the worker
  # the file only (it refuses a key given both ways).
  key=$(printf '%s' "$ECC_API_KEY" | tr -d '[:space:]')
  valid_key "$key" || die "ECC_API_KEY is not a valid API key (ecc1_..., 72 characters); copy it again from $api/dashboard"
  save_key "$key"
  unset ECC_API_KEY
elif [ -s "$keyfile" ] && valid_key "$(tr -d '[:space:]' <"$keyfile")"; then
  :
else
  if [ -s "$keyfile" ]; then
    say "the key in $keyfile is not valid; it will be replaced"
  fi
  [ "$tty" = yes ] || die "no valid API key at $keyfile; create one at $api/dashboard and run its copy-ready command, or save the key there and run this again"
  say "paste the API key from $api/dashboard (input is hidden), then press Enter"
  stty -echo </dev/tty 2>/dev/null || true
  IFS= read -r key </dev/tty || key=
  stty echo </dev/tty 2>/dev/null || true
  echo
  key=$(printf '%s' "$key" | tr -d '[:space:]')
  case "$key" in ecc1_*) ;; *) die "that doesn't look like an API key (they start with ecc1_)" ;; esac
  valid_key "$key" || die "that key is incomplete (ecc1_..., 72 characters); copy it again from $api/dashboard"
  save_key "$key"
fi

mkdir -p "$state"
# The worker is built from $ref, which may predate the 'run' command, so ask
# the binary that was just built which form it takes rather than assuming.
if "$prefix/bin/ecc-worker" run --help >/dev/null 2>&1; then
  cli=options
else
  cli=environment
fi
if [ "$cli" = options ]; then
  run="\"$prefix/bin/ecc-worker\" run --campaign $campaign"
  # The wrapper already defaults to this directory; name it only when it differs.
  [ "$state" = "$HOME/ecc-data/$campaign" ] || run="$run --state-dir \"$state\""
else
  run="ECC_CAMPAIGN=$campaign ECC_STATE_DIR=\"$state\" ECC_API_KEY_FILE=\"$keyfile\" \"$prefix/bin/ecc-worker\""
fi
cat <<NEXT

Installed. Start a worker any time with:
  $run
Stop it with Ctrl-C: it finishes its round, uploads and saves. Keep
$state; the run resumes from it.
NEXT
if [ "$cli" = options ]; then
  cat <<NEXT
"$prefix/bin/ecc-worker" --help lists every option. With $prefix/bin on your
PATH that is: ecc-worker run --campaign $campaign
NEXT
fi

if ! curl -fsS "$api/v1/campaigns" 2>/dev/null | tr -d ' \n' | grep -q '"multicurve_enabled":true'; then
  cat <<NOTE

Note: $api is not yet accepting native workers (all-curves release is off;
see $api/v1/campaigns). Until then only the NVIDIA Docker worker on the
dashboard is accepted. Start the command above once it is on.
NOTE
  exit 0
fi

[ "$tty" = yes ] && [ "${ECC_START:-ask}" != no ] || exit 0
printf 'Start the worker now? [Y/n] ' >/dev/tty
IFS= read -r answer </dev/tty || answer=n
case "$answer" in [nN]*) exit 0 ;; esac
trap - EXIT INT TERM
rm -rf "$work"
if [ "$cli" = options ]; then
  exec "$prefix/bin/ecc-worker" run --campaign "$campaign" --state-dir "$state" </dev/tty
fi
ECC_CAMPAIGN=$campaign ECC_STATE_DIR=$state ECC_API_KEY_FILE=$keyfile exec "$prefix/bin/ecc-worker" </dev/tty

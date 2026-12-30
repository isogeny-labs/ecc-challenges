#!/bin/sh
# Download, build and start the ECC Challenges worker on Linux or macOS.
#
#   curl -fsSL https://ecc-challenges.com/install.sh | sh
#   curl -fsSL https://ecc-challenges.com/install.sh | ECC_CAMPAIGN=ecc2-131 sh
#
# Installs to ~/.local/ecc-challenges without root, asks for your API key once
# (saved to ~/.config/ecc-challenges/api-key, mode 0600) and offers to start a
# worker. It sets the worker up as a per-user service (launchd on macOS,
# systemd --user on Linux) so starting, stopping and reading logs are short
# commands; where no user service manager exists it prints the start command
# instead. Run it again to update. Settings: ECC_CAMPAIGN (default eccp-131),
# ECC_API_KEY (saves the key without prompting; the dashboard's copy-ready
# command sets it), ECC_PREFIX, ECC_STATE_DIR, ECC_REF (git ref, default tested
# release), ECC_SERVICE=no (keep the worker in this terminal instead of
# installing a per-user service), ECC_START=no. Needs curl, tar, python3 3.10+
# and a C++17 compiler; this script names the packages to install if one is
# missing. Source: deploy/native/install.sh at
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

# The campaign names the service unit and the launchd label, so it must be a
# usable name before anything is written under those names.
case "$campaign" in
  *[!a-zA-Z0-9_-]* | "") die "ECC_CAMPAIGN=$campaign is not a usable campaign name" ;;
esac

# KEY-CHECK-BEGIN: tests/test_installer.py extracts and runs this block.
# key_problem prints why its argument is not a usable API key and exits 1; a
# well-formed key prints nothing and exits 0. The pattern is the key wire
# format of src/ecc_challenges/security.py (KEY_PATTERN); the drift test in
# tests/test_installer.py keeps this copy in step with it and with the
# worker's own check, so a format change cannot pass the installer and then
# kill the worker.
key_problem() {
  printf '%s' "$1" | "$PYTHON" -c '
import re, sys
key = sys.stdin.read().strip()
pattern = re.compile(r"ecc1_[0-9a-f]{24}_[A-Za-z0-9_-]{43}")
if pattern.fullmatch(key):
    sys.exit(0)
if not key:
    print("it is empty")
elif not key.startswith("ecc1_"):
    print("it does not start with ecc1_")
elif len(key) != 73:
    print(f"it has {len(key)} characters; a key has exactly 73")
else:
    print("it has the wrong characters; a key is ecc1_ + 24 hex digits + _ + 43 urlsafe characters")
sys.exit(1)
'
}
# KEY-CHECK-END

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

save_key() {
  mkdir -p "$(dirname "$keyfile")"
  (umask 077; printf '%s\n' "$1" >"$keyfile")
  chmod 0600 "$keyfile"
  say "saved the key to $keyfile"
}

# A saved key the worker would reject is as bad as no key: say so here, where
# the fix is obvious, instead of dying with a ValueError at the first start.
# Keys are shown once, so a wrong-length file is a truncated copy of a key
# that still exists; name the defect and offer to save a fresh one.
if [ -n "${ECC_API_KEY:-}" ]; then
  # Copy-ready command from the dashboard: save the key, then hand the worker
  # the file only (it refuses a key given both ways).
  key=$(printf '%s' "$ECC_API_KEY" | tr -d '[:space:]')
  if ! problem=$(key_problem "$key"); then
    die "ECC_API_KEY is not a valid API key: $problem; copy it again from $api/dashboard"
  fi
  save_key "$key"
  unset ECC_API_KEY
elif [ -s "$keyfile" ] && key_problem "$(cat "$keyfile")" >/dev/null; then
  :
else
  if [ -s "$keyfile" ]; then
    problem=$(key_problem "$(cat "$keyfile")") || true
    say "the key in $keyfile is not valid; it will be replaced: $problem"
  fi
  [ "$tty" = yes ] || die "no valid API key at $keyfile; create one at $api/dashboard and run its copy-ready command, or save the key there and run this again"
  say "paste the API key from $api/dashboard (input is hidden), then press Enter"
  stty -echo </dev/tty 2>/dev/null || true
  IFS= read -r key </dev/tty || key=
  stty echo </dev/tty 2>/dev/null || true
  echo
  key=$(printf '%s' "$key" | tr -d '[:space:]')
  if ! problem=$(key_problem "$key"); then
    die "that key is not valid: $problem; create a fresh one at $api/dashboard and run this again"
  fi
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

# Run the worker as a per-user service when the platform has one: launchd on
# macOS, systemd --user on Linux, both without root. The service survives
# logout and reboot, and start/stop/logs become short commands. Without a
# user service manager, or with ECC_SERVICE=no, keep the old behaviour: print
# the start command and run the worker in this terminal.
service=          # launchctl target (macOS) or systemd unit name (Linux)
foreground=yes    # no service manager: run the worker in this terminal
if [ "${ECC_SERVICE:-auto}" != no ]; then
case "$os" in
  Darwin)
    label="com.ecc-challenges.worker.$campaign"
    log="$HOME/Library/Logs/$label.log"
    plist="$work/$label.plist"
    # Fill the repo's launchd template: state directory, log file, label and
    # campaign. Replacement order matters: the state path and the label are
    # filled before the remaining @HOME@/@PREFIX@ placeholders.
    "$PYTHON" - "$work/deploy/launchd/com.ecc-challenges.worker.plist" "$plist" \
        "$prefix" "$HOME" "$campaign" "$state" "$label" <<'PY'
import sys
src, dst, prefix, home, campaign, state, label = sys.argv[1:8]
text = open(src).read()
text = text.replace("@HOME@/ecc-data/eccp-131", state)
text = text.replace("ecc-worker.log", f"{label}.log")
text = text.replace("<string>com.ecc-challenges.worker</string>", f"<string>{label}</string>")
text = text.replace("<string>eccp-131</string>", f"<string>{campaign}</string>")
text = text.replace("@PREFIX@", prefix).replace("@HOME@", home)
# The template changed shape and a replacement silently did nothing: fail
# loudly rather than install a plist for the wrong campaign or state.
assert "@HOME@" not in text and "@PREFIX@" not in text, "launchd template placeholders left"
assert f"<string>{campaign}</string>" in text, "launchd template campaign not filled"
open(dst, "w").write(text)
PY
    service="gui/$(id -u)/$label"
    foreground=no
    ;;
  Linux)
    if systemctl --user show-environment >/dev/null 2>&1; then
      service="ecc-worker-$campaign"
      mkdir -p "$HOME/.config/systemd/user"
      cat > "$HOME/.config/systemd/user/$service.service" <<UNIT
[Unit]
Description=ECC Challenges worker ($campaign)
Documentation=https://github.com/isogeny-labs/ecc-challenges/blob/main/docs/running-a-worker.md
After=network-online.target
Wants=network-online.target

[Service]
Type=exec
ExecStart=$prefix/bin/ecc-worker
Environment="ECC_CAMPAIGN=$campaign"
Environment="ECC_STATE_DIR=$state"
Environment="ECC_API_KEY_FILE=$keyfile"
# SIGTERM: the worker finishes its round, uploads and saves.
KillSignal=SIGTERM
TimeoutStopSec=150
Restart=on-failure
RestartSec=30

[Install]
WantedBy=default.target
UNIT
      systemctl --user daemon-reload
      foreground=no
    fi
    ;;
esac
fi  # ECC_SERVICE=no: no service is installed and foreground stays yes

if [ "$foreground" = yes ]; then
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
else
  cat <<NEXT

Installed. The worker for $campaign is set up as a per-user background
service: it survives logout and reboot. Keep $state; the run resumes from it.
NEXT
  case "$os" in
    Darwin)
      cat <<NEXT
  stop:   launchctl bootout $service   (finishes its round, uploads and saves)
  start:  launchctl bootstrap gui/$(id -u) "$HOME/Library/LaunchAgents/$label.plist"
  logs:   tail -F $log
  remove: launchctl bootout $service && rm "$HOME/Library/LaunchAgents/$label.plist"
NEXT
      ;;
    Linux)
      cat <<NEXT
  stop:   systemctl --user stop $service   (finishes its round, uploads and saves)
  start:  systemctl --user start $service
  logs:   journalctl --user -fu $service
  remove: systemctl --user disable --now $service && rm "$HOME/.config/systemd/user/$service.service" && systemctl --user daemon-reload
NEXT
      if [ "$(loginctl show-user "$(id -un)" -p Linger --value 2>/dev/null)" != yes ]; then
        echo "  note:   run 'sudo loginctl enable-linger $(id -un)' so the service also starts at boot"
      fi
      ;;
  esac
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
case "$answer" in [nN]*)
  if [ "$foreground" = no ] && [ "$os" = Darwin ]; then
    echo "Enable the service at your next login with:"
    echo "  mkdir -p \"$HOME/Library/LaunchAgents\""
    echo "  cp \"$plist\" \"$HOME/Library/LaunchAgents/\""
    echo "  launchctl bootstrap gui/$(id -u) \"$HOME/Library/LaunchAgents/$label.plist\""
  fi
  exit 0 ;;
esac

# No service manager (or ECC_SERVICE=no): the worker runs here, in the form
# the binary that was just built accepts.
if [ "$foreground" = yes ]; then
  trap - EXIT INT TERM
  rm -rf "$work"
  if [ "$cli" = options ]; then
    exec "$prefix/bin/ecc-worker" run --campaign "$campaign" --state-dir "$state" </dev/tty
  fi
  ECC_CAMPAIGN=$campaign ECC_STATE_DIR=$state ECC_API_KEY_FILE=$keyfile exec "$prefix/bin/ecc-worker" </dev/tty
fi

case "$os" in
  Darwin)
    # bootout first so an update replaces a running instance; both commands
    # keep the saved state (bootout lets the worker finish, upload and save).
    launchctl bootout "$service" 2>/dev/null || true
    mkdir -p "$HOME/Library/LaunchAgents"
    cp "$plist" "$HOME/Library/LaunchAgents/"
    launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/$label.plist"
    follow="tail -F $log"
    ;;
  Linux)
    systemctl --user restart "$service"
    systemctl --user enable "$service"
    follow="journalctl --user -fu $service"
    ;;
esac

echo
echo "The worker is running. Ctrl-C only detaches from the logs below; the"
echo "service keeps running. Stop it with the stop command printed above."
$follow

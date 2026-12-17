#!/bin/sh
# Print the shared runtime interpreter on stdout. Diagnostics stay on stderr.
# Refuses system Python and the Codex interpreter. Does not install the
# checkout into the environment.
set -eu

COMPONENT="${1:-core}"
MODE="--check"
case "${2:-}" in
  --check|"") MODE="--check" ;;
  --install|--ensure) MODE="--install" ;;
  *)
    echo "yeti-runtime: second argument must be --check or --install" >&2
    exit 1
    ;;
esac
case "$COMPONENT" in
  core|host-bio) ;;
  dev)
    echo "yeti-runtime: this tree has no development environment" >&2
    exit 1
    ;;
  *)
    echo "yeti-runtime: component must be core or host-bio" >&2
    exit 1
    ;;
esac

ROOT=$(CDPATH= cd -- "$(dirname "$0")/.." && pwd -P)
if [ -n "${YETI_RUNTIME_ROOT:-}" ]; then
  case "$YETI_RUNTIME_ROOT" in
    "$ROOT"/*) ;;
    *)
      echo "yeti-runtime: YETI_RUNTIME_ROOT must stay inside $ROOT" >&2
      exit 1
      ;;
  esac
  RUNTIME="$YETI_RUNTIME_ROOT"
else
  RUNTIME="$ROOT/runtime"
fi
LOCKDIR="$ROOT/mcp-footprinting-agent"
digest_stream() {
  if command -v shasum >/dev/null 2>&1; then
    shasum -a 256 | awk '{print $1}'
  elif command -v sha256sum >/dev/null 2>&1; then
    sha256sum | awk '{print $1}'
  else
    echo "yeti-runtime: need shasum or sha256sum to verify the lock and the uv tarball" >&2
    exit 1
  fi
}
digest_file() {
  digest_stream < "$1"
}
case "$COMPONENT" in
  core)
    DIGEST=$(digest_file "$LOCKDIR/requirements-runtime-core.lock")
    ;;
  host-bio)
    DIGEST=$(digest_file "$LOCKDIR/requirements-runtime-host-bio.lock")
    ;;
esac
EXPECTED="$RUNTIME/envs/${COMPONENT}-${DIGEST}/bin/python"
UV="$RUNTIME/bin/uv"
PIN="$ROOT/release/uv-pin.txt"

target_key() {
  os_name=$(uname -s)
  arch_name=$(uname -m)
  case "$os_name:$arch_name" in
    Darwin:arm64) printf '%s\n' darwin-arm64 ;;
    Darwin:x86_64) printf '%s\n' darwin-x86_64 ;;
    Linux:aarch64|Linux:arm64) printf '%s\n' linux-arm64 ;;
    Linux:x86_64) printf '%s\n' linux-x86_64 ;;
    *) printf '\n' ;;
  esac
}

pin_value() {
  key=$1
  awk -v k="$key" '$1 == k { sub(/^[^ ]+ /, ""); print; exit }' "$PIN"
}

bootstrap_uv() {
  if [ -x "$UV" ]; then
    return 0
  fi
  if [ ! -f "$PIN" ]; then
    echo "yeti-runtime: uv pin is missing: $PIN" >&2
    exit 1
  fi
  key=$(target_key)
  if [ -z "$key" ]; then
    echo "yeti-runtime: no pinned uv for $(uname -s) $(uname -m)" >&2
    exit 1
  fi
  spec=$(pin_value "$key")
  url=$(printf '%s\n' "$spec" | awk '{print $1}' | sed 's/^url=//')
  want=$(printf '%s\n' "$spec" | awk '{print $2}' | sed 's/^sha256=//')
  if [ -z "$url" ] || [ -z "$want" ]; then
    echo "yeti-runtime: uv pin for $key is incomplete" >&2
    exit 1
  fi
  if ! command -v curl >/dev/null 2>&1 || ! command -v tar >/dev/null 2>&1; then
    echo "yeti-runtime: curl and tar are required to install the pinned uv" >&2
    exit 1
  fi
  tmp=$(mktemp -d)
  archive="$tmp/uv.tar.gz"
  if ! curl -fsSL "$url" -o "$archive"; then
    rm -rf "$tmp"
    echo "yeti-runtime: failed to download the pinned uv" >&2
    exit 1
  fi
  got=$(digest_file "$archive")
  if [ "$got" != "$want" ]; then
    rm -rf "$tmp"
    echo "yeti-runtime: uv tarball checksum does not match release/uv-pin.txt" >&2
    exit 1
  fi
  tar -xzf "$archive" -C "$tmp"
  found=$(find "$tmp" -type f -name uv | awk 'NR==1 { print; exit }')
  if [ -z "$found" ]; then
    rm -rf "$tmp"
    echo "yeti-runtime: uv tarball did not contain a uv binary" >&2
    exit 1
  fi
  mkdir -p "$RUNTIME/bin"
  if [ ! -x "$UV" ]; then
    cp "$found" "$UV"
    chmod 755 "$UV"
  fi
  rm -rf "$tmp"
}

if [ "${YETI_RUNTIME_BOOTSTRAP:-}" = "plan" ]; then
  if [ -x "$UV" ]; then
    echo "yeti-runtime: plan uv=reuse path=runtime/bin/uv" >&2
  else
    echo "yeti-runtime: plan uv=fetch-pinned target=$(target_key) pin=release/uv-pin.txt" >&2
  fi
  if [ -x "$EXPECTED" ]; then
    echo "yeti-runtime: plan interpreter=reuse component=$COMPONENT" >&2
  else
    echo "yeti-runtime: plan interpreter=install component=$COMPONENT python=3.12.13 lock=mcp-footprinting-agent/requirements-runtime-${COMPONENT}.lock" >&2
  fi
  echo "yeti-runtime: plan writes=none" >&2
  exit 0
fi

reuse() {
  if [ ! -x "$EXPECTED" ]; then
    echo "yeti-runtime: interpreter missing: $EXPECTED" >&2
    return 1
  fi
  "$EXPECTED" "$ROOT/scripts/yeti_runtime.py" --component "$COMPONENT" --check
}

install_hint() {
  case "$COMPONENT" in
    dev)
      echo "yeti-runtime: run scripts/setup_mcp_venv.sh --dev to install the dev environment. Tests do not create it." >&2
      ;;
    host-bio)
      echo "yeti-runtime: run scripts/setup_mcp_venv.sh --host-bio to install local BAM support. Startup does not create it." >&2
      ;;
    *)
      echo "yeti-runtime: run scripts/setup_mcp_venv.sh to install core. Startup does not create it." >&2
      ;;
  esac
}

if reuse; then
  exit 0
fi
if [ "$MODE" != "--install" ]; then
  install_hint
  exit 1
fi

export UV_PYTHON_INSTALL_DIR="$RUNTIME/python"
export UV_CACHE_DIR="$RUNTIME/uv-cache"
export UV_NO_MODIFY_PATH=1
export UV_NO_PROJECT=1
export UV_MANAGED_PYTHON=1
unset VIRTUAL_ENV || true

if [ ! -x "$UV" ]; then
  bootstrap_uv
fi
if [ ! -x "$UV" ]; then
  echo "yeti-runtime: pinned uv is still missing at $UV. A uv on PATH is not used." >&2
  exit 1
fi
if ! BOOT=$("$UV" python find --managed-python --no-project 3.12.13 2>/dev/null); then
  "$UV" python install 3.12.13 >&2
  BOOT=$("$UV" python find --managed-python --no-project 3.12.13)
fi
case "$BOOT" in
  "$UV_PYTHON_INSTALL_DIR"/*) ;;
  *)
    echo "yeti-runtime: $BOOT is outside $UV_PYTHON_INSTALL_DIR. Refusing this interpreter." >&2
    exit 1
    ;;
esac
case "$BOOT" in
  *codex-runtimes*)
    echo "yeti-runtime: refusing Codex interpreter $BOOT" >&2
    exit 1
    ;;
esac

exec "$BOOT" "$ROOT/scripts/yeti_runtime.py" --component "$COMPONENT" --install

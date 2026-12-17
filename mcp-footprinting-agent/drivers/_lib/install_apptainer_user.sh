#!/usr/bin/env bash
# Install a pinned, relocatable, unprivileged Apptainer under the user's home.
set -euo pipefail

VERSION="1.4.5"; PREFIX=""; HELLO_TAR=""; FORCE=0
while [ $# -gt 0 ]; do
  case "$1" in
    --version) VERSION="$2"; shift 2;;
    --prefix) PREFIX="$2"; shift 2;;
    --hello-world-tar) HELLO_TAR="$2"; shift 2;;
    --force) FORCE=1; shift;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done

case "$VERSION" in
  *[!0-9.]*|.*|*.) echo "invalid Apptainer version: $VERSION" >&2; exit 2;;
esac
case "$(uname -s)" in
  Darwin)
    echo "Apptainer user install requires Linux (x86_64). On macOS use FOOTPRINT_MCP_CONTAINER_RUNTIME=docker or run over SSH on the HPC execution host." >&2
    exit 4;;
esac
case "$PREFIX" in ""|"{"*) PREFIX="$HOME/.local/apptainer/$VERSION";; esac
case "$HELLO_TAR" in "{"*) HELLO_TAR="";; esac

BIN="$PREFIX/bin/apptainer"
LINK_DIR="$HOME/.local/bin"
LINK="$LINK_DIR/apptainer"
if [ "$FORCE" -eq 0 ] && [ -x "$BIN" ]; then
  INSTALLED="$($BIN version 2>/dev/null || true)"
  case "$INSTALLED" in
    *"$VERSION"*) echo "[apptainer-install] already installed: $INSTALLED";;
    *) echo "[apptainer-install] $BIN exists but is not version $VERSION; use force=true" >&2; exit 3;;
  esac
else
  WORK="${TMPDIR:-/tmp}/mcp-apptainer-${USER:-user}-${VERSION}-$$"
  trap 'rm -rf "$WORK"' EXIT
  mkdir -p "$WORK" "$(dirname "$PREFIX")"
  download() {
    if command -v curl >/dev/null 2>&1; then
      curl -fL --retry 3 -o "$2" "$1"
    elif command -v wget >/dev/null 2>&1; then
      wget -O "$2" "$1"
    else
      echo "curl or wget is required on the installation host" >&2; exit 4
    fi
  }
  if [ "$FORCE" -eq 1 ]; then
    rm -rf "$PREFIX"
  fi
  echo "[apptainer-install] installing v$VERSION without sudo under $PREFIX"
  if command -v rpm2cpio >/dev/null 2>&1 && command -v cpio >/dev/null 2>&1; then
    INSTALLER="$WORK/install-unprivileged.sh"
    URL="https://raw.githubusercontent.com/apptainer/apptainer/v${VERSION}/tools/install-unprivileged.sh"
    download "$URL" "$INSTALLER"
    bash "$INSTALLER" -v "$VERSION" "$PREFIX"
  else
    # Minimal HPC installations commonly lack rpm2cpio/cpio. Fall back to the
    # release .deb, using only ar+tar, and retain the usr/{bin,libexec,share}
    # hierarchy beneath an architecture directory like the official installer.
    command -v ar >/dev/null 2>&1 || { echo "ar is required for .deb extraction" >&2; exit 4; }
    command -v tar >/dev/null 2>&1 || { echo "tar is required for .deb extraction" >&2; exit 4; }
    ARCH="$(uname -m)"
    [ "$ARCH" = "x86_64" ] || { echo "the release .deb fallback supports x86_64 only" >&2; exit 4; }
    DEB="$WORK/apptainer_${VERSION}_amd64.deb"
    DEB_URL="https://github.com/apptainer/apptainer/releases/download/v${VERSION}/apptainer_${VERSION}_amd64.deb"
    download "$DEB_URL" "$DEB"
    mkdir -p "$WORK/deb" "$WORK/root" "$PREFIX/$ARCH"
    (cd "$WORK/deb" && ar x "$DEB")
    DATA_ARCHIVE="$(find "$WORK/deb" -maxdepth 1 -type f -name 'data.tar.*' -print -quit)"
    [ -n "$DATA_ARCHIVE" ] || { echo "no data.tar archive in $DEB" >&2; exit 5; }
    tar -xf "$DATA_ARCHIVE" -C "$WORK/root"
    [ -x "$WORK/root/usr/bin/apptainer" ] || { echo "deb lacks usr/bin/apptainer" >&2; exit 5; }
    cp -a "$WORK/root/usr/." "$PREFIX/$ARCH/"
    [ ! -d "$WORK/root/etc" ] || cp -a "$WORK/root/etc" "$PREFIX/$ARCH/"
    [ ! -d "$WORK/root/var" ] || cp -a "$WORK/root/var" "$PREFIX/$ARCH/"
    mkdir -p "$PREFIX/bin"
    cat > "$PREFIX/bin/apptainer" <<'WRAPPER'
#!/usr/bin/env bash
ME="$(realpath "$0")"
BASE="${ME%/*/*}"
ARCH="$(uname -m)"
exec "$BASE/$ARCH/bin/apptainer" "$@"
WRAPPER
    chmod +x "$PREFIX/bin/apptainer"
    ln -sfn apptainer "$PREFIX/bin/singularity"
    echo "[apptainer-install] used .deb extraction fallback (rpm2cpio/cpio unavailable)"
  fi
fi

[ -x "$BIN" ] || { echo "installer did not create $BIN" >&2; exit 5; }
mkdir -p "$LINK_DIR"
ln -sfn "$BIN" "$LINK"
ACTUAL="$($BIN version)"
case "$ACTUAL" in
  *"$VERSION"*) ;;
  *) echo "version verification failed: expected $VERSION, got $ACTUAL" >&2; exit 6;;
esac

echo "APPTAINER_BIN=$BIN"
echo "APPTAINER_LINK=$LINK"
echo "APPTAINER_VERSION=$ACTUAL"

if [ -n "$HELLO_TAR" ]; then
  [ -s "$HELLO_TAR" ] || { echo "hello-world archive not found: $HELLO_TAR" >&2; exit 7; }
  TEST_DIR="${TMPDIR:-/tmp}/mcp-apptainer-test-${USER:-user}-$$"
  mkdir -p "$TEST_DIR"
  TEST_SIF="$TEST_DIR/docker_hello.sif"
  "$BIN" build --force "$TEST_SIF" "docker-archive://$HELLO_TAR"
  "$BIN" run "$TEST_SIF"
  echo "HELLO_SIF=$TEST_SIF"
  echo "HELLO_TEST=passed"
fi

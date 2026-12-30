#!/usr/bin/env bash
# Build Bourne, BoringSSL, and the Bourne-backed lsquic http_server.
# Usage: ./compile.sh
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WORKSPACE="$(cd "$ROOT/../.." && pwd)"
BOURNE_SRC="$WORKSPACE/Bourne"
BUILD="$ROOT/build"
BORINGSSL="$BUILD/boringssl"
WWW="$ROOT/www"
CERTS="$ROOT/certs"

die() {
  printf 'compile: %s\n' "$*" >&2
  exit 1
}

need_cmd() {
  command -v "$1" >/dev/null 2>&1 || die "missing command: $1"
}

need_cmd cmake
need_cmd make
need_cmd gcc
need_cmd g++
need_cmd git
need_cmd openssl
need_cmd python3

if [[ ! -f /usr/include/event2/event.h ]]; then
  if command -v dnf >/dev/null 2>&1; then
    sudo dnf install -y libevent-devel
  else
    die "libevent headers not found; install libevent-devel"
  fi
fi

[[ -d "$BOURNE_SRC" ]] || die "missing Bourne tree: $BOURNE_SRC"
if [[ -e "$ROOT/Bourne" && ! -L "$ROOT/Bourne" ]]; then
  die "$ROOT/Bourne exists and is not a symlink"
fi
ln -sfn "$BOURNE_SRC" "$ROOT/Bourne"

echo "compile: building Bourne userspace library and kernel module"
make -C "$BOURNE_SRC" lib
make -C "$BOURNE_SRC" kernel

echo "compile: initializing lsquic submodules"
git -C "$ROOT" submodule update --init --recursive

mkdir -p "$BUILD"
if [[ ! -d "$BORINGSSL/.git" ]]; then
  echo "compile: cloning BoringSSL"
  git clone --depth 1 https://github.com/google/boringssl.git "$BORINGSSL"
fi

if [[ ! -f "$BORINGSSL/libssl.a" && ! -f "$BORINGSSL/ssl/libssl.a" ]] || \
   [[ ! -f "$BORINGSSL/libcrypto.a" && ! -f "$BORINGSSL/crypto/libcrypto.a" ]]; then
  echo "compile: building BoringSSL"
  cmake -S "$BORINGSSL" -B "$BORINGSSL" -DCMAKE_BUILD_TYPE=Release
  cmake --build "$BORINGSSL" -j"$(nproc)"
fi

echo "compile: building lsquic http_server"
cmake -S "$ROOT" -B "$BUILD/lsquic" \
  -DCMAKE_BUILD_TYPE=Release \
  -DLSQUIC_TESTS=OFF \
  -DLSQUIC_BIN=ON \
  -DLIBSSL_DIR="$BORINGSSL"
cmake --build "$BUILD/lsquic" -j"$(nproc)" --target http_server

mkdir -p "$WWW" "$CERTS"
if [[ ! -f "$CERTS/cert.pem" || ! -f "$CERTS/key.pem" ]]; then
  echo "compile: generating TLS certificate"
  openssl req -x509 -newkey rsa:2048 -sha256 -days 365 -nodes \
    -subj "/CN=localhost" \
    -addext "subjectAltName=DNS:localhost,IP:127.0.0.1" \
    -keyout "$CERTS/key.pem" \
    -out "$CERTS/cert.pem"
fi

make_payload() {
  local name="$1"
  local bytes="$2"
  local path="$WWW/$name"
  if [[ ! -f "$path" || "$(stat -c %s "$path")" != "$bytes" ]]; then
    dd if=/dev/zero of="$path" bs="$bytes" count=1 status=none
  fi
}

make_payload 4K $((4 * 1024))
make_payload 32K $((32 * 1024))
make_payload 256K $((256 * 1024))
make_payload 2048K $((2048 * 1024))

echo "compile: ready"
echo "  http_server: $BUILD/lsquic/bin/http_server"
echo "  cert:        $CERTS/cert.pem"
echo "  www:         $WWW"

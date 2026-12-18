#!/usr/bin/env bash
# Build libsecp256k1 from a Bitcoin ABC checkout and install it in the sieve
# package. The library shipped by Linux distributions can't be used because it
# lacks Bitcoin ABC's Schnorr module.
#
# Usage: contrib/build_libsecp256k1.sh /path/to/bitcoin-abc
set -euo pipefail

if [ $# -ne 1 ] || [ ! -f "$1/src/secp256k1/CMakeLists.txt" ]; then
  echo "Usage: $0 /path/to/bitcoin-abc" >&2
  exit 1
fi

SOURCE_DIR="$(cd "$1" && pwd)/src/secp256k1"
DEST_DIR="$(cd "$(dirname "$0")/.." && pwd)/src/sieve/_lib"
BUILD_DIR="$(mktemp -d)"
trap 'rm -rf "${BUILD_DIR}"' EXIT

# The source is copied so that the build never writes to the node's checkout.
cp -r "${SOURCE_DIR}" "${BUILD_DIR}/secp256k1"
cd "${BUILD_DIR}/secp256k1"
./autogen.sh
./configure \
  --disable-static --enable-shared \
  --disable-tests --disable-exhaustive-tests --disable-benchmark \
  --enable-module-schnorr

make -j"$(getconf _NPROCESSORS_ONLN)"
mkdir -p "${DEST_DIR}"
cp -L .libs/libsecp256k1.so "${DEST_DIR}/libsecp256k1.so"
echo "Installed ${DEST_DIR}/libsecp256k1.so"

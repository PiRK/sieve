#!/usr/bin/env bash
# Build the library that searches the block filters, and install it in the sieve
# package. Sieve works without it, but restoring a wallet is then many times slower.
set -euo pipefail

CONTRIB_DIR="$(cd "$(dirname "$0")" && pwd)"
DEST_DIR="${CONTRIB_DIR}/../src/sieve/_lib"
case "$(uname -s)" in
  Darwin) NAME=libgcs.dylib ;;
  MINGW*|MSYS*) NAME=libgcs.dll ;;
  *) NAME=libgcs.so ;;
esac

mkdir -p "${DEST_DIR}"
DEST="$(cd "${DEST_DIR}" && pwd)/${NAME}"
# Moved in place at the end, as the previous one may be in use
"${CC:-cc}" -std=c99 -O3 -Wall -Wextra -Werror -fPIC -shared -fvisibility=hidden \
  -o "${DEST}.tmp" "${CONTRIB_DIR}/gcs.c"
mv "${DEST}.tmp" "${DEST}"
echo "Installed ${DEST}"

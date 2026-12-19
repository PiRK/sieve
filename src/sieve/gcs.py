"""BIP158 basic block filters.

A filter is a Golomb-coded set: the sorted hashes of all the scripts that a block
creates or spends, stored as the differences between consecutive values. It can
match a block that has none of our scripts (1 in 784931 per script), but it never
misses one that does.
"""

from __future__ import annotations

import ctypes
import itertools
import logging
import sys
from collections.abc import Iterable
from ctypes import c_char_p, c_int, c_size_t, c_uint32, c_uint64
from pathlib import Path

from .serialize import DeserializationError, Reader, hash256, ser_compact_size

log = logging.getLogger(__name__)

BASIC_FILTER_TYPE = 0

_P = 19
_M = 784931

_MASK = (1 << 64) - 1

_LIBRARY_NAME = {
    "darwin": "libgcs.dylib",
    "win32": "libgcs.dll",
}.get(sys.platform, "libgcs.so")


def _load() -> ctypes.CDLL | None:
    try:
        lib = ctypes.CDLL(str(Path(__file__).parent / "_lib" / _LIBRARY_NAME))
    except OSError:
        log.warning(
            "Searching the blocks will be slow. Run contrib/build_libgcs.sh to make it "
            "much faster."
        )
        return None
    lib.sieve_match_any.argtypes = [
        c_char_p,
        c_size_t,
        c_uint64,
        c_char_p,
        c_char_p,
        ctypes.POINTER(c_uint32),
        c_size_t,
    ]
    lib.sieve_match_any.restype = c_int
    return lib


_lib = _load()


def siphash(k0: int, k1: int, data: bytes) -> int:
    """SipHash-2-4"""
    v0 = 0x736F6D6570736575 ^ k0
    v1 = 0x646F72616E646F6D ^ k1
    v2 = 0x6C7967656E657261 ^ k0
    v3 = 0x7465646279746573 ^ k1

    full = len(data) // 8
    last = (len(data) & 0xFF) << 56 | int.from_bytes(data[full * 8 :], "little")
    words = [int.from_bytes(data[i * 8 : i * 8 + 8], "little") for i in range(full)]
    words.append(last)

    # The rounds are inlined, because this is the hot path of a wallet rescan.
    for word, rounds in [*((w, 2) for w in words), (None, 4)]:
        if word is None:
            v2 ^= 0xFF
            word = 0
        v3 ^= word
        for _ in range(rounds):
            v0 = (v0 + v1) & _MASK
            v1 = ((v1 << 13) & _MASK | v1 >> 51) ^ v0
            v0 = (v0 << 32) & _MASK | v0 >> 32
            v2 = (v2 + v3) & _MASK
            v3 = ((v3 << 16) & _MASK | v3 >> 48) ^ v2
            v0 = (v0 + v3) & _MASK
            v3 = ((v3 << 21) & _MASK | v3 >> 43) ^ v0
            v2 = (v2 + v1) & _MASK
            v1 = ((v1 << 17) & _MASK | v1 >> 47) ^ v2
            v2 = (v2 << 32) & _MASK | v2 >> 32
        v0 ^= word
    return v0 ^ v1 ^ v2 ^ v3


def filter_header(filter_hash: bytes, prev_header: bytes) -> bytes:
    return hash256(filter_hash + prev_header)


class ScriptMatcher:
    """Searches the same scripts in many filters."""

    def __init__(self, scripts: Iterable[bytes]):
        self._scripts = [script for script in scripts if script]
        self._joined = b"".join(self._scripts)
        ends = itertools.accumulate(len(script) for script in self._scripts)
        self._ends = (c_uint32 * len(self._scripts))(*ends)

    def match(self, filter_: bytes, block_hash: bytes) -> bool:
        """Return whether the block may involve any of the scripts."""
        r = Reader(filter_)
        count = r.compact_size()
        data = r.read(r.remaining)
        _check_size(count, data)
        if count == 0 or not self._scripts:
            return False
        if _lib is None:
            return _match_any(count, data, block_hash, self._scripts)
        result: int = _lib.sieve_match_any(
            data,
            len(data),
            count,
            block_hash,
            self._joined,
            self._ends,
            len(self._scripts),
        )
        if result == -1:
            raise DeserializationError("the block filter is truncated")
        if result < 0:
            raise MemoryError
        return result == 1


def _check_size(count: int, data: bytes) -> None:
    # Each element takes at least one bit for its quotient
    if count * (_P + 1) > len(data) * 8:
        raise DeserializationError("the block filter is truncated")


def _match_any(
    count: int, data: bytes, block_hash: bytes, scripts: list[bytes]
) -> bool:
    """Do the same as sieve_match_any in contrib/gcs.c."""
    k0 = int.from_bytes(block_hash[:8], "little")
    k1 = int.from_bytes(block_hash[8:16], "little")
    modulus = count * _M
    wanted = {siphash(k0, k1, script) * modulus >> 64 for script in scripts}
    highest = max(wanted)

    # A string of 0s and 1s is the fastest way to read bits in pure Python. The
    # leading 1 keeps the leading zeros.
    bits = bin(int.from_bytes(b"\x01" + data, "big"))[3:]
    position = 0
    value = 0
    for _ in range(count):
        # The quotient is in unary (as many 1s, then a 0), the remainder in binary.
        end = bits.find("0", position)
        remainder = bits[end + 1 : end + 1 + _P]
        if end < 0 or len(remainder) != _P:
            raise DeserializationError("the block filter is truncated")
        value += (end - position << _P) + int(remainder, 2)
        if value in wanted:
            return True
        if value > highest:
            return False
        position = end + 1 + _P
    return False


def build_filter(block_hash: bytes, scripts: Iterable[bytes]) -> bytes:
    """Return the filter of a block that creates or spends exactly these scripts."""
    elements = {script for script in scripts if script}
    bits = []
    last = 0
    for value in sorted(_hash_scripts(block_hash, elements, len(elements))):
        quotient, remainder = divmod(value - last, 1 << _P)
        bits.append("1" * quotient + "0" + format(remainder, f"0{_P}b"))
        last = value
    data = "".join(bits)
    data += "0" * (-len(data) % 8)
    return (
        ser_compact_size(len(elements))
        + int("1" + data, 2).to_bytes(len(data) // 8 + 1, "big")[1:]
    )


def match_all(filter_: bytes, block_hash: bytes, scripts: Iterable[bytes]) -> bool:
    """Return whether the filter has all these scripts."""
    r = Reader(filter_)
    count = r.compact_size()
    data = r.read(r.remaining)
    _check_size(count, data)
    bits = bin(int.from_bytes(b"\x01" + data, "big"))[3:]
    values = set()
    position = value = 0
    for _ in range(count):
        end = bits.find("0", position)
        remainder = bits[end + 1 : end + 1 + _P]
        if end < 0 or len(remainder) != _P:
            raise DeserializationError("the block filter is truncated")
        value += (end - position << _P) + int(remainder, 2)
        values.add(value)
        position = end + 1 + _P
    return values.issuperset(_hash_scripts(block_hash, scripts, count))


def _hash_scripts(block_hash: bytes, scripts: Iterable[bytes], count: int) -> list[int]:
    k0 = int.from_bytes(block_hash[:8], "little")
    k1 = int.from_bytes(block_hash[8:16], "little")
    return [siphash(k0, k1, s) * (count * _M) >> 64 for s in scripts if s]

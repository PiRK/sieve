"""BIP158 basic block filters.

A filter is a Golomb-coded set: the sorted hashes of all the scripts that a block
creates or spends, stored as the differences between consecutive values. It can
match a block that has none of our scripts (1 in 784931 per script), but it never
misses one that does.
"""

from __future__ import annotations

from collections.abc import Iterable

from .serialize import DeserializationError, Reader, hash256, ser_compact_size

BASIC_FILTER_TYPE = 0

_P = 19
_M = 784931

_MASK = (1 << 64) - 1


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


def match_any(filter_: bytes, block_hash: bytes, scripts: Iterable[bytes]) -> bool:
    """Return whether the block may involve any of these scripts."""
    r = Reader(filter_)
    count = r.compact_size()
    if count == 0:
        return False

    k0 = int.from_bytes(block_hash[:8], "little")
    k1 = int.from_bytes(block_hash[8:16], "little")
    modulus = count * _M
    wanted = {siphash(k0, k1, script) * modulus >> 64 for script in scripts if script}
    if not wanted:
        return False
    highest = max(wanted)

    # A string of 0s and 1s is the fastest way to read bits in pure Python. The
    # leading 1 keeps the leading zeros.
    bits = bin(int.from_bytes(b"\x01" + r.read(r.remaining), "big"))[3:]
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
    # Each element takes more bits than this
    if count * _P > len(data) * 8:
        raise DeserializationError("the block filter is truncated")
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

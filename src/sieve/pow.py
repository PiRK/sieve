"""Proof of work: compact targets and the ASERT difficulty algorithm.

See doc/standards/asert.md in Bitcoin ABC's repository for the specification.
"""

from __future__ import annotations

from .params import AsertAnchor, Network
from .primitives import BlockHeader

BLOCK_SPACING = 600
HALF_LIFE = 2 * 24 * 3600


def bits_to_target(bits: int) -> int:
    """Return 0, which no hash can meet, if bits is not a valid target."""
    size = bits >> 24
    word = bits & 0x007FFFFF
    if bits & 0x00800000:
        return 0
    target = word >> 8 * (3 - size) if size <= 3 else word << 8 * (size - 3)
    return target if target < 1 << 256 else 0


def target_to_bits(target: int) -> int:
    size = (target.bit_length() + 7) // 8
    word = target << 8 * (3 - size) if size <= 3 else target >> 8 * (size - 3)
    # The highest bit is a sign, so it can't be part of the number.
    if word & 0x00800000:
        word >>= 8
        size += 1
    return size << 24 | word


def work(bits: int) -> int:
    """The expected number of hashes needed to find a block."""
    return (1 << 256) // (bits_to_target(bits) + 1)


def asert_bits(
    anchor: AsertAnchor, height: int, parent_time: int, max_target: int
) -> int:
    """The difficulty of the block at this height, given its parent's time."""
    # How late the chain is on its ideal schedule. It is measured between the
    # parents of the two blocks, as this block's own time must not matter.
    drift = (parent_time - anchor.parent_time) - BLOCK_SPACING * (
        height - anchor.height
    )
    # The C++ division truncates towards 0, while Python's // rounds down.
    exponent = abs(drift) * 65536 // HALF_LIFE
    if drift < 0:
        exponent = -exponent

    shifts, frac = exponent >> 16, exponent & 0xFFFF
    # Cubic approximation of 2^(frac / 65536), in 16 bits fixed point.
    factor = 65536 + (
        (195766423245049 * frac + 971821376 * frac**2 + 5127 * frac**3 + (1 << 47))
        >> 48
    )
    target = bits_to_target(anchor.bits) * factor
    shifts -= 16
    target = target >> -shifts if shifts <= 0 else target << shifts
    return target_to_bits(min(max(target, 1), max_target))


def expected_bits(network: Network, height: int, parent: BlockHeader, time: int) -> int:
    """The only difficulty allowed for a block with this height and time."""
    if network.asert_anchor is None:
        return parent.bits
    if network.allow_min_difficulty and time > parent.time + 2 * BLOCK_SPACING:
        return target_to_bits(network.max_target)
    return asert_bits(network.asert_anchor, height, parent.time, network.max_target)

"""Find out which of several filters is the right one for a block.

A filter has the scripts of the outputs that the block creates, and of those that it
spends. The first ones are in the block. The second ones are not, but almost all the
inputs reveal them: an address is the hash of a public key or of a script, and that is
what is needed to spend its coins.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

from .gcs import build_filter, match_all
from .primitives import Block, OutPoint
from .script import OP_RETURN, p2pkh_script, p2sh_script
from .serialize import DeserializationError

OP_PUSHDATA1 = 0x4C
OP_PUSHDATA2 = 0x4D
OP_PUSHDATA4 = 0x4E
OP_1NEGATE = 0x4F
OP_1 = 0x51
OP_16 = 0x60
OP_IF = 0x63
OP_NOTIF = 0x64
# The last one that has a meaning
OP_REVERSEBYTES = 0xBC


@dataclass
class BlockScripts:
    # Those in the block itself
    certain: set[bytes] = field(default_factory=set)
    # Those revealed by the inputs. They can only be wrong for an output that is not
    # standard, so that only a miner can create it.
    revealed: set[bytes] = field(default_factory=set)
    # Whether some inputs don't reveal what they spend
    is_complete: bool = True


def plausible_filters(block: Block, filters: Mapping[bytes, bytes]) -> set[bytes]:
    """Return the keys of the filters that can be the right one for this block."""
    scripts = block_scripts(block)
    block_hash = block.header.hash

    def keep(keys: set[bytes], wanted: set[bytes]) -> set[bytes]:
        result = set()
        for key in keys:
            try:
                if match_all(filters[key], block_hash, wanted):
                    result.add(key)
            except DeserializationError:
                pass
        return result

    plausible = keep(set(filters), scripts.certain)
    # What follows is a bit less certain, so it is only used to choose one
    if len(plausible) > 1:
        plausible = keep(plausible, scripts.revealed) or plausible
    if len(plausible) > 1 and scripts.is_complete:
        exact = build_filter(block_hash, scripts.certain | scripts.revealed)
        plausible = {key for key in plausible if filters[key] == exact} or plausible
    return plausible


def block_scripts(block: Block) -> BlockScripts:
    result = BlockScripts()
    created = {}
    for tx in block.txs:
        for index, output in enumerate(tx.outputs):
            created[OutPoint(tx.txid, index)] = output.script
            if output.script[:1] != bytes([OP_RETURN]):
                result.certain.add(output.script)
    for tx in block.txs:
        if tx.is_coinbase:
            continue
        for input_ in tx.inputs:
            if input_.prevout in created:
                result.certain.add(created[input_.prevout])
            elif script := revealed_script(input_.script):
                result.revealed.add(script)
            else:
                result.is_complete = False
    result.certain.discard(b"")
    return result


def revealed_script(input_script: bytes) -> bytes | None:
    """Return the script of the output that is spent, or None if it is not certain."""
    pushes = _read_pushes(input_script)
    if not pushes:
        return None
    *others, last = pushes
    if _is_pubkey(last):
        if len(others) == 1 and _is_signature(others[0]) and not _can_be_script(last):
            return p2pkh_script(last)
        return None
    # An output without address, such as a bare public key, is spent with signatures
    if _is_signature(last) or not _can_be_script(last):
        return None
    return p2sh_script(last)


def _is_pubkey(data: bytes) -> bool:
    return (len(data) == 33 and data[0] in (2, 3)) or (
        len(data) == 65 and data[0] in (4, 6, 7)
    )


def _is_signature(data: bytes) -> bool:
    is_schnorr = len(data) == 65
    is_ecdsa = 9 <= len(data) <= 73 and data[0] == 0x30 and data[1] == len(data) - 3
    return is_schnorr or is_ecdsa


def _read_pushes(script: bytes) -> list[bytes] | None:
    """Return what the script pushes, or None if it does anything else."""
    pushes = []
    for opcode, data in _read_script(script):
        if data is not None:
            pushes.append(data)
        elif OP_1 <= opcode <= OP_16:
            pushes.append(bytes([opcode - OP_1 + 1]))
        elif opcode == OP_1NEGATE:
            pushes.append(b"\x81")
        else:
            return None
    return pushes


def _can_be_script(data: bytes) -> bool:
    """Return False if these bytes always fail as a script.

    This is the case of almost all the public keys.
    """
    if not data:
        return False
    for opcode, _ in _read_script(data):
        if opcode in (OP_IF, OP_NOTIF):
            # What follows may be skipped
            return True
        if opcode in (_INVALID, OP_RETURN) or opcode > OP_REVERSEBYTES:
            return False
    return True


_INVALID = -1


def _read_script(script: bytes) -> list[tuple[int, bytes | None]]:
    """Split a script in opcodes, with the data that they push."""
    result: list[tuple[int, bytes | None]] = []
    position = 0
    while position < len(script):
        opcode = script[position]
        position += 1
        if opcode > OP_PUSHDATA4:
            result.append((opcode, None))
            continue
        size = opcode
        if opcode >= OP_PUSHDATA1:
            width = 1 << opcode - OP_PUSHDATA1
            size = int.from_bytes(script[position : position + width], "little")
            if position + width > len(script):
                size = len(script)
            position += width
        data = script[position : position + size]
        position += size
        if position > len(script):
            result.append((_INVALID, None))
            break
        result.append((opcode, data))
    return result

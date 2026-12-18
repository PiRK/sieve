"""Output scripts, and their cash addresses."""

from __future__ import annotations

from enum import IntEnum
from functools import lru_cache

from .serialize import hash160

_CHARSET = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"
_CHECKSUM_SIZE = 8

OP_RETURN = 0x6A


class AddressType(IntEnum):
    P2PKH = 0
    P2SH = 1


class InvalidAddress(ValueError):
    pass


def p2pkh_script(pubkey: bytes) -> bytes:
    return _script(AddressType.P2PKH, hash160(pubkey))


def p2sh_script(redeem_script: bytes) -> bytes:
    return _script(AddressType.P2SH, hash160(redeem_script))


def push(data: bytes) -> bytes:
    if not 1 < len(data) <= 75:
        raise ValueError("only direct pushes of 2 to 75 bytes are supported")
    return bytes([len(data)]) + data


def _script(type_: AddressType, hash_: bytes) -> bytes:
    if type_ is AddressType.P2PKH:
        # OP_DUP OP_HASH160 <hash> OP_EQUALVERIFY OP_CHECKSIG
        return b"\x76\xa9\x14" + hash_ + b"\x88\xac"
    # OP_HASH160 <hash> OP_EQUAL
    return b"\xa9\x14" + hash_ + b"\x87"


def may_carry_tokens(script: bytes) -> bool:
    """Whether a transaction with this output may send eTokens (SLP or ALP).

    This is loose on purpose: a false positive only locks a few coins, while a
    false negative lets the wallet burn tokens by spending them as plain XEC.
    """
    return script[:1] == bytes([OP_RETURN]) and b"SLP" in script


def _polymod(values: bytes) -> int:
    c = 1
    for value in values:
        top = c >> 35
        c = (c & 0x07FFFFFFFF) << 5 ^ value
        for bit, generator in enumerate(
            (0x98F2BC8E61, 0x79B76D99E2, 0xF33E5FB3C4, 0xAE2EABE2A8, 0x1E4F43E470)
        ):
            if top >> bit & 1:
                c ^= generator
    return c ^ 1


def _expand_prefix(prefix: str) -> bytes:
    return bytes(ord(c) & 0x1F for c in prefix) + b"\x00"


@lru_cache(maxsize=20_000)
def encode_address(prefix: str, script: bytes) -> str:
    """Return the cash address of a P2PKH or P2SH script."""
    for type_, hash_ in (
        (AddressType.P2PKH, script[3:23]),
        (AddressType.P2SH, script[2:22]),
    ):
        if script == _script(type_, hash_) and len(hash_) == 20:
            break
    else:
        raise ValueError(f"this script has no address: {script.hex()}")

    # The payload has 168 bits, which take 34 groups of 5 bits with 2 bits of padding
    number = int.from_bytes(bytes([type_ << 3]) + hash_, "big") << 2
    payload = bytes(number >> 5 * i & 31 for i in reversed(range(34)))
    checksum = _polymod(_expand_prefix(prefix) + payload + bytes(_CHECKSUM_SIZE))
    payload += bytes(checksum >> 5 * i & 31 for i in reversed(range(_CHECKSUM_SIZE)))
    return prefix + ":" + "".join(_CHARSET[v] for v in payload)


def decode_address(prefix: str, address: str) -> bytes:
    """Return the script of a cash address. The prefix is optional in the address."""
    if address not in (address.lower(), address.upper()):
        raise InvalidAddress("the address mixes lower and upper case")
    address = address.lower()
    found_prefix, separator, encoded = address.rpartition(":")
    if separator and found_prefix != prefix:
        raise InvalidAddress(f"expected an address starting with {prefix}:")

    values = [_CHARSET.find(c) for c in encoded]
    if -1 in values:
        raise InvalidAddress("the address has invalid characters")
    data = bytes(values)
    # The checksum covers the prefix, so this also catches addresses of other
    # networks given without a prefix.
    if _polymod(_expand_prefix(prefix) + data):
        raise InvalidAddress("the address checksum is wrong, check it for typos")

    payload = data[:-_CHECKSUM_SIZE]
    if len(payload) != 34 or payload[-1] & 0b11:
        raise InvalidAddress("only addresses with a 20 bytes hash are supported")
    number = 0
    for value in payload:
        number = number << 5 | value
    decoded = (number >> 2).to_bytes(21, "big")
    version, hash_ = decoded[0], decoded[1:]
    if version not in (AddressType.P2PKH << 3, AddressType.P2SH << 3):
        raise InvalidAddress(f"unknown address version {version}")
    return _script(AddressType(version >> 3), hash_)

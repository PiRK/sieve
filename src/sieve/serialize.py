"""Serialization helpers for the Bitcoin wire format."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from typing import TypeVar

T = TypeVar("T")


class DeserializationError(ValueError):
    """The data is truncated, malformed or not canonical."""


def sha256(data: bytes) -> bytes:
    return hashlib.sha256(data).digest()


def hash256(data: bytes) -> bytes:
    return sha256(sha256(data))


def hash160(data: bytes) -> bytes:
    return hashlib.new("ripemd160", sha256(data)).digest()


def hash_to_hex(hash_: bytes) -> str:
    """Display a hash the way block explorers do, with its bytes reversed."""
    return hash_[::-1].hex()


def hash_from_hex(hex_: str) -> bytes:
    hash_ = bytes.fromhex(hex_)[::-1]
    if len(hash_) != 32:
        raise ValueError(f"invalid hash: {hex_}")
    return hash_


class Reader:
    """Read from a buffer, and fail if it is too short.

    The data comes from untrusted peers, so a silent short read is not acceptable.
    """

    def __init__(self, data: bytes):
        self._data = data
        self._pos = 0

    @property
    def remaining(self) -> int:
        return len(self._data) - self._pos

    def read(self, size: int) -> bytes:
        if size > self.remaining:
            raise DeserializationError(
                f"expected {size} more bytes but only {self.remaining} are left"
            )
        self._pos += size
        return self._data[self._pos - size : self._pos]

    def uint(self, size: int) -> int:
        return int.from_bytes(self.read(size), "little")

    def signed_int(self, size: int) -> int:
        return int.from_bytes(self.read(size), "little", signed=True)

    def compact_size(self) -> int:
        first = self.uint(1)
        if first < 253:
            return first
        size = {253: 2, 254: 4, 255: 8}[first]
        value = self.uint(size)
        if value < {2: 253, 4: 1 << 16, 8: 1 << 32}[size]:
            raise DeserializationError("non canonical compact size")
        return value

    def string(self) -> bytes:
        return self.read(self.compact_size())

    def vector(self, read_item: Callable[[], T]) -> list[T]:
        count = self.compact_size()
        # Every item takes at least a byte. This stops a tiny message from making
        # us loop over billions of items.
        if count > self.remaining:
            raise DeserializationError(f"vector of {count} items is too long")
        return [read_item() for _ in range(count)]

    def finish(self) -> None:
        if self.remaining:
            raise DeserializationError(f"{self.remaining} unexpected trailing bytes")


def ser_compact_size(value: int) -> bytes:
    if value < 253:
        return value.to_bytes(1, "little")
    if value < 1 << 16:
        return b"\xfd" + value.to_bytes(2, "little")
    if value < 1 << 32:
        return b"\xfe" + value.to_bytes(4, "little")
    return b"\xff" + value.to_bytes(8, "little")


def ser_string(data: bytes) -> bytes:
    return ser_compact_size(len(data)) + data


def ser_vector(items: list[bytes]) -> bytes:
    return ser_compact_size(len(items)) + b"".join(items)

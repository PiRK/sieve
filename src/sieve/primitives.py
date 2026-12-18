"""Transactions and blocks.

Hashes are always handled as bytes, in the order used by the wire format.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from functools import cached_property

from .serialize import (
    DeserializationError,
    Reader,
    hash256,
    ser_compact_size,
    ser_string,
    ser_vector,
)

HEADER_SIZE = 80
NULL_HASH = bytes(32)

SIGHASH_ALL_FORKID = 0x41


@dataclass(frozen=True, slots=True)
class OutPoint:
    txid: bytes
    index: int

    @classmethod
    def read(cls, r: Reader) -> OutPoint:
        return cls(r.read(32), r.uint(4))

    def serialize(self) -> bytes:
        return self.txid + self.index.to_bytes(4, "little")


@dataclass(frozen=True, slots=True)
class TxInput:
    prevout: OutPoint
    script: bytes = b""
    sequence: int = 0xFFFFFFFF

    @classmethod
    def read(cls, r: Reader) -> TxInput:
        return cls(OutPoint.read(r), r.string(), r.uint(4))

    def serialize(self) -> bytes:
        return (
            self.prevout.serialize()
            + ser_string(self.script)
            + self.sequence.to_bytes(4, "little")
        )


@dataclass(frozen=True, slots=True)
class TxOutput:
    sats: int
    script: bytes

    @classmethod
    def read(cls, r: Reader) -> TxOutput:
        return cls(r.signed_int(8), r.string())

    def serialize(self) -> bytes:
        return self.sats.to_bytes(8, "little", signed=True) + ser_string(self.script)


@dataclass(frozen=True)
class Transaction:
    inputs: tuple[TxInput, ...]
    outputs: tuple[TxOutput, ...]
    version: int = 2
    lock_time: int = 0

    @classmethod
    def read(cls, r: Reader) -> Transaction:
        version = r.uint(4)
        inputs = r.vector(lambda: TxInput.read(r))
        outputs = r.vector(lambda: TxOutput.read(r))
        return cls(tuple(inputs), tuple(outputs), version, r.uint(4))

    @classmethod
    def from_bytes(cls, data: bytes) -> Transaction:
        r = Reader(data)
        tx = cls.read(r)
        r.finish()
        return tx

    def serialize(self) -> bytes:
        return (
            self.version.to_bytes(4, "little")
            + ser_vector([i.serialize() for i in self.inputs])
            + ser_vector([o.serialize() for o in self.outputs])
            + self.lock_time.to_bytes(4, "little")
        )

    @cached_property
    def txid(self) -> bytes:
        return hash256(self.serialize())

    @property
    def is_coinbase(self) -> bool:
        return len(self.inputs) == 1 and self.inputs[0].prevout == OutPoint(
            NULL_HASH, 0xFFFFFFFF
        )

    def with_input_scripts(self, scripts: list[bytes]) -> Transaction:
        return replace(
            self,
            inputs=tuple(
                replace(i, script=s) for i, s in zip(self.inputs, scripts, strict=True)
            ),
        )

    def signature_hash(self, index: int, script_code: bytes, sats: int) -> bytes:
        """The message signed for an input, for SIGHASH_ALL | SIGHASH_FORKID.

        This commits to the spent amount, so a wrong amount makes an invalid
        signature instead of an unexpected fee.
        """
        prevouts = b"".join(i.prevout.serialize() for i in self.inputs)
        sequences = b"".join(i.sequence.to_bytes(4, "little") for i in self.inputs)
        outputs = b"".join(o.serialize() for o in self.outputs)
        spent = self.inputs[index]
        return hash256(
            self.version.to_bytes(4, "little")
            + hash256(prevouts)
            + hash256(sequences)
            + spent.prevout.serialize()
            + ser_string(script_code)
            + sats.to_bytes(8, "little")
            + spent.sequence.to_bytes(4, "little")
            + hash256(outputs)
            + self.lock_time.to_bytes(4, "little")
            + SIGHASH_ALL_FORKID.to_bytes(4, "little")
        )


@dataclass(frozen=True)
class BlockHeader:
    version: int
    prev_hash: bytes
    merkle_root: bytes
    time: int
    bits: int
    nonce: int

    @classmethod
    def read(cls, r: Reader) -> BlockHeader:
        return cls(
            r.signed_int(4), r.read(32), r.read(32), r.uint(4), r.uint(4), r.uint(4)
        )

    @classmethod
    def from_bytes(cls, data: bytes) -> BlockHeader:
        r = Reader(data)
        header = cls.read(r)
        r.finish()
        return header

    def serialize(self) -> bytes:
        return (
            self.version.to_bytes(4, "little", signed=True)
            + self.prev_hash
            + self.merkle_root
            + self.time.to_bytes(4, "little")
            + self.bits.to_bytes(4, "little")
            + self.nonce.to_bytes(4, "little")
        )

    @cached_property
    def hash(self) -> bytes:
        return hash256(self.serialize())


@dataclass(frozen=True)
class Block:
    header: BlockHeader
    txs: tuple[Transaction, ...]

    @classmethod
    def from_bytes(cls, data: bytes) -> Block:
        r = Reader(data)
        header = BlockHeader.read(r)
        txs = r.vector(lambda: Transaction.read(r))
        r.finish()
        block = cls(header, tuple(txs))
        if merkle_root([tx.txid for tx in txs]) != header.merkle_root:
            raise DeserializationError("the transactions don't match the merkle root")
        return block

    def serialize(self) -> bytes:
        return (
            self.header.serialize()
            + ser_compact_size(len(self.txs))
            + b"".join(tx.serialize() for tx in self.txs)
        )


def merkle_root(hashes: list[bytes]) -> bytes:
    if not hashes:
        raise DeserializationError("a block needs at least one transaction")
    while len(hashes) > 1:
        # Odd levels duplicate their last hash, so a list with repeated
        # transactions can have the same root as the real one (CVE-2012-2459).
        for left, right in zip(hashes[::2], hashes[1::2], strict=False):
            if left == right:
                raise DeserializationError("the block has duplicate transactions")
        if len(hashes) % 2:
            hashes = [*hashes, hashes[-1]]
        hashes = [
            hash256(left + right)
            for left, right in zip(hashes[::2], hashes[1::2], strict=True)
        ]
    return hashes[0]

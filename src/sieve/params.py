"""Network parameters.

The checkpoints are copied from Bitcoin ABC. The wallet starts its header chain
from one of them instead of the genesis block, and only supports the blocks after
the November 2020 upgrade so that a single difficulty algorithm is needed.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import NamedTuple

from .serialize import hash_from_hex


class Checkpoint(NamedTuple):
    height: int
    block_hash: bytes


class AsertAnchor(NamedTuple):
    height: int
    bits: int
    parent_time: int


@dataclass(frozen=True)
class Network:
    name: str
    magic: bytes
    port: int
    address_prefix: str
    max_target: int
    # In increasing height order
    checkpoints: tuple[Checkpoint, ...]
    # None if the difficulty never changes
    asert_anchor: AsertAnchor | None
    # Blocks can have the minimum difficulty after 20 minutes without a block
    allow_min_difficulty: bool = False
    dns_seeds: tuple[str, ...] = ()


def _checkpoints(*items: tuple[int, str]) -> tuple[Checkpoint, ...]:
    return tuple(Checkpoint(height, hash_from_hex(hash_)) for height, hash_ in items)


MAINNET = Network(
    name="mainnet",
    magic=bytes.fromhex("e3e1f3e8"),
    port=8333,
    address_prefix="ecash",
    max_target=(1 << 224) - 1,
    checkpoints=_checkpoints(
        (661648, "000000000000000004284c9d8b2c8ff731efeaec6be50729bdc9bd07f910757d"),
        (686621, "00000000000000003c8fe6f7570a9f6d5480dcfc95f8228ae9d60b98bee5b745"),
        (713661, "00000000000000000676f84307c7ccb53a0f19083feace753cb73a38eaaaef8d"),
        (739536, "000000000000000006db04cd4609560905fe5a7be62f2429b159ce6b59fc7b61"),
        (766195, "0000000000000000102bc94853715b9ade9610eb31b4ed7d955529b76d24e094"),
        (792118, "00000000000000000b360176b8456de45b662fce6d557c6238dec17362d197f3"),
        (818670, "000000000000000003e79cfe757a675909fd2bffde52158ce4ec826e5ac6ae79"),
        (844743, "0000000000000000053b80210677e6821a2ac0ed73b949a78667e1bfb3dfa6eb"),
        (871168, "0000000000000000232d2ec92c9a2dd3a6e887dabc254c85f10e804239ff7274"),
        (896974, "0000000000000000051b048b2d7801b854dbbe3fcdf8f28e995d2bbbd29e7cf5"),
        (923348, "00000000000000004eb0a7a410071b9ff243ed02ea61ce3d566081dd05c05576"),
        (949200, "000000000000000098694560815190dba8bbe2f06c08a7c23837df3c4886cba2"),
        (975611, "00000000000000003b5bb8987d07d211f553b736022d3edde78aca472ddcf048"),
    ),
    asert_anchor=AsertAnchor(661647, 0x1804DAFE, 1605447844),
    dns_seeds=("seed.bitcoinabc.org", "seeder.fabien.cash", "seeder.status.cash"),
)

TESTNET = Network(
    name="testnet",
    magic=bytes.fromhex("f4e5f3f4"),
    port=18333,
    address_prefix="ectest",
    max_target=(1 << 224) - 1,
    checkpoints=_checkpoints(
        (1450540, "00000000001085419e7328a2bacaf6216dd913c400f0b7da4bde43a8ebf6ed4e"),
        (1740286, "000000000002ca2f45b12bc8b12dd3bdcac0569ba6ab77a580c562675f8f3220"),
    ),
    asert_anchor=AsertAnchor(1421481, 0x1D00FFFF, 1605445400),
    allow_min_difficulty=True,
    dns_seeds=(
        "testnet-seed.bitcoinabc.org",
        "testnet-seeder.fabien.cash",
        "testnet-seeder.status.cash",
    ),
)

REGTEST = Network(
    name="regtest",
    magic=bytes.fromhex("dab5bffa"),
    port=18444,
    address_prefix="ecregtest",
    max_target=(1 << 255) - 1,
    checkpoints=_checkpoints(
        (0, "0f9188f13cb7b2c71f2a335e3a4fc328bf5beb436012afca590b1a11466e2206"),
    ),
    asert_anchor=None,
)

NETWORKS = {n.name: n for n in (MAINNET, TESTNET, REGTEST)}

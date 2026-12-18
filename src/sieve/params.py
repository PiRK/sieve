"""Network parameters.

The checkpoints are copied from Bitcoin ABC. The header chain starts at one of them
instead of the genesis block. The last one must be after the November 2020 upgrade, so
that a single difficulty algorithm is needed: the headers before it are proved by its
hash.

BIP39 was created in September 2013. No seed phrase can have older coins, so there is
no need for older blocks.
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
    # The BIP157 filter header of the last checkpoint's block, see getblockfilter. It
    # proves all the older filters, and lets us find which peer lies about the next
    # ones. None if it is unknown.
    last_filter_header: bytes | None
    # None if the difficulty never changes
    asert_anchor: AsertAnchor | None
    # First block to search when the user does not know the birthday of a wallet
    default_birthday: int
    # Mean size in bytes of the filters up to a height, to estimate downloads. The last
    # size is also used above.
    filter_sizes: tuple[tuple[int, int], ...] = ()
    # Blocks can have the minimum difficulty after 20 minutes without a block
    allow_min_difficulty: bool = False
    dns_seeds: tuple[str, ...] = ()
    # Whether the nodes can tell us to connect to private addresses
    allow_local_peers: bool = False

    @property
    def first_height(self) -> int:
        """The first block that can be searched"""
        return self.checkpoints[0].height + 1

    def estimate_filters(self, first: int, last: int) -> int:
        """The size in bytes of the filters of these blocks, approximately."""
        total = 0
        for i, (end, size) in enumerate(self.filter_sizes):
            if i == len(self.filter_sizes) - 1:
                end = last
            count = max(0, min(end, last) - first + 1)
            total += count * size
            first += count
        return total


def _checkpoints(*items: tuple[int, str]) -> tuple[Checkpoint, ...]:
    return tuple(Checkpoint(height, hash_from_hex(hash_)) for height, hash_ in items)


MAINNET = Network(
    name="mainnet",
    magic=bytes.fromhex("e3e1f3e8"),
    port=8333,
    address_prefix="ecash",
    max_target=(1 << 224) - 1,
    checkpoints=_checkpoints(
        (250000, "000000000000003887df1f29024b06fc2200b55f8af8f35453d7be294df2d214"),
        (279000, "0000000000000001ae8c72a0b0c301f67e3afca10e819efa9041e458e9bd7e40"),
        (295000, "00000000000000004d9b4ef50f0f9d686fd69db2e03af35a100370c64632a983"),
        (478558, "0000000000000000011865af4122fe3b144e2cbeea86142e8ff2fb4107352d43"),
        (504031, "0000000000000000011ebf65b60d0a3de80b8175be709d653b4c1a1beeb6ab9c"),
        (530359, "0000000000000000011ada8bd08f46074f44a8f155396f43e38acf9501c49103"),
        (556767, "0000000000000000004626ff6e3b936941d341c5932ece4357eeccac44e6d56c"),
        (582680, "000000000000000001b4b8e36aec7d4f9671a47872cb9a74dc16ca398c7dcc18"),
        (609136, "000000000000000000b48bb207faac5ac655c313e41ac909322eaa694f5bc5b1"),
        (635259, "00000000000000000033dfef1fc2d6a5d5520b078c55193a9bf498c5b27530f7"),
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
    last_filter_header=hash_from_hex(
        "1b3d6fc0434f793d1361c1c5b6ddf23346d5ddc1549a9ecd9b252cdba2ed2b6e"
    ),
    asert_anchor=AsertAnchor(661647, 0x1804DAFE, 1605447844),
    default_birthday=661649,
    filter_sizes=(
        (256000, 2400),
        (337000, 3200),
        (391000, 7900),
        (478558, 16800),
        (556767, 1300),
        (661648, 1700),
        (980000, 95),
    ),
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
    last_filter_header=None,
    asert_anchor=AsertAnchor(1421481, 0x1D00FFFF, 1605445400),
    default_birthday=1450541,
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
    last_filter_header=hash_from_hex(
        "485e301e4509d7f0d954bf5b529f3ecef68c5191fd0e635f775c1d0266dc5a2b"
    ),
    asert_anchor=None,
    default_birthday=1,
    allow_local_peers=True,
)

NETWORKS = {n.name: n for n in (MAINNET, TESTNET, REGTEST)}

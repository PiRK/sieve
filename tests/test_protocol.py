"""Tests of the protocol code with known vectors."""

import json
import random
import time
from pathlib import Path

import pytest
from mnemonic import Mnemonic

from sieve import gcs, secp256k1
from sieve.evidence import block_scripts, plausible_filters, revealed_script
from sieve.gcs import (
    ScriptMatcher,
    build_filter,
    filter_header,
    match_all,
    siphash,
)
from sieve.keys import (
    COMMON_ACCOUNT_PATHS,
    HARDENED,
    LANGUAGES,
    ExtendedKey,
    InvalidPath,
    Seed,
    format_path,
    parse_path,
)
from sieve.params import MAINNET, NETWORKS, REGTEST, AsertAnchor
from sieve.pow import asert_bits, bits_to_target, target_to_bits, work
from sieve.primitives import (
    NULL_HASH,
    Block,
    BlockHeader,
    OutPoint,
    Transaction,
    TxInput,
    TxOutput,
    merkle_root,
)
from sieve.script import (
    InvalidAddress,
    decode_address,
    encode_address,
    may_carry_tokens,
    p2pkh_script,
    p2sh_script,
    push,
)
from sieve.serialize import (
    DeserializationError,
    Reader,
    hash160,
    hash256,
    hash_from_hex,
    ser_compact_size,
)

BLOCK_FILTERS = json.loads(
    (Path(__file__).parent / "data" / "blockfilters.json").read_text()
)[1:]


def test_reader_rejects_bad_data():
    with pytest.raises(DeserializationError, match="more bytes"):
        Reader(b"\x01").uint(2)
    with pytest.raises(DeserializationError, match="canonical"):
        Reader(b"\xfd\x01\x00").compact_size()
    with pytest.raises(DeserializationError, match="too long"):
        Reader(b"\xfe\xff\xff\xff\xff").vector(lambda: None)
    with pytest.raises(DeserializationError, match="trailing"):
        Reader(b"\x00").finish()


@pytest.mark.parametrize(
    "value", [0, 252, 253, 0xFFFF, 0x10000, 0xFFFFFFFF, 0x100000000]
)
def test_compact_size(value):
    assert Reader(ser_compact_size(value)).compact_size() == value


def test_siphash():
    # From the reference implementation: the key is 00..0f, the data 00, 01, 02...
    k0, k1 = 0x0706050403020100, 0x0F0E0D0C0B0A0908
    assert siphash(k0, k1, b"") == 0x726FDB47DD0E0E31
    assert siphash(k0, k1, bytes(range(1))) == 0x74F839C593DC67FD
    assert siphash(k0, k1, bytes(range(8))) == 0x93F5F5799A932462
    assert siphash(k0, k1, bytes(range(15))) == 0xA129CA6149BE45E5


@pytest.fixture(params=["c", "python"])
def library(request, monkeypatch):
    """Use the C library, or what replaces it when it was not built."""
    if request.param == "python":
        monkeypatch.setattr(gcs, "_lib", None)
    elif gcs._lib is None:
        pytest.skip("contrib/build_libgcs.sh was not run")


def match_any(filter_, block_hash, scripts):
    return ScriptMatcher(scripts).match(filter_, block_hash)


@pytest.mark.parametrize("vector", BLOCK_FILTERS, ids=lambda v: v[-1] or str(v[0]))
def test_block_filters(vector, library):
    _, hash_, block_hex, spent_scripts, prev_header, filter_, header, _ = vector
    filter_ = bytes.fromhex(filter_)
    block = Block.from_bytes(bytes.fromhex(block_hex))
    assert block.header.hash == hash_from_hex(hash_)
    assert block.serialize().hex() == block_hex
    assert filter_header(hash256(filter_), hash_from_hex(prev_header)) == hash_from_hex(
        header
    )

    scripts = {bytes.fromhex(s) for s in spent_scripts} | {
        o.script for tx in block.txs for o in tx.outputs if o.script[:1] != b"\x6a"
    }
    scripts.discard(b"")
    assert build_filter(block.header.hash, scripts) == filter_
    assert match_all(filter_, block.header.hash, scripts)
    assert not match_all(filter_, block.header.hash, {*scripts, b"not there"})
    assert block_scripts(block).certain <= scripts
    for script in scripts:
        assert match_any(filter_, block.header.hash, [script])
        assert match_any(filter_, block.header.hash, [b"not there", script])
    assert not match_any(filter_, block.header.hash, [b"not there"])
    assert not match_any(filter_, block.header.hash, [b""])
    if scripts:
        with pytest.raises(DeserializationError):
            # A hash above all the values makes it read until the end
            for i in range(10_000):
                match_any(filter_[:-3], block.header.hash, [i.to_bytes(4)])


def test_matches_are_the_same(monkeypatch):
    """The C library must find the same blocks as the Python code."""
    if gcs._lib is None:
        pytest.skip("contrib/build_libgcs.sh was not run")
    rng = random.Random(1)

    def result(*args):
        try:
            return match_any(*args)
        except DeserializationError as e:
            return str(e)

    cases = []
    for _ in range(1000):
        block_hash = rng.randbytes(32)
        scripts = [rng.randbytes(rng.randrange(40)) for _ in range(rng.randrange(30))]
        filter_ = build_filter(block_hash, scripts)
        data = bytearray(filter_)
        kind = rng.randrange(3)
        if kind == 1:
            data[rng.randrange(len(data))] ^= 1 << rng.randrange(8)
        elif kind == 2:
            del data[rng.randrange(len(data)) :]
        wanted = [rng.randbytes(25) for _ in range(rng.randrange(5))]
        wanted += rng.sample(scripts, min(len(scripts), rng.randrange(3)))
        cases.append((bytes(data), block_hash, wanted))
    fast = [result(*case) for case in cases]
    monkeypatch.setattr(gcs, "_lib", None)
    assert fast == [result(*case) for case in cases]
    # All the outcomes were tested
    assert {True, False} < set(fast) and len(set(fast)) > 2


def test_merkle_root_rejects_duplicates():
    a, b, c = (hash256(x) for x in (b"a", b"b", b"c"))
    merkle_root([a, b, c])
    # These would all have the same root
    with pytest.raises(DeserializationError):
        merkle_root([a, b, c, c])


def test_compact_target():
    for bits in (0x1D00FFFF, 0x1804DAFE, 0x207FFFFF, 0x1A2B3C4D, 0x01010000):
        assert target_to_bits(bits_to_target(bits)) == bits
    assert bits_to_target(0x1D00FFFF) == 0xFFFF << 208
    # Negative, and more than 256 bits
    assert bits_to_target(0x1D80FFFF) == 0
    assert bits_to_target(0x2300FFFF) == 0
    assert work(0x1D00FFFF) == 0x100010001


def test_asert():
    limit = (1 << 224) - 1
    # On schedule, the difficulty does not change.
    anchor = AsertAnchor(1, 0x1A2B3C4D, 0)
    for height in range(2, 12):
        assert asert_bits(anchor, height, (height - 1) * 600, limit) == 0x1A2B3C4D
    # It doubles or halves for every 2 days of advance or delay.
    target = bits_to_target(0x1A2B3C4D)
    for half_lives in (-3, -1, 1, 3):
        time_ = 600 + half_lives * 2 * 24 * 3600
        expected = target_to_bits(int(target * 2.0**half_lives))
        assert asert_bits(anchor, 2, time_, limit) == expected
    assert asert_bits(AsertAnchor(1, 0x1D00FFFF, 0), 2, 10**9, limit) == 0x1D00FFFF


# The height, parent's time and difficulty of real blocks
MAINNET_BLOCKS = [
    (661649, 1605455708, 0x1804FCC0),
    (661700, 1605927174, 0x181D3AFD),
    (700000, 1629090259, 0x183CECE1),
    (750001, 1658860688, 0x1818333C),
    (800000, 1688808555, 0x1813AE94),
    (850000, 1719038660, 0x1831886E),
    (900000, 1749147367, 0x184C9D16),
    (950000, 1779332721, 0x1900A126),
    (980000, 1797319717, 0x190098F3),
]


@pytest.mark.parametrize(("height", "parent_time", "bits"), MAINNET_BLOCKS)
def test_asert_mainnet(height, parent_time, bits):
    anchor = MAINNET.asert_anchor
    assert asert_bits(anchor, height, parent_time, MAINNET.max_target) == bits


def test_checkpoints_are_sorted():
    for network in NETWORKS.values():
        heights = [c.height for c in network.checkpoints]
        assert heights == sorted(heights)
        if network.asert_anchor:
            # The headers after the last checkpoint need the ASERT difficulty
            assert heights[-1] > network.asert_anchor.height
        assert network.default_birthday >= network.first_height
    assert MAINNET.last_filter_header and REGTEST.last_filter_header


@pytest.mark.parametrize(
    ("address", "is_p2sh"),
    [
        ("ecash:qzedhq7ktcsvqmgc2q58t97n3c28k762ky5ryvphuu", False),
        ("ecash:qzluqar3nlanmq0ek4uwfp8grustexx9n5l5gfmh8l", False),
        ("ecash:pzedhq7ktcsvqmgc2q58t97n3c28k762kyrxerx58p", True),
        ("ecash:pzluqar3nlanmq0ek4uwfp8grustexx9n5g34xu5uz", True),
    ],
)
def test_address(address, is_p2sh):
    script = decode_address("ecash", address)
    assert len(script) == (23 if is_p2sh else 25)
    assert encode_address("ecash", script) == address
    assert decode_address("ecash", address.removeprefix("ecash:")) == script
    assert decode_address("ecash", address.upper()) == script
    for bad in (
        address[:-1] + ("q" if address[-1] != "q" else "p"),
        address[:6] + address[6].upper() + address[7:],
        address.replace("ecash", "ectest"),
        address[:-1],
        "ecash:",
        "",
        "ecash:" + "b" * 42,
    ):
        with pytest.raises(InvalidAddress):
            decode_address("ecash", bad)
    with pytest.raises(InvalidAddress):
        decode_address("ectest", address.removeprefix("ecash:"))


def test_may_carry_tokens():
    assert may_carry_tokens(bytes.fromhex("6a04534c500001010747454e45534953"))
    assert may_carry_tokens(b"\x6a\x50\x30SLP2\x00")
    assert not may_carry_tokens(b"\x6a\x04memo")
    assert not may_carry_tokens(p2pkh_script(b"\x02" * 33))


def test_bip32():
    # Test vector 1 of BIP32
    key = ExtendedKey.from_seed(bytes.fromhex("000102030405060708090a0b0c0d0e0f"))
    assert key.seckey.hex() == (
        "e8f32e723decf4051aefac8e2c93c9c5b214313817cdb01a1494b917c8436b35"
    )
    child = key.derive((HARDENED, 1, 2 | HARDENED, 2, 1000000000))
    assert child.seckey.hex() == (
        "471b76e389e528d6de6d816857e012c5455051cad6660850e58372a6c3e6e7c8"
    )
    assert child.pubkey.hex() == (
        "022a471424da5e657499d1ff51cb43c47481a03b1e77f951fe64cec9f5a48f7011"
    )
    # The public derivation gives the same keys
    parent = key.derive((HARDENED, 1))
    assert parent.public().child(5) == parent.child(5).public()
    with pytest.raises(ValueError, match="hardened"):
        parent.public().child(HARDENED)
    assert "seckey" not in repr(key)


def test_bip39_languages():
    for language in LANGUAGES:
        for size in (16, 20, 24, 28, 32):
            phrase = Mnemonic(language).to_mnemonic(bytes(range(size)))
            # Japanese phrases have another kind of space
            assert Seed.from_phrase(phrase).phrase.split() == phrase.split()


# Made with Electrum ABC: the language, size of the entropy (which is 00, 01, 02...),
# passphrase and path, and the hashes of the keys of the first receiving address and the
# 4th change address
ELECTRUM_KEYS = [
    (
        "english",
        16,
        "",
        "m/44'/899'/0'",
        "f966d68a1b215285d87ce066c69c6c2bd2ba5768",
        "f670b8f45c4693c1243d4e1c51c93dcd662eb1d8",
    ),
    (
        "english",
        32,
        "TREZOR",
        "m/44'/145'/0'",
        "b953852bc920097a3d061c87b067f90cf5078491",
        "e4e4038223defd9007ece92178e6dfa1e35d263d",
    ),
    (
        "english",
        16,
        " é Ünï ",
        "m/0'",
        "3935cd55552a6ab90e29b212a8a783faf6b32f57",
        "29423b2a3793a37203d255c784135e8204a4eacf",
    ),
    (
        "spanish",
        16,
        "",
        "m/44'/899'/0'",
        "556afa49d32d248688c36223f3ee1c096381d6c4",
        "2d39563eab9567985a13b156176fd4ab41f571eb",
    ),
    (
        "japanese",
        16,
        "pass",
        "m/44'/1899'/5'",
        "1210b73a92192a305d73bbd0eb3c9933f086f4af",
        "bf48e2a7545f997afecb57a501c21b0a70cac38e",
    ),
    (
        "chinese_simplified",
        20,
        "",
        "m/0",
        "2159bfccc5ada615eeadef88827eea80829e96c5",
        "365f865414a2f098f81593b4ca56b30439927a13",
    ),
    (
        "portuguese",
        24,
        "x",
        "m/44'/245'/0'/0",
        "eeb48f7affa11eeafb8f5e48d47c7c406c0f86fc",
        "a6414d579a8d98d8210a927994a3b35b20ce5581",
    ),
]


@pytest.mark.parametrize("vector", ELECTRUM_KEYS, ids=lambda v: f"{v[0]}-{v[3]}")
def test_same_keys_as_electrum_abc(vector):
    language, size, passphrase, path, receive, change = vector
    phrase = Mnemonic(language).to_mnemonic(bytes(range(size)))
    account = Seed.from_phrase(phrase, passphrase).account(path)
    assert hash160(account.derive((0, 0)).pubkey).hex() == receive
    assert hash160(account.derive((1, 3)).pubkey).hex() == change


def test_path():
    assert parse_path("m/44'/1899h/0") == (44 | HARDENED, 1899 | HARDENED, 0)
    assert parse_path("m") == parse_path("m/") == ()
    for path in ("m", *COMMON_ACCOUNT_PATHS):
        assert format_path(parse_path(path)) == path
    for bad in (
        *("", "/", "44'/0'", "m//0", "m/'", "m/0''", "m/0h'", "m/0'h", "m/-1", "m/+1"),
        *("m/ 1", "m/1_0", "m/²", "m/a", "M/0", f"m/{1 << 31}", "m" + "/0" * 254),
    ):
        with pytest.raises(InvalidPath):
            parse_path(bad)


def test_schnorr():
    seckey = (12345).to_bytes(32)
    pubkey = secp256k1.pubkey_from_seckey(seckey)
    msg_hash = hash256(b"message")
    sig = secp256k1.schnorr_sign(seckey, msg_hash)
    assert secp256k1.schnorr_verify(pubkey, sig, msg_hash)
    assert not secp256k1.schnorr_verify(pubkey, sig, hash256(b"other"))
    assert not secp256k1.schnorr_verify(pubkey, sig[:-1] + b"\x00", msg_hash)
    # The C code would read out of bounds
    for bad_key in (b"", seckey[:-1], seckey + b"\x00"):
        with pytest.raises(ValueError, match="32 bytes"):
            secp256k1.schnorr_sign(bad_key, msg_hash)
    with pytest.raises(ValueError, match="invalid private key"):
        secp256k1.schnorr_sign(bytes(32), msg_hash)


def test_seckey_add_does_not_modify_its_input():
    seckey = (1).to_bytes(32)
    assert secp256k1.seckey_add(seckey, (2).to_bytes(32)) == (3).to_bytes(32)
    assert seckey == (1).to_bytes(32)


def test_signature_hash_commits_to_everything():
    tx = Transaction(
        (TxInput(OutPoint(b"\x01" * 32, 0)), TxInput(OutPoint(b"\x02" * 32, 1))),
        (TxOutput(1000, b"\x51"),),
    )
    script = p2pkh_script(b"\x02" * 33)
    hashes = {
        tx.signature_hash(0, script, 5000),
        tx.signature_hash(1, script, 5000),
        tx.signature_hash(0, script, 5001),
        tx.signature_hash(0, script + b"\x51", 5000),
        Transaction(tx.inputs, (TxOutput(1001, b"\x51"),)).signature_hash(
            0, script, 5000
        ),
    }
    assert len(hashes) == 5


def test_match_speed(monkeypatch):
    """A rescan must stay usable, even without the C library."""
    monkeypatch.setattr(gcs, "_lib", None)
    filter_ = bytes.fromhex(max((v[5] for v in BLOCK_FILTERS), key=len))
    scripts = [p2pkh_script(i.to_bytes(33)) for i in range(50)]
    start = time.perf_counter()
    for i in range(100):
        match_any(filter_, i.to_bytes(32, "little"), scripts)
    assert (time.perf_counter() - start) / 100 < 0.01


def test_mainnet_anchor():
    assert MAINNET.asert_anchor.bits == 402971390


SIGNATURE = b"\x41" * 65
# As a script, this one starts with a push that is too long
PUBKEY = b"\x02\x01\x01\x4b" + bytes(29)


def test_revealed_script():
    redeem_script = b"\x21" + PUBKEY + b"\xac"
    assert revealed_script(push(SIGNATURE) + push(PUBKEY)) == p2pkh_script(PUBKEY)
    p2sh = push(SIGNATURE) + push(redeem_script)
    assert revealed_script(p2sh) == p2sh_script(redeem_script)
    assert revealed_script(b"\x51" + push(b"\x75\x51")) == p2sh_script(b"\x75\x51")
    for uncertain in (
        b"",
        # Bare public key, and bare multisig
        push(SIGNATURE),
        b"\x00" + push(SIGNATURE) * 2,
        # This can be a public key or a script: it pushes 2 bytes and drops them
        push(SIGNATURE) + push(b"\x02\x01\x01\x75" + b"\x61" * 29),
        # No signature
        push(b"\x01\x02") + push(PUBKEY),
        # Not only pushes, or truncated
        push(SIGNATURE) + b"\x75" + push(PUBKEY),
        push(SIGNATURE) + push(PUBKEY)[:-1],
        # Can't be a script
        push(SIGNATURE) + push(b"\x05\x01"),
    ):
        assert revealed_script(uncertain) is None


def test_plausible_filters():
    def spend(txid, script):
        return TxInput(OutPoint(txid, 0), script)

    coinbase = Transaction(
        (TxInput(OutPoint(NULL_HASH, 0xFFFFFFFF), b"\x01\x65"),),
        (TxOutput(1, b"miner"), TxOutput(0, b"\x6adata"), TxOutput(1, b"")),
    )
    parent = Transaction(
        (spend(b"\x01" * 32, push(SIGNATURE) + push(PUBKEY)),), (TxOutput(5, b"out"),)
    )
    child = Transaction((spend(parent.txid, push(SIGNATURE)),), (TxOutput(4, b"last"),))
    unclear = Transaction((spend(b"\x02" * 32, push(SIGNATURE)),), ())
    ours = p2pkh_script(PUBKEY)
    right = {b"miner", b"out", b"last", ours}

    def judge(txs, *sets_of_scripts):
        block = Block(BlockHeader(1, NULL_HASH, NULL_HASH, 0, 0, 0), tuple(txs))
        block_hash = block.header.hash
        filters = {
            i: s if isinstance(s, bytes) else build_filter(block_hash, s)
            for i, s in enumerate(sets_of_scripts)
        }
        return plausible_filters(block, filters)

    clear = (coinbase, child, parent)
    assert judge(clear, right, right - {b"out"}) == {0}
    assert judge(clear, right - {b"last"}, right) == {1}
    # A hidden spending, a wrong script, or data that is not a filter
    assert judge(clear, right, right - {ours}) == {0}
    assert judge(clear, right | {b"more"}, right, right - {ours}) == {1}
    assert judge(clear, right, b"", b"\x00", b"\xfe\xff\xff\xff\xff", b"\x04abc") == {0}
    assert judge(clear, right - {b"miner"}, set()) == set()
    # Here the spent script is unknown, but the rest still has to be right
    bare = right | {b"bare"}
    assert judge((*clear, unclear), bare, right) == {0, 1}
    assert judge((*clear, unclear), bare, right - {ours}, right - {b"out"}) == {0}

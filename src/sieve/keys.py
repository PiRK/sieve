"""Key derivation (BIP32) and seed encryption."""

from __future__ import annotations

import hashlib
import hmac
import os
from dataclasses import dataclass

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from mnemonic import Mnemonic

from . import secp256k1

HARDENED = 1 << 31

# The depth of a key is stored in a byte, and an address is 2 levels below its account
MAX_PATH_DEPTH = 253

# BIP44 path of the first account. 1899 is eCash's coin type.
DEFAULT_ACCOUNT_PATH = "m/44'/1899'/0'"

# Where other wallets may have stored coins. This is the same list as Electrum ABC.
COMMON_ACCOUNT_PATHS = (
    DEFAULT_ACCOUNT_PATH,
    # Electrum ABC
    "m/44'/899'/0'",
    # Bitcoin Cash
    "m/44'/145'/0'",
    # Bitcoin
    "m/44'/0'/0'",
    # Bitcoin Cash, with tokens
    "m/44'/245'/0'",
    # Testnet
    "m/44'/1'/0'",
    # Unusual paths of some Bitcoin Cash wallets
    "m/144'/44'/0'",
    "m/144'/0'/0'",
    "m/44'/0'/0'/0",
    "m/0",
    "m/0'",
    "m/0'/0",
    "m/0'/0'",
    "m/0'/0'/0'",
    "m/44'/145'/0'/0",
    "m/44'/245'/0",
    "m/44'/245'/0'/0",
    "m/49'/0'/0'",
    "m/84'/0'/0'",
)

# The word lists of BIP39. The mnemonic package has a few more, that are not official.
LANGUAGES = (
    "english",
    "japanese",
    "korean",
    "spanish",
    "chinese_simplified",
    "chinese_traditional",
    "french",
    "italian",
    "czech",
    "portuguese",
)

_SALT_SIZE = 16
_NONCE_SIZE = 12


class InvalidSeedPhrase(ValueError):
    pass


class InvalidPath(ValueError):
    pass


class WrongPassword(ValueError):
    pass


@dataclass(frozen=True)
class ExtendedKey:
    """A BIP32 node. The seckey is None if it can only derive public keys."""

    pubkey: bytes
    chain_code: bytes
    seckey: bytes | None = None

    def __repr__(self) -> str:
        # Never show the private key in a log or a stack trace.
        return f"ExtendedKey(pubkey={self.pubkey.hex()})"

    @classmethod
    def from_seed(cls, seed: bytes) -> ExtendedKey:
        digest = hmac.digest(b"Bitcoin seed", seed, hashlib.sha512)
        seckey = digest[:32]
        return cls(secp256k1.pubkey_from_seckey(seckey), digest[32:], seckey)

    def public(self) -> ExtendedKey:
        return ExtendedKey(self.pubkey, self.chain_code)

    def child(self, index: int) -> ExtendedKey:
        """Raise ValueError if there is no such key (probability below 2^-127)."""
        if index & HARDENED:
            if self.seckey is None:
                raise ValueError("hardened derivation needs the private key")
            data = b"\x00" + self.seckey
        else:
            data = self.pubkey
        digest = hmac.digest(
            self.chain_code, data + index.to_bytes(4, "big"), hashlib.sha512
        )
        tweak, chain_code = digest[:32], digest[32:]
        if self.seckey is None:
            return ExtendedKey(secp256k1.pubkey_add(self.pubkey, tweak), chain_code)
        seckey = secp256k1.seckey_add(self.seckey, tweak)
        return ExtendedKey(secp256k1.pubkey_from_seckey(seckey), chain_code, seckey)

    def derive(self, path: tuple[int, ...]) -> ExtendedKey:
        key = self
        for index in path:
            key = key.child(index)
        return key


@dataclass(frozen=True)
class Seed:
    """A BIP39 seed phrase, with its optional passphrase."""

    phrase: str
    passphrase: str = ""

    def __repr__(self) -> str:
        return "Seed(...)"

    @classmethod
    def generate(cls) -> Seed:
        return cls(Mnemonic("english").generate(strength=128))

    @classmethod
    def from_phrase(cls, phrase: str, passphrase: str = "") -> Seed:
        """Check the phrase, in any of the languages of BIP39.

        The passphrase can't be checked: a wrong one gives the keys of another wallet.
        """
        phrase = " ".join(phrase.lower().split())
        if not any(Mnemonic(language).check(phrase) for language in LANGUAGES):
            raise InvalidSeedPhrase("this is not a valid BIP39 seed phrase")
        return cls(phrase, passphrase)

    def account(self, path: str) -> ExtendedKey:
        # The language does not matter, as the keys are derived from the text.
        seed = Mnemonic.to_seed(self.phrase, self.passphrase)
        return ExtendedKey.from_seed(seed).derive(parse_path(path))

    def encrypt(self, password: str) -> bytes:
        # There is no line break in a phrase
        return encrypt(f"{self.phrase}\n{self.passphrase}", password)

    @classmethod
    def decrypt(cls, data: bytes, password: str) -> Seed:
        # Old wallets only have the phrase
        phrase, _, passphrase = decrypt(data, password).partition("\n")
        return cls(phrase, passphrase)


def parse_path(path: str) -> tuple[int, ...]:
    """Parse a BIP32 path such as m/44'/1899'/0'. Hardened levels end with ' or h."""
    root, *levels = path.strip().removesuffix("/").split("/")
    indexes = []
    for level in levels:
        number = level.removesuffix("'").removesuffix("h")
        is_hardened = level != number
        if (
            len(level) - len(number) > 1
            or not (number.isascii() and number.isdecimal())
            or int(number) >= HARDENED
        ):
            raise InvalidPath(f"{path} is not a valid derivation path")
        indexes.append(int(number) | (HARDENED if is_hardened else 0))
    if root != "m" or len(indexes) > MAX_PATH_DEPTH:
        raise InvalidPath(f"{path} is not a valid derivation path")
    return tuple(indexes)


def format_path(indexes: tuple[int, ...]) -> str:
    return "/".join(
        ["m", *(f"{i & ~HARDENED}" + ("'" if i & HARDENED else "") for i in indexes)]
    )


def _encryption_key(password: str, salt: bytes) -> bytes:
    # About 64 MiB of memory for each guess.
    return hashlib.scrypt(
        password.encode(),
        salt=salt,
        n=1 << 16,
        r=8,
        p=1,
        maxmem=1 << 27,
        dklen=32,
    )


def encrypt(plaintext: str, password: str) -> bytes:
    salt, nonce = os.urandom(_SALT_SIZE), os.urandom(_NONCE_SIZE)
    cipher = ChaCha20Poly1305(_encryption_key(password, salt))
    return salt + nonce + cipher.encrypt(nonce, plaintext.encode(), None)


def decrypt(data: bytes, password: str) -> str:
    salt, data = data[:_SALT_SIZE], data[_SALT_SIZE:]
    nonce, ciphertext = data[:_NONCE_SIZE], data[_NONCE_SIZE:]
    cipher = ChaCha20Poly1305(_encryption_key(password, salt))
    try:
        return cipher.decrypt(nonce, ciphertext, None).decode()
    except InvalidTag as e:
        raise WrongPassword("wrong password") from e

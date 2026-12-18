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

# BIP44 path of the first account. 1899 is eCash's coin type.
ACCOUNT_PATH = (44 | HARDENED, 1899 | HARDENED, 0 | HARDENED)

_SALT_SIZE = 16
_NONCE_SIZE = 12


class InvalidSeedPhrase(ValueError):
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


def generate_seed_phrase() -> str:
    return Mnemonic("english").generate(strength=128)


def normalize_seed_phrase(phrase: str) -> str:
    phrase = " ".join(phrase.lower().split())
    if not Mnemonic("english").check(phrase):
        raise InvalidSeedPhrase("this is not a valid BIP39 English seed phrase")
    return phrase


def account_key(seed_phrase: str) -> ExtendedKey:
    seed = Mnemonic.to_seed(seed_phrase)
    return ExtendedKey.from_seed(seed).derive(ACCOUNT_PATH)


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

"""Minimal bindings to libsecp256k1.

Every elliptic curve operation of the wallet goes through this module. The
library must be Bitcoin ABC's version, because eCash's Schnorr signatures are not
the BIP340 ones found in the upstream library.
"""

from __future__ import annotations

import ctypes
import os
import sys
from ctypes import byref, c_char_p, c_int, c_size_t, c_uint, c_void_p
from pathlib import Path

_CONTEXT_NONE = 1 << 0
_EC_COMPRESSED = (1 << 1) | (1 << 8)

_LIBRARY_NAME = {
    "darwin": "libsecp256k1.dylib",
    "win32": "libsecp256k1.dll",
}.get(sys.platform, "libsecp256k1.so")


class LibraryError(ImportError):
    """libsecp256k1 is missing, or lacks a feature that we need."""


def _load() -> ctypes.CDLL:
    path = os.environ.get("SIEVE_LIBSECP256K1") or str(
        Path(__file__).parent / "_lib" / _LIBRARY_NAME
    )
    try:
        lib = ctypes.CDLL(path)
    except OSError as e:
        raise LibraryError(
            f"Could not load libsecp256k1 ({e}). Build it with "
            "contrib/build_libsecp256k1.sh, or set SIEVE_LIBSECP256K1 to its path."
        ) from e

    signatures = {
        "context_create": ([c_uint], c_void_p),
        "context_randomize": ([c_void_p, c_char_p], c_int),
        "ec_seckey_verify": ([c_void_p, c_char_p], c_int),
        "ec_seckey_tweak_add": ([c_void_p, c_char_p, c_char_p], c_int),
        "ec_pubkey_create": ([c_void_p, c_char_p, c_char_p], c_int),
        "ec_pubkey_parse": ([c_void_p, c_char_p, c_char_p, c_size_t], c_int),
        "ec_pubkey_serialize": (
            [c_void_p, c_char_p, c_void_p, c_char_p, c_uint],
            c_int,
        ),
        "ec_pubkey_tweak_add": ([c_void_p, c_char_p, c_char_p], c_int),
        "schnorr_sign": (
            [c_void_p, c_char_p, c_char_p, c_char_p, c_void_p, c_void_p],
            c_int,
        ),
        "schnorr_verify": ([c_void_p, c_char_p, c_char_p, c_char_p], c_int),
    }
    for name, (argtypes, restype) in signatures.items():
        try:
            function = getattr(lib, f"secp256k1_{name}")
        except AttributeError as e:
            raise LibraryError(
                f"{path} has no secp256k1_{name} function. It must be built from "
                "Bitcoin ABC's source with the schnorr module."
            ) from e
        function.argtypes = argtypes
        function.restype = restype
    return lib


_lib = _load()
_ctx = _lib.secp256k1_context_create(_CONTEXT_NONE)
if not _ctx or not _lib.secp256k1_context_randomize(_ctx, os.urandom(32)):
    raise LibraryError("Could not initialize libsecp256k1")


def _check_length(name: str, value: bytes, length: int) -> None:
    # The C functions trust the caller for the size of the buffers.
    if len(value) != length:
        raise ValueError(f"{name} must be {length} bytes long, not {len(value)}")


def _parse_pubkey(pubkey: bytes) -> ctypes.Array[ctypes.c_char]:
    _check_length("pubkey", pubkey, 33)
    parsed = ctypes.create_string_buffer(64)
    if not _lib.secp256k1_ec_pubkey_parse(_ctx, parsed, pubkey, len(pubkey)):
        raise ValueError("invalid public key")
    return parsed


def _serialize_pubkey(parsed: ctypes.Array[ctypes.c_char]) -> bytes:
    output = ctypes.create_string_buffer(33)
    size = c_size_t(33)
    _lib.secp256k1_ec_pubkey_serialize(
        _ctx, output, byref(size), parsed, _EC_COMPRESSED
    )
    return output.raw


def is_valid_seckey(seckey: bytes) -> bool:
    _check_length("seckey", seckey, 32)
    return bool(_lib.secp256k1_ec_seckey_verify(_ctx, seckey))


def pubkey_from_seckey(seckey: bytes) -> bytes:
    """Return the compressed public key."""
    _check_length("seckey", seckey, 32)
    parsed = ctypes.create_string_buffer(64)
    if not _lib.secp256k1_ec_pubkey_create(_ctx, parsed, seckey):
        raise ValueError("invalid private key")
    return _serialize_pubkey(parsed)


def seckey_add(seckey: bytes, tweak: bytes) -> bytes:
    """Return seckey + tweak. Raise ValueError if the result is not a valid key."""
    _check_length("seckey", seckey, 32)
    _check_length("tweak", tweak, 32)
    # The key is modified in place, so this must be a copy: bytes are immutable.
    result = ctypes.create_string_buffer(seckey, 32)
    if not _lib.secp256k1_ec_seckey_tweak_add(_ctx, result, tweak):
        raise ValueError("invalid private key or tweak")
    return result.raw


def pubkey_add(pubkey: bytes, tweak: bytes) -> bytes:
    """Return pubkey + tweak * G. Raise ValueError if it is not a valid key."""
    _check_length("tweak", tweak, 32)
    parsed = _parse_pubkey(pubkey)
    if not _lib.secp256k1_ec_pubkey_tweak_add(_ctx, parsed, tweak):
        raise ValueError("invalid tweak")
    return _serialize_pubkey(parsed)


def schnorr_sign(seckey: bytes, msg_hash: bytes) -> bytes:
    """Return a 64 bytes signature, with a deterministic (RFC6979) nonce."""
    _check_length("seckey", seckey, 32)
    _check_length("msg_hash", msg_hash, 32)
    sig = ctypes.create_string_buffer(64)
    if not _lib.secp256k1_schnorr_sign(_ctx, sig, msg_hash, seckey, None, None):
        raise ValueError("invalid private key")
    return sig.raw


def schnorr_verify(pubkey: bytes, sig: bytes, msg_hash: bytes) -> bool:
    _check_length("sig", sig, 64)
    _check_length("msg_hash", msg_hash, 32)
    return bool(
        _lib.secp256k1_schnorr_verify(_ctx, sig, msg_hash, _parse_pubkey(pubkey))
    )

"""Conversion of what the user reads and writes, for all the interfaces."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from urllib.parse import parse_qsl, quote

from .discovery import Address
from .params import Network
from .script import decode_address
from .wallet import Wallet

SATS_PER_XEC = 100
MAX_SATS = 21_000_000_000_000 * SATS_PER_XEC


class InputError(ValueError):
    """What the user wrote is not valid."""


def format_amount(sats: int) -> str:
    return f"{Decimal(sats) / SATS_PER_XEC:,.2f}"


def format_xec(sats: int) -> str:
    return f"{format_amount(sats)} XEC"


def parse_xec(text: str) -> int:
    try:
        sats = Decimal(text.replace(",", "").replace(" ", "")) * SATS_PER_XEC
    except ArithmeticError as e:
        raise InputError(f"{text} is not a valid amount") from e
    if sats.is_finite() and sats > MAX_SATS:
        raise InputError("there are not that many XEC")
    if not sats.is_finite() or sats <= 0 or sats != int(sats):
        raise InputError("the amount must be positive, with at most 2 decimals")
    return int(sats)


def parse_peer(text: str, network: Network) -> Address:
    """Accept host, host:port, an IPv6 address or [IPv6 address]:port"""
    host, separator, port = text.rpartition(":")
    if text.startswith("[") and text.endswith("]"):
        return text[1:-1], network.port
    if not separator or (":" in host and not host.startswith("[")):
        return text, network.port
    if not port.isdecimal() or not 0 < int(port) < 65536 or not host:
        raise InputError(f"invalid peer address: {text}")
    return host.strip("[]"), int(port)


def parse_birthday(text: str, network: Network) -> tuple[int | None, int | None]:
    """Return a time or a height."""
    if text.isdecimal():
        if int(text) < network.first_height:
            raise InputError(
                f"blocks before height {network.first_height} are not supported"
            )
        return None, int(text)
    try:
        date = datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=UTC)
    except ValueError as e:
        raise InputError("the birthday must be a height or YYYY-MM-DD") from e
    if date > datetime.now(UTC):
        raise InputError("the birthday can't be in the future")
    return int(date.timestamp()), None


def format_birthday(wallet: Wallet) -> str | None:
    """Return the birthday in the format that can be parsed."""
    if (height := wallet.store.get_int("birthday_height")) is not None:
        return str(height)
    if (time_ := wallet.store.get_int("birthday_time")) is not None:
        return datetime.fromtimestamp(time_, UTC).strftime("%Y-%m-%d")
    return None


def format_filters_size(network: Network, height: int) -> str:
    """The download needed to search the blocks since this height."""
    size = network.estimate_filters(height, network.checkpoints[-1].height)
    return f"{size / 1e6:,.0f} MB"


@dataclass(frozen=True)
class PaymentRequest:
    address: str
    sats: int | None = None
    label: str = ""


def parse_payment_request(text: str, network: Network) -> PaymentRequest:
    """Accept an address, or a BIP21 URI: ecash:<address>?amount=<XEC>&label=<text>"""
    address, separator, query = text.strip().partition("?")
    decode_address(network.address_prefix, address)
    if not separator:
        return PaymentRequest(address)
    try:
        items = parse_qsl(query, keep_blank_values=True, strict_parsing=True)
    except ValueError as e:
        raise InputError("the payment request is not valid") from e
    fields = dict(items)
    # The others can change what is paid, for example with another recipient or tokens
    if unknown := fields.keys() - {"amount", "label", "message"}:
        raise InputError(
            f"this payment request is not supported ({', '.join(sorted(unknown))})"
        )
    if len(fields) != len(items):
        raise InputError("payment requests with several recipients are not supported")
    sats = parse_xec(fields["amount"]) if "amount" in fields else None
    return PaymentRequest(
        address, sats, fields.get("label") or fields.get("message") or ""
    )


def format_payment_request(request: PaymentRequest) -> str:
    fields = []
    if request.sats is not None:
        fields.append(f"amount={Decimal(request.sats) / SATS_PER_XEC}")
    if request.label:
        fields.append(f"label={quote(request.label, safe='')}")
    return request.address + ("?" + "&".join(fields) if fields else "")

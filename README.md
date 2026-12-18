# Sieve

A compact block filter wallet for eCash (BIP157 and BIP158).

Sieve talks directly to eCash nodes. It downloads the block headers and a small
filter for each block, searches its own addresses in the filters, and only downloads
the blocks that match. There is no Electrum or Chronik server, and the wallet never
sends its list of addresses to anyone.

**This is an early version. Don't use it with money that you can't afford to lose.**

## Setup

Python 3.11 or later is needed, and the source code of Bitcoin ABC to build
libsecp256k1 with eCash's Schnorr signatures:

    contrib/build_libsecp256k1.sh /path/to/bitcoin-abc
    pip install -e .

## Usage

    sieve create
    sieve sync --peer my.node:8333
    sieve watch --peer my.node:8333
    sieve address
    sieve send ecash:q... 1000 --peer my.node:8333
    sieve restore --birthday 2026-01-31
    sieve seed
    sieve peers

The wallet is stored in `wallet.sieve`, see `sieve --help` to change that. Without
`--peer`, the nodes are found with the DNS seeds.

`sieve sync` finds the new transactions and stops, while `sieve watch` stays connected
and shows them when they are mined. Other commands can be used at the same time.

The backup of a wallet is its seed phrase. Write it down with the birthday, which
makes restoring much faster. `sieve create` shows both, and `sieve seed` shows them
again.

Nodes only serve block filters with these options, which are off by default:

    bitcoind -blockfilterindex=1 -peerblockfilters=1

On 2026-12-18, none of the 64 reachable mainnet nodes found with the DNS seeds did.
So for now, you need to run such a node or to know one.

## What is verified

- Headers: proof of work, difficulty and time, from a checkpoint copied from Bitcoin
  ABC. The chain with the most work is used.
- Filters: all the peers must agree about them. If they don't, the sync stops.
- Blocks: the transactions must match the header.

A node can't invent a payment without mining a block. But it can hide some by serving
wrong filters, if it is the only peer or if all the peers lie together. A node also
sees which blocks are downloaded, and which transactions are sent.

## Limitations

- Incoming payments are only seen when they are in a block.
- No avalanche finality: a payment in the last block can still be reversed.
- Nodes don't tell why they reject a transaction. A payment that stays pending is
  sent again at each sync, and there is no command to cancel it.
- eTokens are not supported. The coins of any transaction that may carry some are
  locked, so that they are not burned.
- Single account, at `m/44'/1899'/0'`, with P2PKH addresses. BIP39 passphrases are
  not supported.
- Only the blocks after November 2020 can be searched.

## Tests

    pytest
    BITCOIND=/path/to/bitcoind pytest    # also runs the tests with a regtest node
    ruff check . && ruff format --check . && mypy

## Credits

The P2P messages follow Bitcoin ABC's functional test framework, and the
libsecp256k1 bindings and the address format follow Electrum ABC. Both are under the
MIT license.

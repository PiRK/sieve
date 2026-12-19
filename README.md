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
    contrib/build_libgcs.sh
    pip install -e .[gui]

The second script builds a small library that searches the block filters. It is optional,
but restoring a wallet takes minutes instead of seconds without it.

Without `[gui]`, only the command line is installed.

## Graphical interface

    sieve-gui

It shows the history, addresses and coins of a wallet, with more actions in the menu of
the right button. It can also send and receive, and create or restore a wallet. It stays
connected to the nodes, and uses the same files as the command line.

If no node is found, choose one in Network > Nodes, or with `sieve-gui --peer my.node`.

## Command line

    sieve create
    sieve sync --peer my.node:8333
    sieve watch --peer my.node:8333
    sieve address
    sieve send ecash:q... 1000 --peer my.node:8333
    sieve restore --birthday 2026-01-31
    sieve find-path --peer my.node:8333
    sieve rescan --birthday 2017-08-01 --peer my.node:8333
    sieve seed
    sieve peers

Without `--peer`, Sieve looks for nodes that serve block filters: it tries those of the
DNS seeds, and asks them for the addresses of others. The good ones are remembered,
including those given with `--peer`, so this option is only needed once.

The files are in the data directory of the user, see `--data-dir` to change it:

- Linux: `~/.local/share/sieve`
- macOS: `~/Library/Application Support/Sieve`
- Windows: `%LOCALAPPDATA%\Sieve`

`wallet.sieve` is the default wallet. Use `-w` for another file, anywhere. The block
headers and filters are in `mainnet.chain`, and the known nodes in `mainnet.peers`. Both
are shared by all your wallets, and can be deleted: what is needed is downloaded again.

Sieve has only been tested on Linux, and it does not run on Windows yet.

`sieve sync` finds the new transactions and stops, while `sieve watch` stays connected
and shows them when they are mined. Other commands can be used at the same time.

The backup of a wallet is its seed phrase. Write it down with the birthday, which
makes restoring much faster. `sieve create` shows both, and `sieve seed` shows them
again.

## Restoring the wallet of another program

Any BIP39 seed phrase can be restored, in all the languages of BIP39. Use
`--passphrase` if it is extended with a passphrase, and `--path` if you know the
derivation path of the account:

    sieve restore --passphrase --path "m/44'/899'/0'"

Compare the first address that it shows with the one of your wallet. If you don't know
the path, `sieve find-path` searches payments with the same common paths as Electrum
ABC, and lets you choose one of them.

The addresses must be P2PKH, at `<path>/0/*` for the receiving addresses and
`<path>/1/*` for the change. The seed phrases made by Electrum with its own format are
not BIP39, so they are not supported.

## Older wallets

`sieve restore` asks when the wallet was first used, unless `--birthday` is given. The
default is November 2020. Older coins are not found with it, even if they are still
there. To search older blocks later:

    sieve rescan --birthday 2017-08-01 --peer my.node:8333

The filters of older blocks are much larger, mostly those of 2016 and 2017. Going back
to August 2017 needs about 300 MB, and going back to September 2013 about 2.4 GB. They
are only downloaded once, for all your wallets. Searching all the blocks since 2013 takes
several minutes. If it is interrupted, it continues at the next sync.

BIP39 seed phrases were created in September 2013, so there is nothing to find before.

## Nodes

Nodes only serve block filters with these options, which are off by default:

    bitcoind -blockfilterindex=1 -peerblockfilters=1

On 2026-12-18, no public mainnet node did. So for now, you need to run such a node or to
know one. `sieve peers` shows those that can be found.

## What is verified

- Headers: proof of work, difficulty and time, from the last checkpoint copied from
  Bitcoin ABC. The chain with the most work is used. The headers before that checkpoint
  are proved by its hash.
- Filters: those before the last checkpoint are proved by its filter header, which is
  part of Sieve like the checkpoint. For the next ones, all the peers must agree. If they
  don't, the block is downloaded to see whose filter is wrong, and those peers are not
  used anymore. The filters received earlier are compared with the current peers too, and
  replaced if they were false.
- Blocks: the transactions must match the header.

A node can't invent a payment without mining a block. But it can hide recent ones by
serving wrong filters, if it is the only peer or if all the peers lie together. They are
found as soon as there is an honest peer.

When two filters both look right, the sync stops. This can happen when an input does not
reveal which address it spends, so a dishonest peer could use it to block the wallet.
Use `--peer` with a node that you trust in this case.

## Privacy

When Sieve finds the nodes by itself, those that serve filters only give the headers and
the filters. The blocks come from up to three ordinary nodes, chosen at random for each
block, and the transactions are only sent to them. So no node sees all the blocks that
are downloaded, which would help to guess the addresses of the wallet. They are only
connected when they are needed.

The nodes that serve filters are still used for this if no ordinary node can be reached,
or if none of them has the block. With `--peer`, or the nodes chosen in the graphical
interface, no other node is used: they see which blocks are downloaded, and which
transactions are sent.

## Limitations

- Incoming payments are only seen when they are in a block.
- No avalanche finality: a payment in the last block can still be reversed.
- Nodes don't tell why they reject a transaction. A payment that stays pending is
  sent again at each sync, and there is no command to cancel it.
- eTokens are not supported. The coins of any transaction that may carry some are
  locked, so that they are not burned.
- Only one account for each wallet file.

## Tests

    pytest
    BITCOIND=/path/to/bitcoind pytest    # also runs the tests with a regtest node
    ruff check . && ruff format --check . && mypy

## Credits

The P2P messages follow Bitcoin ABC's functional test framework, and the
libsecp256k1 bindings and the address format follow Electrum ABC. Both are under the
MIT license.

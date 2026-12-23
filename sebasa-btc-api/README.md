# Bitcoin Node API — Umbrel App

Lightweight REST API for your local Bitcoin node + Mempool. Built with FastAPI, only 4 dependencies.

## Dependencies

| Package  | Purpose                        |
|----------|--------------------------------|
| fastapi  | Web framework                  |
| uvicorn  | ASGI server                    |
| bit      | Bitcoin key/transaction utils  |
| httpx    | Async HTTP client for Mempool  |

## Endpoints

### Node Info
| Method | Endpoint        | Description                      |
|--------|-----------------|----------------------------------|
| GET    | `/info`         | Node status, sync, connections   |
| GET    | `/blockheight`  | Current block height             |
| GET    | `/health`       | Health check (node + mempool)    |

### Fees (via Mempool)
| Method | Endpoint              | Description              |
|--------|-----------------------|--------------------------|
| GET    | `/fees/recommended`   | Recommended fee rates    |
| GET    | `/fees/mempool`       | Fee distribution         |

### Address
| Method | Endpoint                   | Description              |
|--------|----------------------------|--------------------------|
| GET    | `/address/{addr}`          | Balance & tx count       |
| GET    | `/address/{addr}/utxos`    | Unspent outputs          |
| GET    | `/address/{addr}/txs`      | Transaction history      |

### Transactions
| Method | Endpoint          | Description                          |
|--------|-------------------|--------------------------------------|
| GET    | `/tx/{txid}`      | Transaction details                  |
| GET    | `/tx/{txid}/hex`  | Raw transaction hex                  |
| GET    | `/tx/{txid}/rsz`  | Extract R, S, Z, pubkey per input    |
| POST   | `/tx/broadcast`   | Broadcast raw tx `{"hex": "..."}`    |

### Sweep
| Method | Endpoint        | Description                                                        |
|--------|-----------------|--------------------------------------------------------------------|
| GET    | `/sweep/{key}`  | Sweep all funds of a WIF **or** hex private key (auto-detected)    |

`{key}` can be a mainnet WIF (`5…`, `K…`, `L…`) or a hex private key (1–64 hex digits, with or without `0x`).
Anything else returns `400`. Funds go to your **sweep address**, which is kept out of this public repo:
set it with the `SWEEP_ADDRESS` env var, or write it to `${DATA_DIR}/sweep_address.txt`
(`app-data/sebasa-btc-api/data/sweep_address.txt` on the node). If neither is set, `/sweep` returns `503`.

- UTXOs come from the **local Mempool** (never from third-party APIs), including unconfirmed ones.
- Checked addresses: compressed P2PKH and P2SH-P2WPKH; for hex keys also the uncompressed P2PKH.
  Native segwit (`bc1q…`) can't be signed by `bit`: if it holds funds, it's listed under `skipped`.
- Fee: `HIGH_FEE` sat/vB (default 150), RBF disabled. One transaction per key variant with funds.
- The key is redacted from the access log (`GET /sweep/<redacted>`).
- `404` if there is nothing to sweep, `422` if the funds can't cover the fee.

```json
{"type": "wif", "to": "bc1q…", "fee_sat_vb": 150,
 "txs": [{"txid": "…", "from": ["1BgGZ9…", "3JvL6Y…"], "inputs": 2, "amount_sats": 220000}],
 "checked": ["…"], "skipped": []}
```

### Worker Notifications
| Method | Endpoint           | Description                                    |
|--------|--------------------|------------------------------------------------|
| POST   | `/btcpuzzleinfo`   | Webhook for worker status & key verification   |

### Mempool
| Method | Endpoint           | Description              |
|--------|--------------------|--------------------------|
| GET    | `/mempool`         | Mempool stats from node  |
| GET    | `/mempool/recent`  | Recent mempool txs       |

## RSZ Endpoint

`GET /tx/{txid}/rsz` parses the raw transaction and extracts ECDSA signature components for each input:

```json
{
  "txid": "abc123...",
  "inputs": [
    {
      "vin": 0,
      "R": "a1b2c3...",
      "S": "d4e5f6...",
      "Z": "789abc...",
      "pubkey": "04abcd...",
      "sighash_type": 1
    }
  ]
}
```

**Supported input types:**
- P2PKH (legacy) — full R, S, Z extraction
- P2WPKH (segwit v0) — R, S extracted; Z shows `requires_utxo_amount` (BIP143 needs the input value which isn't in the raw tx)
- Multisig / Taproot — not currently supported

## Environment Variables

| Variable              | Default         | Description                 |
|-----------------------|-----------------|-----------------------------|
| `BITCOIN_RPC_USER`    | `umbrel`        | Node RPC username           |
| `BITCOIN_RPC_PASS`    | —               | Node RPC password           |
| `BITCOIN_RPC_HOST`    | `bitcoin.local`       | Node hostname/IP            |
| `BITCOIN_RPC_PORT`    | `8332`          | Node RPC port               |
| `MEMPOOL_HOST`        | `mempool.local`   | Mempool API hostname/IP     |
| `MEMPOOL_PORT`        | `3006`          | Mempool API port            |
| `SWEEP_ADDRESS`       | — (or `sweep_address.txt`) | Destination for sweep calls (kept out of the repo) |
| `DATA_DIR`            | `/data`         | Volume where `sweep_address.txt` lives |
| `HIGH_FEE`            | `150`           | Sweep fee rate (sat/vB)     |
| `TELEGRAM_TOKEN`      | —               | Bot token for notifications |
| `TELEGRAM_CHATID`     | —               | Chat ID for notifications   |
| `WEBHOOKHA`           | —               | Webhook URL for key found   |


## Install on Umbrel

Copy this folder to your Umbrel app directory and install, or run manually:

```bash
docker-compose up -d
```

API docs available at `http://umbrel.local:7891/docs` (auto-generated by FastAPI).
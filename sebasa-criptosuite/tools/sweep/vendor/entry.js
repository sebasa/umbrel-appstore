// Bundle para la herramienta Sweep de Cripto Suite.
import * as btc from '@scure/btc-signer';
import { secp256k1 } from '@noble/curves/secp256k1.js';
import { sha256 } from '@noble/hashes/sha2.js';
import { ripemd160 } from '@noble/hashes/legacy.js';
import { hex, createBase58check } from '@scure/base';
globalThis.BTC = { btc, secp256k1, sha256, ripemd160, hex, base58check: createBase58check(sha256) };

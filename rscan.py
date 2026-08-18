#!/usr/bin/env python3
"""
rscan.py - scan Bitcoin address transactions for reused ECDSA 'r' values in input signatures.

Usage:
  python rscan.py --address 1ABC... [--api https://blockchain.info] [--limit 50]

Notes:
 - This focuses on parsing scriptSig (classic, non-segwit) input signatures.
 - Segwit signatures are in witness data and are not covered by this scanner unless the API
   returns witness data or raw transaction hex.
"""
import argparse
import collections
import logging
import time
from typing import Optional, Tuple, Dict, List

import requests

# Configure logging
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s: %(message)s")


def fetch_rawaddr(address: str, api_base: str = "https://blockchain.info", limit: int = 50, offset: int = 0, timeout: int = 15):
    """
    Fetch a page of transactions for address using blockchain.info's /rawaddr endpoint.
    Returns parsed JSON.
    """
    url = f"{api_base.rstrip('/')}/rawaddr/{address}"
    params = {"limit": limit, "offset": offset}
    resp = requests.get(url, params=params, timeout=timeout)
    resp.raise_for_status()
    return resp.json()


def parse_pushdata_first(data: bytes) -> Optional[bytes]:
    """
    Parse first pushed data item from a script (scriptSig). Return its raw bytes
    or None if not a standard push.
    """
    if not data:
        return None
    idx = 0
    op = data[idx]
    idx += 1
    if op <= 0x4b:  # small push
        length = op
    elif op == 0x4c:  # OP_PUSHDATA1
        if idx >= len(data):
            return None
        length = data[idx]
        idx += 1
    elif op == 0x4d:  # OP_PUSHDATA2
        if idx + 1 >= len(data):
            return None
        length = int.from_bytes(data[idx:idx + 2], "little")
        idx += 2
    elif op == 0x4e:  # OP_PUSHDATA4
        if idx + 3 >= len(data):
            return None
        length = int.from_bytes(data[idx:idx + 4], "little")
        idx += 4
    else:
        # Not a push op (or more complex script)
        return None

    if idx + length > len(data):
        return None
    return data[idx:idx + length]


def parse_der_r(der: bytes) -> Optional[int]:
    """
    Parse an ASN.1/DER ECDSA signature (DER sequence of two INTEGERs: r and s) and return r as int.
    der should NOT include the trailing sighash byte (i.e. it's the pure DER sequence).
    Basic, defensive manual parsing without full ASN.1 dependency.
    """
    try:
        if len(der) < 6:
            return None
        if der[0] != 0x30:
            return None
        total_len = der[1]
        # basic bounds check
        if total_len + 2 != len(der):
            # some providers may give DER with different length encoding; be tolerant
            if total_len > len(der) - 2:
                return None
        idx = 2
        if der[idx] != 0x02:
            return None
        idx += 1
        r_len = der[idx]
        idx += 1
        r_bytes = der[idx:idx + r_len]
        if len(r_bytes) != r_len:
            return None
        # r is big-endian integer
        r_int = int.from_bytes(r_bytes, "big")
        return r_int
    except Exception:
        return None


def extract_r_from_scriptsig_hex(script_hex: str) -> Optional[int]:
    """
    Given a script (hex string) from input['script'], parse and return r integer if found.
    The script is expected to be like: <pushlen><DER sig + sighash><pushlen><pubkey>...
    """
    try:
        data = bytes.fromhex(script_hex)
    except Exception:
        return None

    first_push = parse_pushdata_first(data)
    if not first_push:
        return None
    # signature is typically DER + 1-byte sighash type at end; remove last byte if present
    if len(first_push) < 1:
        return None
    der = first_push[:-1] if len(first_push) >= 1 else first_push
    r = parse_der_r(der)
    return r


def scan_address(address: str, api_base: str = "https://blockchain.info", page_limit: int = 50):
    """
    Scan all transactions for address and find reused r values across all input signatures.
    """
    logging.info("Scanning address %s using API %s", address, api_base)
    offset = 0
    total_txs = None
    seen_r: Dict[int, List[Tuple[str, int, str]]] = collections.defaultdict(list)
    errors = 0

    while True:
        try:
            data = fetch_rawaddr(address, api_base=api_base, limit=page_limit, offset=offset)
        except requests.HTTPError as e:
            logging.error("HTTP error while fetching transactions: %s", e)
            raise
        except requests.RequestException as e:
            errors += 1
            logging.warning("Network error, retrying after backoff: %s", e)
            time.sleep(min(60, 2 ** errors))
            if errors > 5:
                raise
            continue

        if total_txs is None:
            total_txs = data.get("n_tx", None)
            logging.info("Total transactions reported: %s", total_txs)

        txs = data.get("txs", [])
        if not txs:
            break

        for tx in txs:
            tx_hash = tx.get("hash")
            inputs = tx.get("inputs", [])
            for vin_index, vin in enumerate(inputs):
                script_hex = vin.get("script")
                if not script_hex:
                    continue
                r_val = extract_r_from_scriptsig_hex(script_hex)
                if r_val is not None:
                    seen_r[r_val].append((tx_hash, vin_index, script_hex))

        offset += len(txs)
        # stop if we've fetched all txs
        if total_txs is not None and offset >= total_txs:
            break
        # blockchain.info may limit; break defensively if no more txs returned
        if len(txs) < page_limit:
            break
        # be polite
        time.sleep(0.2)

    # Now find reused r values
    duplicates = {r: occ for r, occ in seen_r.items() if len(occ) > 1}
    if not duplicates:
        logging.info("No reused r values found for address %s", address)
        return {}

    # Print summary
    logging.warning("Found %d reused r value(s)!", len(duplicates))
    for r, occ in duplicates.items():
        print("\n=== Reused r: 0x%s ===" % format(r, "x"))
        for tx_hash, vin_index, script_hex in occ:
            print(" - tx: %s input_index: %d script: %s" % (tx_hash, vin_index, script_hex))

    return duplicates


def main():
    p = argparse.ArgumentParser(description="Scan Bitcoin address for reused ECDSA r-values in input signatures.")
    p.add_argument("--address", "-a", required=True, help="Bitcoin address to scan")
    p.add_argument("--api", default="https://blockchain.info", help="API base URL (default: https://blockchain.info)")
    p.add_argument("--limit", type=int, default=50, help="Transactions per page (default: 50)")
    args = p.parse_args()

    try:
        scan_address(args.address, api_base=args.api, page_limit=args.limit)
    except Exception as exc:
        logging.exception("Fatal error: %s", exc)


if __name__ == "__main__":
    main()

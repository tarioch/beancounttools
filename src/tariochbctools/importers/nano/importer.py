import logging
from datetime import UTC, datetime
from decimal import Decimal
from os import path
from typing import Any

import beangulp
import requests
import yaml
from beancount.core import amount, data
from beancount.core.number import D

from tariochbctools.importers.general.deduplication import ReferenceDuplicatesComparator
from tariochbctools.importers.general.network import REQUEST_TIMEOUT
from tariochbctools.importers.general.priceLookup import PriceLookup

DEFAULT_CURRENCY = "XNO"
DEFAULT_RPC_URL = "https://node.somenano.com/proxy"
PAGE_SIZE = 500
# 1 XNO = 10^30 raw
RAW_DIGITS = 30


def nano_raw_to_xno(raw: str) -> Decimal:
    """Convert a raw amount (up to 39 digits) to XNO without rounding."""
    digits = raw.rjust(RAW_DIGITS + 1, "0")
    whole = digits[:-RAW_DIGITS]
    fraction = digits[-RAW_DIGITS:].rstrip("0")
    return D(f"{whole}.{fraction}" if fraction else whole)


def nano_account_history(rpc_url: str, account: str) -> list[dict[str, Any]]:
    """All blocks of an account, newest first, following the node's pagination."""
    history: list[dict[str, Any]] = []
    head: str | None = None
    while True:
        request = {
            "action": "account_history",
            "account": account,
            "count": str(PAGE_SIZE),
        }
        if head:
            request["head"] = head
        response = requests.post(rpc_url, json=request, timeout=REQUEST_TIMEOUT)
        response.raise_for_status()
        result = response.json()
        # an account that has never received a block is "Account not found" on some nodes
        if result.get("error") == "Account not found":
            return history
        if "error" in result:
            raise ValueError(f"Nano RPC error for {account}: {result['error']}")
        # an account without blocks returns an empty string instead of a list
        history.extend(result.get("history") or [])
        head = result.get("previous")
        if not head:
            return history


class Importer(beangulp.Importer):
    """An importer for Nano (XNO) accounts, read from a Nano node's RPC."""

    def identify(self, filepath: str) -> bool:
        return path.basename(filepath).endswith("nano.yaml")

    def account(self, filepath: str) -> data.Account:
        return ""

    def extract(self, filepath: str, existing: data.Entries) -> data.Entries:
        with open(filepath) as file:
            config = yaml.safe_load(file)
        self.config = config
        priceLookup = PriceLookup(existing, config["base_ccy"])

        entries: data.Entries = []
        for address in self.config["addresses"]:
            entries.extend(self.extractAddress(address, file.name, priceLookup))
        return entries

    def extractAddress(
        self, address: dict[str, Any], filename: str, priceLookup: PriceLookup
    ) -> data.Entries:
        currency = address.get("currency", DEFAULT_CURRENCY)
        baseCcy = self.config["base_ccy"]
        rpcUrl = self.config.get("rpc_url", DEFAULT_RPC_URL)

        entries: data.Entries = []
        for block in nano_account_history(rpcUrl, address["address"]):
            if block.get("confirmed", "true") != "true":
                continue
            if block["type"] not in ("send", "receive"):
                continue
            # local_timestamp is when the node saw the block, nodes report 0 for blocks they have no time for
            timestamp = int(block.get("local_timestamp", "0"))
            if timestamp == 0:
                logging.warning(
                    "Skipping Nano block %s of %s, the node has no timestamp for it",
                    block["hash"],
                    address["address"],
                )
                continue

            date = datetime.fromtimestamp(timestamp, UTC).date()
            amt = nano_raw_to_xno(block["amount"])
            if block["type"] == "send":
                # a send reduces existing lots, an empty cost spec lets the booking pick them
                # copy_negate keeps every digit; unary minus would round to 28
                amt = amt.copy_negate()
                cost = data.CostSpec(None, None, None, None, None, False)
            else:
                price = priceLookup.fetchPriceAmount(currency, date)
                cost = data.CostSpec(price, None, baseCcy, None, None, False)
            meta = data.new_metadata(filename, 0, {"ref": block["hash"]})
            entries.append(
                data.Transaction(
                    meta,
                    date,
                    "*",
                    "",
                    address["narration"],
                    data.EMPTY_SET,
                    data.EMPTY_SET,
                    [
                        data.Posting(
                            address["asset_account"],
                            amount.Amount(amt, currency),
                            cost,
                            None,
                            None,
                            None,
                        ),
                    ],
                )
            )

        return entries

    cmp = ReferenceDuplicatesComparator()

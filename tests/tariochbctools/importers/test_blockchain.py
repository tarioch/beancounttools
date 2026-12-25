import datetime
from unittest.mock import MagicMock, patch

import pytest
from beancount.core import data
from beancount.core.number import D
from beancount.parser import parser, printer

from tariochbctools.importers.blockchain import importer as bcimp
from tariochbctools.importers.general.network import REQUEST_TIMEOUT

# synthetic accounts and hashes, not real ones
NANO_ADDRESS = "nano_1111111111111111111111111111111111111111111111111111hifc8npp"

CONFIG = f"""
base_ccy: CHF
addresses:
  - address: '{NANO_ADDRESS}'
    currency: 'XNO'
    narration: 'Nano wallet'
    asset_account: 'Assets:MyCrypto:XNO'
"""


def block(type_, amount, timestamp="1796182064", hash_="A" * 64, confirmed="true"):
    return {
        "type": type_,
        "account": NANO_ADDRESS,
        "amount": amount,
        "local_timestamp": timestamp,
        "height": "1",
        "hash": hash_,
        "confirmed": confirmed,
    }


def response(payload):
    result = MagicMock()
    result.json.return_value = payload
    return result


def extract(tmp_path, *payloads, config=CONFIG):
    configFile = tmp_path / "blockchain.yaml"
    configFile.write_text(config, encoding="utf-8")
    with patch.object(
        bcimp.requests, "post", side_effect=[response(p) for p in payloads]
    ) as post:
        entries = bcimp.Importer().extract(str(configFile), [])
    return entries, post


def postings(entries):
    return [e.postings[0] for e in entries]


@pytest.mark.parametrize(
    "raw,xno",
    [
        ("0", "0"),
        ("1", "0.000000000000000000000000000001"),
        ("10000000000000000000000000", "0.00001"),
        ("1000000000000000000000000000000", "1"),
        ("29896884890000000000000000000000", "29.89688489"),
        (
            "340282366920938463463374607431768211455",
            "340282366.920938463463374607431768211455",
        ),
    ],
)
def test_nano_raw_to_xno_is_exact(raw, xno):
    assert bcimp.nano_raw_to_xno(raw) == D(xno)
    assert format(bcimp.nano_raw_to_xno(raw), "f") == xno


def test_nano_send_is_negative_receive_is_positive(tmp_path):
    entries, post = extract(
        tmp_path,
        {
            "account": NANO_ADDRESS,
            "history": [
                block("send", "10000000000000000000000000", hash_="B" * 64),
                block("receive", "1000000000000000000000000000000", hash_="C" * 64),
            ],
        },
    )

    assert [p.units.number for p in postings(entries)] == [D("-0.00001"), D("1")]
    assert all(p.units.currency == "XNO" for p in postings(entries))
    assert all(p.account == "Assets:MyCrypto:XNO" for p in postings(entries))
    assert [e.meta["ref"] for e in entries] == ["B" * 64, "C" * 64]
    assert entries[0].date == datetime.date(2026, 12, 2)
    # a send takes existing lots, a receive gets the price of the day
    assert postings(entries)[0].cost == data.CostSpec(
        None, None, None, None, None, False
    )
    assert postings(entries)[1].cost.currency == "CHF"

    request = post.call_args.kwargs
    assert post.call_args.args[0] == bcimp.NANO_DEFAULT_RPC_URL
    assert request["json"]["action"] == "account_history"
    assert request["json"]["account"] == NANO_ADDRESS
    assert request["timeout"] == REQUEST_TIMEOUT


def test_nano_send_keeps_every_digit(tmp_path):
    # 1234567890123456789012345678901 raw is above 2**53 and has 31 digits,
    # more than the 28 of the default decimal context
    raw = "1234567890123456789012345678901"
    entries, _ = extract(
        tmp_path,
        {
            "account": NANO_ADDRESS,
            "history": [
                block("send", raw, hash_="B" * 64),
                block("receive", raw, hash_="C" * 64),
            ],
        },
    )

    assert [p.units.number for p in postings(entries)] == [
        D("-1.234567890123456789012345678901"),
        D("1.234567890123456789012345678901"),
    ]


def test_nano_entries_print_and_parse(tmp_path):
    entries, _ = extract(
        tmp_path,
        {
            "account": NANO_ADDRESS,
            "history": [block("send", "10000000000000000000000000")],
        },
    )

    text = printer.format_entry(entries[0])
    assert "-0.00001 XNO" in text
    parsed, errors, _ = parser.parse_string(text)
    assert not errors
    assert parsed[0].postings[0].units.number == D("-0.00001")


def test_nano_follows_pagination(tmp_path):
    entries, post = extract(
        tmp_path,
        {
            "history": [block("receive", "1", hash_="D" * 64)],
            "previous": "E" * 64,
        },
        {"history": [block("receive", "2", hash_="E" * 64)]},
    )

    assert [e.meta["ref"] for e in entries] == ["D" * 64, "E" * 64]
    assert "head" not in post.call_args_list[0].kwargs["json"]
    assert post.call_args_list[1].kwargs["json"]["head"] == "E" * 64


def test_nano_skips_unconfirmed_and_untimed_blocks(tmp_path):
    entries, _ = extract(
        tmp_path,
        {
            "history": [
                block("receive", "1", hash_="F" * 64, confirmed="false"),
                block("receive", "1", hash_="0" * 64, timestamp="0"),
                block("change", "0", hash_="1" * 64),
                block("receive", "1", hash_="2" * 64),
            ]
        },
    )

    assert [e.meta["ref"] for e in entries] == ["2" * 64]


def test_nano_account_without_blocks(tmp_path):
    entries, _ = extract(tmp_path, {"account": NANO_ADDRESS, "history": ""})

    assert entries == []


def test_nano_account_never_opened(tmp_path):
    # rainstorm.city answers this for an account with no blocks
    entries, _ = extract(tmp_path, {"error": "Account not found"})

    assert entries == []


def test_nano_rpc_error(tmp_path):
    with pytest.raises(ValueError, match="Bad account number"):
        extract(tmp_path, {"error": "Bad account number"})


def test_nano_custom_rpc_url(tmp_path):
    _, post = extract(
        tmp_path,
        {"history": []},
        config=CONFIG + "nano_rpc_url: 'http://127.0.0.1:7076'\n",
    )

    assert post.call_args.args[0] == "http://127.0.0.1:7076"


def test_other_currencies_still_use_blockcypher(tmp_path):
    configFile = tmp_path / "blockchain.yaml"
    configFile.write_text(
        "base_ccy: CHF\naddresses:\n  - address: 'SOMEADDRESS'\n    currency: 'BTC'\n"
        "    narration: 'Some Narration'\n    asset_account: 'Assets:MyCrypto:BTC'\n",
        encoding="utf-8",
    )
    with (
        patch.object(
            bcimp.blockcypher,
            "get_address_details",
            return_value={
                "txrefs": [
                    {
                        "tx_hash": "abc",
                        "confirmed": datetime.datetime(2026, 9, 1, 10, 0),
                        "value": 100000,
                    }
                ]
            },
        ) as details,
        patch.object(bcimp.requests, "post") as post,
    ):
        entries = bcimp.Importer().extract(str(configFile), [])

    details.assert_called_once_with("SOMEADDRESS", coin_symbol="btc")
    post.assert_not_called()
    assert entries[0].postings[0].units.number == D("0.001")

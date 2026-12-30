import json
from contextlib import contextmanager
from datetime import date
from unittest.mock import MagicMock, patch

import pytest
from beancount.core.number import D

from tariochbctools.importers.transferwise import importer as twimp

PROFILES = {
    "tok-a": [{"id": 11}, {"id": 12}],
    "tok-b": [{"id": 13}],
}
ACCOUNTS = [{"id": 21, "balances": [{"currency": "EUR"}]}]
STATEMENT = {
    "transactions": [
        {
            "referenceNumber": "CARD-1",
            "date": "2026-01-02T10:00:00.000Z",
            "amount": {"value": -12.5, "currency": "EUR"},
            "details": {"description": "Coffee"},
        }
    ]
}


def write_config(directory, token):
    directory.mkdir()
    config = directory / "transferwise.yaml"
    config.write_text(
        f"token: {token}\nbaseAccount: 'Assets:Wise:'\nprivateKeyPath: private.pem\n",
        encoding="utf-8",
    )
    return str(config)


@contextmanager
def fake_wise():
    def get(url, headers, **_):
        token = headers["Authorization"].removeprefix("Bearer ")
        payload = PROFILES[token] if url.endswith("/profiles") else ACCOUNTS
        return MagicMock(json=lambda: payload)

    statement = MagicMock(status=200, data=json.dumps(STATEMENT))
    with (
        patch.object(twimp.requests, "get", side_effect=get) as accounts,
        patch.object(twimp.http, "request", return_value=statement) as statements,
    ):
        yield accounts, statements


@pytest.mark.parametrize(
    "kwargs, profile_id",
    [({}, 11), ({"profileId": 42}, 42)],
    ids=["first profile of the account", "configured profile"],
)
def test_extract_uses_profile(tmp_path, kwargs, profile_id):
    config = write_config(tmp_path / "a", "tok-a")

    with fake_wise() as (accounts, statements):
        entries = twimp.Importer(**kwargs).extract(config, [])

    assert accounts.call_args.kwargs["params"] == {"profileId": profile_id}
    assert f"/v3/profiles/{profile_id}/" in statements.call_args.args[1]

    assert len(entries) == 1
    assert entries[0].date == date(2026, 1, 2)
    assert entries[0].postings[0].account == "Assets:Wise:EUR"
    assert entries[0].postings[0].units.number == D("-12.5")


def test_extract_looks_up_profile_for_each_config(tmp_path):
    importer = twimp.Importer()

    with fake_wise() as (accounts, statements):
        importer.extract(write_config(tmp_path / "a", "tok-a"), [])
        importer.extract(write_config(tmp_path / "b", "tok-b"), [])

    assert accounts.call_args.kwargs["params"] == {"profileId": 13}
    assert "/v3/profiles/13/" in statements.call_args.args[1]

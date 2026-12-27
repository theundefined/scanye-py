"""Sending to KSeF/buyers is irreversible, so it must not miss, repeat or hide anything."""

import json
import logging
from datetime import datetime

import httpx
import pytest
import respx
from click.testing import CliRunner

from scanye import cli
from scanye.client import ScanyeClient
from scanye.exceptions import ScanyeRequestError, ScanyeUncertainResultError
from scanye.models import Invoice

API = "https://api.scanye.pl"
KSEF_URL = f"{API}/operational-invoices/send-to-ksef?context=InvoicePreview"


@pytest.fixture(autouse=True)
def config(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "CONFIG_DIR", tmp_path / "scanye")
    monkeypatch.setattr(cli, "CONFIG_FILE", tmp_path / "scanye" / "config.json")
    cli.save_config({"token": "test-token"})


@pytest.fixture
def api():
    with respx.mock(assert_all_called=False) as router:
        router.get(f"{API}/auth/info").mock(return_value=httpx.Response(200, json={"clientId": "client-1"}))
        yield router


def _serve_invoices(api, items):
    def respond(request):
        body = json.loads(request.content)
        return httpx.Response(200, json=items[body["offset"] : body["offset"] + body["limit"]])

    return api.post(f"{API}/invoices/fetch").mock(side_effect=respond)


def _sales(invoice_id, **extra):
    """A confirmed, not yet sent sales invoice from the current accounting month."""
    return {
        "id": invoice_id,
        "dateAuthenticated": "2026-01-01T00:00:00",
        "data": {"accounting": {"sales": {"value": "true"}}},
        "annotations": {"accountingMonth": datetime.now().strftime("%Y-%m")},
        **extra,
    }


def _freeze(monkeypatch, year, month):
    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(year, month, 15)

    monkeypatch.setattr(cli, "datetime", Frozen)


@pytest.mark.parametrize(
    ("year", "month", "expected"),
    [(2026, 1, "2025-11"), (2026, 2, "2025-12"), (2026, 3, "2026-01"), (2026, 12, "2026-10")],
)
def test_send_all_looks_two_months_back(api, monkeypatch, year, month, expected):
    _freeze(monkeypatch, year, month)
    fetch = _serve_invoices(api, [])

    CliRunner().invoke(cli.cli, ["invoices", "send-ksef", "--all"])

    assert f"annotations.accountingMonth>={expected}" in json.loads(fetch.calls.last.request.content)["filter"]


def test_send_all_sends_every_page_and_no_duplicates(api):
    _serve_invoices(api, [_sales(f"inv-{i}") for i in range(1230)])
    send = api.post(KSEF_URL).mock(return_value=httpx.Response(200))

    result = CliRunner().invoke(cli.cli, ["invoices", "send-ksef", "inv-5", "--all"])

    assert result.exit_code == 0
    sent = json.loads(send.calls.last.request.content)
    assert len(sent) == 1230
    assert set(sent) == {f"inv-{i}" for i in range(1230)}


def test_send_all_terminates_if_the_server_ignores_offset(api):
    api.post(f"{API}/invoices/fetch").mock(return_value=httpx.Response(200, json=[_sales("a"), _sales("b")]))
    send = api.post(KSEF_URL).mock(return_value=httpx.Response(200))
    CliRunner().invoke(cli.cli, ["invoices", "send-ksef", "--all"])
    assert json.loads(send.calls.last.request.content) == ["a", "b"]


def test_explicit_id_is_sent_even_if_all_finds_nothing(api):
    _serve_invoices(api, [])
    send = api.post(KSEF_URL).mock(return_value=httpx.Response(200))
    CliRunner().invoke(cli.cli, ["invoices", "send-ksef", "inv-1", "--all"])
    assert json.loads(send.calls.last.request.content) == ["inv-1"]


@pytest.mark.parametrize(
    "trace",
    [
        {"issuedInvoice": {"sentToKsef": {"dateSend": "2026-07-31"}}},
        {"issuedInvoice": {"sentToKsef": {"ksefReferenceNumber": "REF"}}},
        {"sentToKsef": {"ksefReferenceNumber": "REF"}},
        {"sentToKsef": {"dateSend": "2026-07-31"}},
        {"ksef": {"referenceNumber": "REF"}},
        {"ksef": {"dateSend": "2026-07-31"}},
        {"sentToKsef": {"type": "N/A"}, "issuedInvoice": {"sentToKsef": {"dateSend": "2026-07-31"}}},
        {"sentToKsef": {"type": "N/A", "ksefReferenceNumber": "REF"}},
        {"ksef": {"status": "N/A", "referenceNumber": "REF"}},
        {"dateSentToKsef": "2026-07-31"},
    ],
)
def test_send_all_skips_invoice_with_any_trace_of_sending(api, trace):
    _serve_invoices(api, [_sales("sent", **trace), _sales("unsent")])
    send = api.post(KSEF_URL).mock(return_value=httpx.Response(200))
    CliRunner().invoke(cli.cli, ["invoices", "send-ksef", "--all"])
    assert json.loads(send.calls.last.request.content) == ["unsent"]


@pytest.mark.parametrize("place", [{}, {"sentToKsef": {"type": "N/A"}}, {"ksef": {"status": "N/A"}}, {"ksef": None}])
def test_send_all_sends_invoice_without_any_trace(api, place):
    _serve_invoices(api, [_sales("inv-1", **place)])
    send = api.post(KSEF_URL).mock(return_value=httpx.Response(200))
    CliRunner().invoke(cli.cli, ["invoices", "send-ksef", "--all"])
    assert json.loads(send.calls.last.request.content) == ["inv-1"]


@pytest.mark.parametrize(
    ("extra", "reason"),
    [
        ({"data": {"accounting": {"sales": {"value": "false"}}}}, "not a sales invoice"),
        ({"data": {"accounting": {"sales": "false"}}}, "not a sales invoice"),
        ({"data": {"accounting": {}}}, "no sales/purchase flag"),
        ({"data": {}}, "no sales/purchase flag"),
        ({"dateAuthenticated": None}, "not confirmed"),
        ({"dateDeleted": "2026-08-02T00:00:00"}, "deleted"),
        ({"annotations": {}}, "no accounting month"),
        ({"annotations": {"accountingMonth": "2026-09"}}, "2026-09 outside 2026-10..2026-12"),
        ({"annotations": {"accountingMonth": "2027-01"}}, "2027-01 outside 2026-10..2026-12"),
    ],
)
def test_send_all_checks_invoices_itself(api, monkeypatch, extra, reason):
    # The API ignores filters it doesn't recognize, so it may return anything.
    _freeze(monkeypatch, 2026, 12)
    good = {"annotations": {"accountingMonth": "2026-10"}}
    _serve_invoices(api, [_sales("bad", **{**good, **extra}), _sales("good", **good)])
    send = api.post(KSEF_URL).mock(return_value=httpx.Response(200))

    result = CliRunner().invoke(cli.cli, ["invoices", "send-ksef", "--all"])

    assert json.loads(send.calls.last.request.content) == ["good"]
    assert "Not sending bad" in result.output
    assert reason in result.output


def test_send_all_asks_only_for_months_up_to_the_current_one(api, monkeypatch):
    _freeze(monkeypatch, 2026, 2)
    fetch = _serve_invoices(api, [])
    CliRunner().invoke(cli.cli, ["invoices", "send-ksef", "--all"])
    assert "annotations.accountingMonth<=2026-02" in json.loads(fetch.calls.last.request.content)["filter"]


@pytest.mark.parametrize("wrap", [lambda flag: flag, lambda flag: {"value": flag}])
@pytest.mark.parametrize(("flag", "expected"), [(True, True), ("true", True), (False, False), ("false", False)])
def test_sales_flag_formats(wrap, flag, expected):
    assert Invoice.from_dict({"data": {"accounting": {"sales": wrap(flag)}}}).is_sales is expected


def test_issued_invoice_ksef_reference_is_used():
    inv = Invoice.from_dict({"id": "1", "issuedInvoice": {"sentToKsef": {"ksefReferenceNumber": "REF-1"}}})
    assert (inv.ksef_status, inv.ksef_reference) == ("SENT", "REF-1")


def test_live_sending_status_wins_over_issue_date():
    data = {"id": "1", "ksef": {"sendingStatus": "ERROR"}, "issuedInvoice": {"sentToKsef": {"dateSend": "2026-07-31"}}}
    assert Invoice.from_dict(data).ksef_status == "ERROR"


def test_dry_run_sends_nothing(api):
    _serve_invoices(api, [_sales("inv-1")])
    send = api.post(KSEF_URL).mock(return_value=httpx.Response(200))
    result = CliRunner().invoke(cli.cli, ["invoices", "send-ksef", "--all", "--dry-run"])
    assert result.exit_code == 0
    assert "would be sent to KSeF: inv-1" in result.output
    assert not send.called


def test_list_unsent_finds_old_unsent_invoice(api):
    items = [{"id": f"sent-{i}", "sentToKsef": {"type": "SENT"}} for i in range(60)] + [{"id": "old-unsent"}]
    _serve_invoices(api, items)
    result = CliRunner().invoke(cli.cli, ["invoices", "list", "--unsent"])
    assert "old-unsent" in result.output


@pytest.mark.parametrize(
    ("reply", "uncertain"),
    [
        ({"side_effect": httpx.ReadTimeout("timed out")}, True),
        ({"side_effect": httpx.RemoteProtocolError("disconnected")}, True),
        ({"return_value": httpx.Response(500)}, True),
        ({"return_value": httpx.Response(503)}, True),
        ({"side_effect": httpx.ConnectError("refused")}, False),
        ({"return_value": httpx.Response(400)}, False),
    ],
)
def test_lost_answer_after_sending_is_uncertain(api, reply, uncertain):
    api.post(KSEF_URL).mock(**reply)
    api.post(f"{API}/operational-invoices/inv-1/send-to-buyer?context=InvoicesList").mock(**reply)
    client = ScanyeClient(token="test-token")
    for send in (lambda: client.send_to_ksef(["inv-1"]), lambda: client.send_to_buyer("inv-1", "buyer@example.com")):
        with pytest.raises(ScanyeRequestError) as exc_info:
            send()
        assert isinstance(exc_info.value, ScanyeUncertainResultError) is uncertain


def test_debug_log_has_no_credentials(api, caplog):
    api.post(f"{API}/auth/log-in").mock(return_value=httpx.Response(200, json={"apiKey": "s3cret-key"}))
    caplog.set_level(logging.DEBUG)
    client = ScanyeClient(debug=True)
    client.login("user@example.com", "hunter2")
    client.get_info()
    assert "user@example.com" in caplog.text
    assert "hunter2" not in caplog.text
    assert "s3cret-key" not in caplog.text


def test_debug_logging_does_not_fail_a_completed_send(api):
    api.post(KSEF_URL).mock(return_value=httpx.Response(200, headers={"content-type": "application/json"}))
    assert ScanyeClient(token="test-token", debug=True).send_to_ksef(["inv-1"]) is True


def test_debug_does_not_enable_raw_header_logging():
    ScanyeClient(debug=True)
    assert not logging.getLogger("httpcore.http11").isEnabledFor(logging.DEBUG)


def test_overrides_follow_the_unpruned_paths(api):
    data = {
        "dates": {"issue": {"value": None}},
        "amountsPerRate": [{"gross": {"value": None}}, {"gross": {"value": "20.00"}}, {"gross": {"value": "30.00"}}],
    }
    api.get(f"{API}/invoices/inv-1").mock(return_value=httpx.Response(200, json={"id": "inv-1"}))
    api.get(f"{API}/invoices/inv-1/data").mock(return_value=httpx.Response(200, json=data))
    confirm = api.post(f"{API}/invoices/inv-1/confirm").mock(return_value=httpx.Response(200))

    overrides = {("dates", "issue"): "01.09.2026", ("amountsPerRate", 1, "gross"): "21.00"}
    ScanyeClient(token="test-token").confirm_invoice("inv-1", field_overrides=overrides)

    assert json.loads(confirm.calls.last.request.content)["data"] == {
        "dates": {"issue": {"value": "01.09.2026"}},
        "amountsPerRate": [{"gross": {"value": "21.00"}}, {"gross": {"value": "30.00"}}],
    }


def test_unrecognized_amount_is_not_copied_as_text_none(monkeypatch):
    data = {
        "amounts": {"gross": {"value": None}, "due": {"value": "123.00"}},
        "amountsPerRate": [{"gross": {"value": "123.00"}}],
    }
    monkeypatch.setattr("builtins.input", lambda prompt: "")
    overrides = {}
    cli._edit_invoice_fields(data, is_sales=False, overrides=overrides)
    assert overrides == {}


def test_download_ksef_batch_stops_on_errors_other_than_missing_xml(api, tmp_path):
    api.get(f"{API}/invoices/a/ksef-xml").mock(return_value=httpx.Response(503))
    api.get(f"{API}/invoices/b/ksef-xml").mock(return_value=httpx.Response(200, content=b"<x/>"))
    result = CliRunner().invoke(cli.cli, ["invoices", "download-ksef", "a", "b", "-o", str(tmp_path / "out")])
    assert result.exit_code == 1


def test_download_warns_when_limit_is_reached(api, tmp_path):
    _serve_invoices(api, [{"id": "a"}, {"id": "b"}])
    api.get(url__regex=r".*/ksef-xml").mock(return_value=httpx.Response(200, content=b"<x/>"))
    args = ["invoices", "download-ksef", "--month", "2026-07", "-o", str(tmp_path / "out"), "--limit"]
    assert "reached --limit 1" in CliRunner().invoke(cli.cli, [*args, "1"]).output
    assert "reached --limit" not in CliRunner().invoke(cli.cli, [*args, "5"]).output

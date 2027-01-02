import io
import json
import stat
import zipfile
from datetime import datetime

import httpx
import pytest
import respx
from click.testing import CliRunner

from scanye import cli
from scanye.models import Invoice


def test_bare_groups_print_help_and_exit_zero():
    # cli/invoices are declared with invoke_without_command=True precisely so that running
    # them with no subcommand prints help and exits 0 (matching the old argparse behavior),
    # rather than click's default of a usage error (exit code 2).
    runner = CliRunner()
    for args in ([], ["invoices"]):
        result = runner.invoke(cli.cli, args)
        assert result.exit_code == 0
        assert "Usage:" in result.output


def test_invoices_list_option_wiring_reaches_handler(monkeypatch):
    # Exercises the click parsing layer itself (option names, --month multiple=True,
    # the --type/--filter renaming to invoice_type/raw_filter) rather than handle_invoices_list,
    # which is already covered directly by the tests below.
    captured = {}
    monkeypatch.setattr(cli, "handle_invoices_list", lambda **kwargs: captured.update(kwargs))

    result = CliRunner().invoke(
        cli.cli,
        ["invoices", "list", "--type", "purchase", "--month", "2026-01", "--month", "2026-02", "-v"],
    )

    assert result.exit_code == 0
    assert captured == {
        "invoice_type": "purchase",
        "limit": None,
        "unsent": False,
        "month": ["2026-01", "2026-02"],
        "raw_filter": None,
        "verbose": True,
        "debug": False,
        "pending": False,
    }


def _make_invoice(invoice_no: str, issue_date: str) -> Invoice:
    return Invoice.from_dict(
        {
            "id": invoice_no,
            "data": {
                "invoiceNo": {"value": invoice_no},
                "accounting": {"sales": {"value": "true"}},
                "payer": {"name": {"value": "Test"}},
                "dates": {"issue": {"value": issue_date}},
            },
        }
    )


def test_invoice_sort_key_orders_by_date_then_numeric_invoice_number():
    # Invoice numbers with the same date must sort numerically ("10" after "2"),
    # not lexicographically, and dates take priority over invoice numbers.
    invoices = [
        _make_invoice("FV/26/09/1", "01.09.2026"),
        _make_invoice("FV/26/09/10", "01.09.2026"),
        _make_invoice("FV/26/09/2", "01.09.2026"),
        _make_invoice("FV/26/08/9", "31.08.2026"),
    ]

    invoices.sort(key=cli._invoice_sort_key, reverse=True)

    assert [inv.invoice_no for inv in invoices] == [
        "FV/26/09/10",
        "FV/26/09/2",
        "FV/26/09/1",
        "FV/26/08/9",
    ]


def test_trim_to_full_days_returns_all_when_under_limit():
    invoices = [_make_invoice("FV/1", "02.09.2026"), _make_invoice("FV/2", "01.09.2026")]

    assert cli._trim_to_full_days(invoices, 5) == invoices


def test_trim_to_full_days_keeps_limit_when_boundary_is_a_full_day():
    invoices = [
        _make_invoice("FV/1", "02.09.2026"),
        _make_invoice("FV/2", "01.09.2026"),
        _make_invoice("FV/3", "31.08.2026"),
    ]

    assert [inv.invoice_no for inv in cli._trim_to_full_days(invoices, 2)] == ["FV/1", "FV/2"]


def test_trim_to_full_days_drops_partial_day_at_the_boundary():
    invoices = [
        _make_invoice("FV/1", "02.09.2026"),
        _make_invoice("FV/2", "01.09.2026"),
        _make_invoice("FV/3", "01.09.2026"),
        _make_invoice("FV/4", "31.08.2026"),
    ]

    # limit=2 would otherwise cut FV/2 and FV/3 (both 01.09.2026) in half -- drop the whole day.
    assert [inv.invoice_no for inv in cli._trim_to_full_days(invoices, 2)] == ["FV/1"]


def test_trim_to_full_days_falls_back_to_raw_slice_if_trimming_empties_it():
    invoices = [
        _make_invoice("FV/1", "01.09.2026"),
        _make_invoice("FV/2", "01.09.2026"),
        _make_invoice("FV/3", "01.09.2026"),
    ]

    # Every fetched invoice shares the boundary date -- trimming it away would leave nothing,
    # so fall back to the plain slice rather than showing an empty list.
    assert [inv.invoice_no for inv in cli._trim_to_full_days(invoices, 2)] == ["FV/1", "FV/2"]


def test_save_config_sets_restrictive_permissions(tmp_path, monkeypatch):
    config_dir = tmp_path / "scanye"
    monkeypatch.setattr(cli, "CONFIG_DIR", config_dir)
    monkeypatch.setattr(cli, "CONFIG_FILE", config_dir / "config.json")

    cli.save_config({"token": "abc"})

    dir_mode = stat.S_IMODE(config_dir.stat().st_mode)
    file_mode = stat.S_IMODE((config_dir / "config.json").stat().st_mode)
    assert dir_mode == 0o700
    assert file_mode == 0o600
    assert cli.load_config() == {"token": "abc"}


def test_handle_login_saves_password_when_confirmed(tmp_path, monkeypatch, capsys):
    config_dir = tmp_path / "scanye"
    monkeypatch.setattr(cli, "CONFIG_DIR", config_dir)
    monkeypatch.setattr(cli, "CONFIG_FILE", config_dir / "config.json")
    monkeypatch.setattr(cli, "getpass", lambda prompt: "secret-password")
    monkeypatch.setattr("builtins.input", lambda prompt: "y")

    with respx.mock:
        respx.post("https://api.scanye.pl/auth/log-in").mock(
            return_value=httpx.Response(200, json={"apiKey": "fresh-token"})
        )
        cli.handle_login(email="test@example.com", debug=False)

    config = cli.load_config()
    assert config == {"token": "fresh-token", "email": "test@example.com", "password": "secret-password"}


def test_handle_login_skips_password_when_declined(tmp_path, monkeypatch):
    config_dir = tmp_path / "scanye"
    monkeypatch.setattr(cli, "CONFIG_DIR", config_dir)
    monkeypatch.setattr(cli, "CONFIG_FILE", config_dir / "config.json")
    monkeypatch.setattr(cli, "getpass", lambda prompt: "secret-password")
    monkeypatch.setattr("builtins.input", lambda prompt: "n")

    with respx.mock:
        respx.post("https://api.scanye.pl/auth/log-in").mock(
            return_value=httpx.Response(200, json={"apiKey": "fresh-token"})
        )
        cli.handle_login(email="test@example.com", debug=False)

    config = cli.load_config()
    assert config == {"token": "fresh-token", "email": "test@example.com"}


def test_persist_token_saves_only_on_change(tmp_path, monkeypatch):
    config_dir = tmp_path / "scanye"
    monkeypatch.setattr(cli, "CONFIG_DIR", config_dir)
    monkeypatch.setattr(cli, "CONFIG_FILE", config_dir / "config.json")

    config = {"token": "old-token", "email": "test@example.com", "password": "pw"}
    client = cli.build_client(config, debug=False)

    client.token = "old-token"
    cli.persist_token(config, client)
    assert not (config_dir / "config.json").exists()

    client.token = "new-token"
    cli.persist_token(config, client)
    assert cli.load_config()["token"] == "new-token"


def test_handle_invoices_send_email_success(tmp_path, monkeypatch, capsys):
    config_dir = tmp_path / "scanye"
    monkeypatch.setattr(cli, "CONFIG_DIR", config_dir)
    monkeypatch.setattr(cli, "CONFIG_FILE", config_dir / "config.json")
    cli.save_config({"token": "test-token"})

    with respx.mock:
        route = respx.post(
            "https://api.scanye.pl/operational-invoices/invoice-1/send-to-buyer?context=InvoicesList"
        ).mock(return_value=httpx.Response(200, json={}))

        cli.handle_invoices_send_email(invoice_id="invoice-1", to="buyer@example.com", no_save_email=False, debug=False)

    assert route.called
    assert "Successfully sent invoice invoice-1 to buyer@example.com" in capsys.readouterr().out


def _list_kwargs(type_="sales", limit=None, unsent=False, month=None, filter_=None, verbose=False):
    return {
        "invoice_type": type_,
        "limit": limit,
        "unsent": unsent,
        "month": month,
        "raw_filter": filter_,
        "verbose": verbose,
        "debug": False,
    }


def test_handle_invoices_list_defaults_to_current_month(tmp_path, monkeypatch):
    config_dir = tmp_path / "scanye"
    monkeypatch.setattr(cli, "CONFIG_DIR", config_dir)
    monkeypatch.setattr(cli, "CONFIG_FILE", config_dir / "config.json")
    cli.save_config({"token": "test-token"})

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 9, 15)

    monkeypatch.setattr(cli, "datetime", FixedDatetime)

    with respx.mock:
        respx.get("https://api.scanye.pl/auth/info").mock(
            return_value=httpx.Response(200, json={"clientId": "test-client-id"})
        )
        route = respx.post("https://api.scanye.pl/invoices/fetch").mock(return_value=httpx.Response(200, json=[]))

        cli.handle_invoices_list(**_list_kwargs())

    body = json.loads(route.calls.last.request.content)
    assert "annotations.accountingMonth>=2026-09" in body["filter"]
    assert "annotations.accountingMonth<=2026-09" in body["filter"]


def test_handle_invoices_list_no_limit_shows_everything_fetched(tmp_path, monkeypatch, capsys):
    config_dir = tmp_path / "scanye"
    monkeypatch.setattr(cli, "CONFIG_DIR", config_dir)
    monkeypatch.setattr(cli, "CONFIG_FILE", config_dir / "config.json")
    cli.save_config({"token": "test-token"})

    mock_data = [
        {
            "id": f"inv-{i}",
            "data": {
                "invoiceNo": {"value": f"FV/{i}"},
                "accounting": {"sales": {"value": "true"}},
                "payer": {"name": {"value": "Test"}},
                "dates": {"issue": {"value": "01.09.2026"}},
            },
        }
        for i in range(15)
    ]

    with respx.mock:
        respx.get("https://api.scanye.pl/auth/info").mock(
            return_value=httpx.Response(200, json={"clientId": "test-client-id"})
        )
        respx.post("https://api.scanye.pl/invoices/fetch").mock(return_value=httpx.Response(200, json=mock_data))

        cli.handle_invoices_list(**_list_kwargs())

    out = capsys.readouterr().out
    for i in range(15):
        assert f"FV/{i}" in out


def test_handle_invoices_show_prints_details_and_history(tmp_path, monkeypatch, capsys):
    config_dir = tmp_path / "scanye"
    monkeypatch.setattr(cli, "CONFIG_DIR", config_dir)
    monkeypatch.setattr(cli, "CONFIG_FILE", config_dir / "config.json")
    cli.save_config({"token": "test-token"})

    with respx.mock:
        respx.get("https://api.scanye.pl/invoices/invoice-1").mock(
            return_value=httpx.Response(
                200,
                json={
                    "id": "invoice-1",
                    "dateCreated": "2026-07-31T19:15:41.906358",
                    "data": {
                        "invoiceNo": {"value": "FV/2026/01"},
                        "accounting": {"sales": {"value": "true"}},
                        "payer": {"name": {"value": "Test Buyer"}},
                    },
                },
            )
        )

        cli.handle_invoices_show(invoice_id="invoice-1", debug=False)

    out = capsys.readouterr().out
    assert "FV/2026/01" in out
    assert "Test Buyer" in out
    assert "Utworzono" in out


def test_handle_invoices_show_not_found(tmp_path, monkeypatch, capsys):
    config_dir = tmp_path / "scanye"
    monkeypatch.setattr(cli, "CONFIG_DIR", config_dir)
    monkeypatch.setattr(cli, "CONFIG_FILE", config_dir / "config.json")
    cli.save_config({"token": "test-token"})

    with respx.mock:
        respx.get("https://api.scanye.pl/invoices/missing-id").mock(
            return_value=httpx.Response(404, json={"message": "Invoice 'missing-id' not found"})
        )

        with pytest.raises(SystemExit):
            cli.handle_invoices_show(invoice_id="missing-id", debug=False)

    assert "not found" in capsys.readouterr().err


def _download_kwargs(tmp_path, invoice_ids=None, month=None, output=None):
    return {
        "invoice_ids": invoice_ids or [],
        "month": month,
        "raw_filter": None,
        "invoice_type": "sales",
        "limit": 100,
        "output": output or str(tmp_path / "out"),
        "debug": False,
    }


def test_handle_invoices_download_specific_id_saves_pdf(tmp_path, monkeypatch):
    config_dir = tmp_path / "scanye"
    monkeypatch.setattr(cli, "CONFIG_DIR", config_dir)
    monkeypatch.setattr(cli, "CONFIG_FILE", config_dir / "config.json")
    cli.save_config({"token": "test-token"})

    with respx.mock:
        respx.post("https://api.scanye.pl/printouts").mock(return_value=httpx.Response(202, json="printout-id"))
        respx.get("https://api.scanye.pl/printouts/printout-id").mock(
            return_value=httpx.Response(200, json={"id": "printout-id", "status": "Finished", "fileType": "Pdf"})
        )
        respx.get("https://api.scanye.pl/printouts/printout-id/data").mock(
            return_value=httpx.Response(
                200,
                content=b"%PDF-1.4 fake content",
                headers={
                    "content-type": "application/pdf",
                    "content-disposition": 'attachment; filename="invoice_123.pdf"',
                },
            )
        )

        kwargs = _download_kwargs(tmp_path, invoice_ids=["invoice-1"])
        cli.handle_invoices_download(**kwargs)

    saved = tmp_path / "out" / "invoice_123.pdf"
    assert saved.read_bytes() == b"%PDF-1.4 fake content"


def test_handle_invoices_download_by_month_extracts_zip(tmp_path, monkeypatch):
    config_dir = tmp_path / "scanye"
    monkeypatch.setattr(cli, "CONFIG_DIR", config_dir)
    monkeypatch.setattr(cli, "CONFIG_FILE", config_dir / "config.json")
    cli.save_config({"token": "test-token"})

    zip_buffer = io.BytesIO()
    with zipfile.ZipFile(zip_buffer, "w") as zf:
        zf.writestr("invoice_1.pdf", b"pdf-1")
        zf.writestr("invoice_2.pdf", b"pdf-2")

    mock_invoices = [
        {"id": "invoice-1", "data": {"invoiceNo": {"value": "INV-1"}}},
        {"id": "invoice-2", "data": {"invoiceNo": {"value": "INV-2"}}},
    ]

    with respx.mock:
        respx.get("https://api.scanye.pl/auth/info").mock(
            return_value=httpx.Response(200, json={"clientId": "test-client-id"})
        )
        respx.post("https://api.scanye.pl/invoices/fetch").mock(return_value=httpx.Response(200, json=mock_invoices))
        respx.post("https://api.scanye.pl/printouts").mock(return_value=httpx.Response(202, json="printout-id"))
        respx.get("https://api.scanye.pl/printouts/printout-id").mock(
            return_value=httpx.Response(200, json={"id": "printout-id", "status": "Finished", "fileType": "Zip"})
        )
        respx.get("https://api.scanye.pl/printouts/printout-id/data").mock(
            return_value=httpx.Response(
                200,
                content=zip_buffer.getvalue(),
                headers={
                    "content-type": "application/zip",
                    "content-disposition": 'attachment; filename="Dokumenty.zip"',
                },
            )
        )

        kwargs = _download_kwargs(tmp_path, month=["2026-07"])
        cli.handle_invoices_download(**kwargs)

    assert (tmp_path / "out" / "invoice_1.pdf").read_bytes() == b"pdf-1"
    assert (tmp_path / "out" / "invoice_2.pdf").read_bytes() == b"pdf-2"


def test_handle_invoices_download_rejects_ids_with_month(tmp_path, monkeypatch):
    config_dir = tmp_path / "scanye"
    monkeypatch.setattr(cli, "CONFIG_DIR", config_dir)
    monkeypatch.setattr(cli, "CONFIG_FILE", config_dir / "config.json")
    cli.save_config({"token": "test-token"})

    kwargs = _download_kwargs(tmp_path, invoice_ids=["invoice-1"], month=["2026-07"])
    with pytest.raises(SystemExit):
        cli.handle_invoices_download(**kwargs)


def _binders_response(pending_ids, non_invoice_ids=()):
    return {
        "items": [
            {
                "artifacts": [{"id": pid, "artifactType": "Invoice", "dateAuthenticated": None} for pid in pending_ids]
                + [{"id": nid, "artifactType": "Document", "dateAuthenticated": None} for nid in non_invoice_ids]
                + [{"id": "already-confirmed", "artifactType": "Invoice", "dateAuthenticated": "2026-08-01T00:00:00"}],
            }
        ]
    }


def _invoice_payload(invoice_id, is_sales=False):
    return {
        "id": invoice_id,
        "data": {
            "invoiceNo": {"value": f"FV/{invoice_id}"},
            "accounting": {"sales": {"value": "true" if is_sales else "false"}},
            "payee": {"name": {"value": "Seller Sp. z o.o."}},
            "dates": {"issue": {"value": "05.08.2026"}},
            "amounts": {"gross": {"value": "100.00"}},
            "currency": {"value": "PLN"},
        },
        "annotations": {"accountingMonth": "2026-08"},
        "linkedArtifacts": [],
    }


def test_handle_invoices_confirm_enter_confirms_invoice(tmp_path, monkeypatch, capsys):
    config_dir = tmp_path / "scanye"
    monkeypatch.setattr(cli, "CONFIG_DIR", config_dir)
    monkeypatch.setattr(cli, "CONFIG_FILE", config_dir / "config.json")
    cli.save_config({"token": "test-token"})
    monkeypatch.setattr("builtins.input", lambda prompt: "")

    with respx.mock:
        respx.post("https://api.scanye.pl/binders/entrepreneur/fetch").mock(
            return_value=httpx.Response(200, json=_binders_response(pending_ids=["pending-1"]))
        )
        respx.get("https://api.scanye.pl/invoices/pending-1").mock(
            return_value=httpx.Response(200, json=_invoice_payload("pending-1"))
        )
        respx.get("https://api.scanye.pl/invoices/pending-1/data").mock(
            return_value=httpx.Response(200, json={"invoiceNo": {"value": "FV/pending-1"}})
        )
        confirm_route = respx.post("https://api.scanye.pl/invoices/pending-1/confirm").mock(
            return_value=httpx.Response(200, json={})
        )

        cli.handle_invoices_confirm(month="2026-08", invoice_type="all", dry_run=False, list_only=False, debug=False)

    assert confirm_route.called
    out = capsys.readouterr().out
    assert "FV/pending-1" in out
    assert "ID: pending-1" in out
    assert "1 confirmed, 0 skipped." in out


def test_handle_invoices_confirm_view_opens_document_then_reprompts(tmp_path, monkeypatch, capsys):
    config_dir = tmp_path / "scanye"
    monkeypatch.setattr(cli, "CONFIG_DIR", config_dir)
    monkeypatch.setattr(cli, "CONFIG_FILE", config_dir / "config.json")
    cli.save_config({"token": "test-token"})

    answers = iter(["v", ""])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))

    opened_paths = []
    monkeypatch.setattr(cli, "_open_file", lambda path: opened_paths.append(path))

    with respx.mock:
        respx.post("https://api.scanye.pl/binders/entrepreneur/fetch").mock(
            return_value=httpx.Response(200, json=_binders_response(pending_ids=["pending-1"]))
        )
        payload = _invoice_payload("pending-1")
        payload["numPages"] = 1
        respx.get("https://api.scanye.pl/invoices/pending-1").mock(return_value=httpx.Response(200, json=payload))
        respx.get("https://api.scanye.pl/invoices/pending-1/pages/1").mock(
            return_value=httpx.Response(200, content=b"jpeg-bytes", headers={"content-type": "image/jpeg"})
        )
        respx.get("https://api.scanye.pl/invoices/pending-1/data").mock(
            return_value=httpx.Response(200, json={"invoiceNo": {"value": "FV/pending-1"}})
        )
        confirm_route = respx.post("https://api.scanye.pl/invoices/pending-1/confirm").mock(
            return_value=httpx.Response(200, json={})
        )

        cli.handle_invoices_confirm(month="2026-08", invoice_type="all", dry_run=False, list_only=False, debug=False)

    assert confirm_route.called
    assert len(opened_paths) == 1
    assert opened_paths[0].read_bytes() == b"jpeg-bytes"


def test_handle_invoices_confirm_edit_overrides_a_field(tmp_path, monkeypatch):
    config_dir = tmp_path / "scanye"
    monkeypatch.setattr(cli, "CONFIG_DIR", config_dir)
    monkeypatch.setattr(cli, "CONFIG_FILE", config_dir / "config.json")
    cli.save_config({"token": "test-token"})

    # "e" enters edit mode; "FV/CORRECTED" overrides invoiceNo; "" keeps payee.name unchanged;
    # the walkthrough then ends and "" on the main prompt confirms.
    answers = iter(["e", "FV/CORRECTED", "", ""])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))

    with respx.mock:
        respx.post("https://api.scanye.pl/binders/entrepreneur/fetch").mock(
            return_value=httpx.Response(200, json=_binders_response(pending_ids=["pending-1"]))
        )
        respx.get("https://api.scanye.pl/invoices/pending-1").mock(
            return_value=httpx.Response(200, json=_invoice_payload("pending-1"))
        )
        respx.get("https://api.scanye.pl/invoices/pending-1/data").mock(
            return_value=httpx.Response(
                200,
                json={
                    "invoiceNo": {"value": "WRONG-NO"},
                    "payee": {"name": {"value": "Seller Sp. z o.o."}},
                },
            )
        )
        confirm_route = respx.post("https://api.scanye.pl/invoices/pending-1/confirm").mock(
            return_value=httpx.Response(200, json={})
        )

        cli.handle_invoices_confirm(month="2026-08", invoice_type="all", dry_run=False, list_only=False, debug=False)

    body = json.loads(confirm_route.calls.last.request.content)
    assert body["data"]["invoiceNo"]["value"] == "FV/CORRECTED"
    assert body["data"]["payee"]["name"]["value"] == "Seller Sp. z o.o."


def test_handle_invoices_confirm_edit_amounts_suggests_vat_due_and_per_rate(tmp_path, monkeypatch):
    config_dir = tmp_path / "scanye"
    monkeypatch.setattr(cli, "CONFIG_DIR", config_dir)
    monkeypatch.setattr(cli, "CONFIG_FILE", config_dir / "config.json")
    cli.save_config({"token": "test-token"})

    # "e" enters edit mode; typing gross and net, then "" (Enter) for every other amount field
    # accepts the auto-computed vat/due and the single-rate amountsPerRate suggestions.
    answers = iter(["e", "110.29", "89.67", "", "", "", "", "", ""])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))

    with respx.mock:
        respx.post("https://api.scanye.pl/binders/entrepreneur/fetch").mock(
            return_value=httpx.Response(200, json=_binders_response(pending_ids=["pending-1"]))
        )
        respx.get("https://api.scanye.pl/invoices/pending-1").mock(
            return_value=httpx.Response(200, json=_invoice_payload("pending-1"))
        )
        respx.get("https://api.scanye.pl/invoices/pending-1/data").mock(
            return_value=httpx.Response(
                200,
                json={
                    "amounts": {
                        "gross": {"value": "23.00"},
                        "net": {"value": "23.00"},
                        "vat": {"value": "0.00"},
                        "due": {"value": "23.00"},
                    },
                    "amountsPerRate": [
                        {
                            "gross": {"value": "23.00"},
                            "net": {"value": "23.00"},
                            "vat": {"value": "0.00"},
                        }
                    ],
                },
            )
        )
        confirm_route = respx.post("https://api.scanye.pl/invoices/pending-1/confirm").mock(
            return_value=httpx.Response(200, json={})
        )

        cli.handle_invoices_confirm(month="2026-08", invoice_type="all", dry_run=False, list_only=False, debug=False)

    body = json.loads(confirm_route.calls.last.request.content)
    amounts = body["data"]["amounts"]
    assert amounts["gross"]["value"] == "110.29"
    assert amounts["net"]["value"] == "89.67"
    assert amounts["vat"]["value"] == "20.62"
    assert amounts["due"]["value"] == "110.29"
    per_rate = body["data"]["amountsPerRate"][0]
    assert per_rate["gross"]["value"] == "110.29"
    assert per_rate["net"]["value"] == "89.67"
    assert per_rate["vat"]["value"] == "20.62"


def test_handle_invoices_confirm_list_only_does_not_prompt_or_confirm(tmp_path, monkeypatch, capsys):
    config_dir = tmp_path / "scanye"
    monkeypatch.setattr(cli, "CONFIG_DIR", config_dir)
    monkeypatch.setattr(cli, "CONFIG_FILE", config_dir / "config.json")
    cli.save_config({"token": "test-token"})

    def _no_input(prompt):
        raise AssertionError("--list must not prompt")

    monkeypatch.setattr("builtins.input", _no_input)

    with respx.mock:
        respx.post("https://api.scanye.pl/binders/entrepreneur/fetch").mock(
            return_value=httpx.Response(200, json=_binders_response(pending_ids=["pending-1"]))
        )
        respx.get("https://api.scanye.pl/invoices/pending-1").mock(
            return_value=httpx.Response(200, json=_invoice_payload("pending-1"))
        )
        confirm_route = respx.post("https://api.scanye.pl/invoices/pending-1/confirm")
        confirm_route.mock(return_value=httpx.Response(200, json={}))

        cli.handle_invoices_confirm(month="2026-08", invoice_type="all", dry_run=False, list_only=True, debug=False)

    assert not confirm_route.called
    out = capsys.readouterr().out
    assert "pending-1" in out
    assert "FV/pending-1" in out


def test_handle_invoices_confirm_skip_and_quit(tmp_path, monkeypatch):
    config_dir = tmp_path / "scanye"
    monkeypatch.setattr(cli, "CONFIG_DIR", config_dir)
    monkeypatch.setattr(cli, "CONFIG_FILE", config_dir / "config.json")
    cli.save_config({"token": "test-token"})

    answers = iter(["s", "q"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))

    with respx.mock:
        respx.post("https://api.scanye.pl/binders/entrepreneur/fetch").mock(
            return_value=httpx.Response(200, json=_binders_response(pending_ids=["pending-1", "pending-2"]))
        )
        respx.get("https://api.scanye.pl/invoices/pending-1").mock(
            return_value=httpx.Response(200, json=_invoice_payload("pending-1"))
        )
        respx.get("https://api.scanye.pl/invoices/pending-2").mock(
            return_value=httpx.Response(200, json=_invoice_payload("pending-2"))
        )
        confirm_route = respx.post("https://api.scanye.pl/invoices/pending-1/confirm")
        confirm_route.mock(return_value=httpx.Response(200, json={}))

        cli.handle_invoices_confirm(month="2026-08", invoice_type="all", dry_run=False, list_only=False, debug=False)

    assert not confirm_route.called


def test_handle_invoices_confirm_skips_non_invoice_documents(tmp_path, monkeypatch, capsys):
    config_dir = tmp_path / "scanye"
    monkeypatch.setattr(cli, "CONFIG_DIR", config_dir)
    monkeypatch.setattr(cli, "CONFIG_FILE", config_dir / "config.json")
    cli.save_config({"token": "test-token"})

    with respx.mock:
        respx.post("https://api.scanye.pl/binders/entrepreneur/fetch").mock(
            return_value=httpx.Response(200, json=_binders_response(pending_ids=[], non_invoice_ids=["doc-1"]))
        )

        cli.handle_invoices_confirm(month="2026-08", invoice_type="all", dry_run=False, list_only=False, debug=False)

    out = capsys.readouterr().out
    assert "No invoices pending confirmation" in out
    assert "1 non-invoice document(s)" in out


def test_handle_invoices_confirm_filters_by_type(tmp_path, monkeypatch):
    config_dir = tmp_path / "scanye"
    monkeypatch.setattr(cli, "CONFIG_DIR", config_dir)
    monkeypatch.setattr(cli, "CONFIG_FILE", config_dir / "config.json")
    cli.save_config({"token": "test-token"})
    monkeypatch.setattr("builtins.input", lambda prompt: "")

    with respx.mock:
        respx.post("https://api.scanye.pl/binders/entrepreneur/fetch").mock(
            return_value=httpx.Response(200, json=_binders_response(pending_ids=["pending-1"]))
        )
        respx.get("https://api.scanye.pl/invoices/pending-1").mock(
            return_value=httpx.Response(200, json=_invoice_payload("pending-1", is_sales=True))
        )
        confirm_route = respx.post("https://api.scanye.pl/invoices/pending-1/confirm").mock(
            return_value=httpx.Response(200, json={})
        )

        cli.handle_invoices_confirm(
            month="2026-08", invoice_type="purchase", dry_run=False, list_only=False, debug=False
        )

    assert not confirm_route.called


def test_handle_invoices_confirm_skips_deleted_artifacts(tmp_path, monkeypatch, capsys):
    config_dir = tmp_path / "scanye"
    monkeypatch.setattr(cli, "CONFIG_DIR", config_dir)
    monkeypatch.setattr(cli, "CONFIG_FILE", config_dir / "config.json")
    cli.save_config({"token": "test-token"})

    binders = {
        "items": [
            {
                "dateDeleted": None,
                "artifacts": [
                    {
                        "id": "trashed-1",
                        "artifactType": "Invoice",
                        "dateAuthenticated": None,
                        "dateDeleted": "2026-08-02T00:00:00",
                    }
                ],
            }
        ]
    }

    with respx.mock:
        respx.post("https://api.scanye.pl/binders/entrepreneur/fetch").mock(
            return_value=httpx.Response(200, json=binders)
        )

        cli.handle_invoices_confirm(month="2026-08", invoice_type="all", dry_run=False, list_only=False, debug=False)

    assert "No invoices pending confirmation" in capsys.readouterr().out


def test_handle_invoices_confirm_dry_run_does_not_call_api(tmp_path, monkeypatch):
    config_dir = tmp_path / "scanye"
    monkeypatch.setattr(cli, "CONFIG_DIR", config_dir)
    monkeypatch.setattr(cli, "CONFIG_FILE", config_dir / "config.json")
    cli.save_config({"token": "test-token"})
    monkeypatch.setattr("builtins.input", lambda prompt: "")

    with respx.mock:
        respx.post("https://api.scanye.pl/binders/entrepreneur/fetch").mock(
            return_value=httpx.Response(200, json=_binders_response(pending_ids=["pending-1"]))
        )
        respx.get("https://api.scanye.pl/invoices/pending-1").mock(
            return_value=httpx.Response(200, json=_invoice_payload("pending-1"))
        )
        confirm_route = respx.post("https://api.scanye.pl/invoices/pending-1/confirm")
        confirm_route.mock(return_value=httpx.Response(200, json={}))

        cli.handle_invoices_confirm(month="2026-08", invoice_type="all", dry_run=True, list_only=False, debug=False)

    assert not confirm_route.called


def _ksef_cli_config(tmp_path, monkeypatch):
    config_dir = tmp_path / "scanye"
    monkeypatch.setattr(cli, "CONFIG_DIR", config_dir)
    monkeypatch.setattr(cli, "CONFIG_FILE", config_dir / "config.json")
    cli.save_config({"token": "test-token"})


def _ksef_kwargs(invoice_ids, output=None):
    return {
        "invoice_ids": invoice_ids,
        "invoice_type": "purchase",
        "month": None,
        "raw_filter": None,
        "limit": 100,
        "output": output,
        "debug": False,
    }


def test_handle_invoices_download_ksef_single_id_writes_stdout(tmp_path, monkeypatch, capfd):
    _ksef_cli_config(tmp_path, monkeypatch)
    with respx.mock:
        respx.get("https://api.scanye.pl/invoices/invoice-1/ksef-xml").mock(
            return_value=httpx.Response(200, content=b"<Faktura/>", headers={"content-type": "application/xml"})
        )
        cli.handle_invoices_download_ksef(**_ksef_kwargs(["invoice-1"]))

    assert capfd.readouterr().out == "<Faktura/>"


def test_handle_invoices_download_ksef_multiple_without_output_exits(tmp_path, monkeypatch):
    _ksef_cli_config(tmp_path, monkeypatch)
    with pytest.raises(SystemExit):
        cli.handle_invoices_download_ksef(**_ksef_kwargs(["invoice-1", "invoice-2"]))


def test_handle_invoices_download_ksef_batch_skips_invoices_without_xml(tmp_path, monkeypatch):
    _ksef_cli_config(tmp_path, monkeypatch)
    out = tmp_path / "out"
    with respx.mock:
        respx.get("https://api.scanye.pl/invoices/invoice-1/ksef-xml").mock(
            return_value=httpx.Response(200, content=b"<Faktura/>")
        )
        respx.get("https://api.scanye.pl/invoices/invoice-2/ksef-xml").mock(return_value=httpx.Response(404))
        cli.handle_invoices_download_ksef(**_ksef_kwargs(["invoice-1", "invoice-2"], output=str(out)))

    assert (out / "invoice-1.xml").read_bytes() == b"<Faktura/>"
    assert not (out / "invoice-2.xml").exists()


def _inbox_response():
    def artifact(aid, auth=None, deleted=None, kind="Invoice"):
        return {"id": aid, "artifactType": kind, "dateAuthenticated": auth, "dateDeleted": deleted}

    return {
        "items": [
            {
                "name": "Invoice-ABC-0006.pdf",
                "dateCreated": "2026-11-11T21:48:29.468",
                "accountingMonths": ["2026-10"],
                "artifacts": [artifact("pending-1")],
            },
            {
                "name": "Receipt-1.pdf",
                "dateCreated": "2026-11-12T08:00:00",
                "accountingMonths": ["2026-10"],
                "artifacts": [artifact("pending-2")],
            },
            {"name": "done.pdf", "artifacts": [artifact("confirmed", auth="2026-11-01T00:00:00")]},
            {"name": "trash.pdf", "artifacts": [artifact("trashed", deleted="2026-11-02T00:00:00")]},
            {"name": "statement.pdf", "artifacts": [artifact("stmt", kind="Document")]},
        ]
    }


def _setup_cli_config(tmp_path, monkeypatch):
    config_dir = tmp_path / "scanye"
    monkeypatch.setattr(cli, "CONFIG_DIR", config_dir)
    monkeypatch.setattr(cli, "CONFIG_FILE", config_dir / "config.json")
    cli.save_config({"token": "test-token"})


def test_handle_invoices_list_pending_searches_whole_inbox(tmp_path, monkeypatch, capsys):
    _setup_cli_config(tmp_path, monkeypatch)

    with respx.mock:
        binders_route = respx.post("https://api.scanye.pl/binders/entrepreneur/fetch").mock(
            return_value=httpx.Response(200, json=_inbox_response())
        )
        respx.get("https://api.scanye.pl/invoices/pending-1").mock(
            return_value=httpx.Response(200, json=_invoice_payload("pending-1"))
        )
        respx.get("https://api.scanye.pl/invoices/pending-2").mock(
            return_value=httpx.Response(200, json=_invoice_payload("pending-2"))
        )

        cli.handle_invoices_list(
            invoice_type=None,
            limit=None,
            unsent=False,
            month=None,
            raw_filter=None,
            verbose=False,
            debug=False,
            pending=True,
        )

    assert json.loads(binders_route.calls.last.request.content)["filters"] == []
    out = capsys.readouterr().out
    assert "pending-1" in out and "Invoice-ABC-0006.pdf" in out
    assert "pending-2" in out and "Receipt-1.pdf" in out
    assert "2026-11-11" in out and "2026-10" in out
    assert "confirmed" not in out and "trashed" not in out
    assert "1 non-invoice document(s)" in out


def test_handle_invoices_list_pending_rejects_unsent(tmp_path, monkeypatch):
    _setup_cli_config(tmp_path, monkeypatch)
    with pytest.raises(SystemExit):
        cli.handle_invoices_list(
            invoice_type=None,
            limit=None,
            unsent=True,
            month=None,
            raw_filter=None,
            verbose=False,
            debug=False,
            pending=True,
        )


def test_handle_invoices_download_pending_saves_each_named_after_source_file(tmp_path, monkeypatch):
    _setup_cli_config(tmp_path, monkeypatch)

    with respx.mock:
        respx.post("https://api.scanye.pl/binders/entrepreneur/fetch").mock(
            return_value=httpx.Response(200, json=_inbox_response())
        )
        printout_route = respx.post("https://api.scanye.pl/printouts").mock(
            return_value=httpx.Response(202, json="printout-id")
        )
        respx.get("https://api.scanye.pl/printouts/printout-id").mock(
            return_value=httpx.Response(200, json={"status": "Finished"})
        )
        respx.get("https://api.scanye.pl/printouts/printout-id/data").mock(
            return_value=httpx.Response(
                200,
                content=b"%PDF-1.4 fake",
                headers={"content-type": "application/pdf", "content-disposition": 'attachment; filename="X.pdf"'},
            )
        )

        cli.handle_invoices_download(
            invoice_ids=[],
            invoice_type=None,
            month=None,
            raw_filter=None,
            limit=100,
            output=str(tmp_path / "out"),
            debug=False,
            pending=True,
        )

    assert printout_route.call_count == 2  # one printout per pending invoice, not a batched ZIP
    assert (tmp_path / "out" / "Invoice-ABC-0006.pdf").read_bytes() == b"%PDF-1.4 fake"
    assert (tmp_path / "out" / "Receipt-1.pdf").exists()


def test_handle_invoices_download_pending_rejects_ids(tmp_path, monkeypatch):
    _setup_cli_config(tmp_path, monkeypatch)
    with pytest.raises(SystemExit):
        cli.handle_invoices_download(
            invoice_ids=["x"],
            invoice_type=None,
            month=None,
            raw_filter=None,
            limit=100,
            output=str(tmp_path),
            debug=False,
            pending=True,
        )


@pytest.mark.parametrize("command", ["list", "download", "download-ksef"])
@pytest.mark.parametrize(
    "args, months",
    [
        (["--filter", "a.b=1"], []),
        (["--filter", "a.b=1", "--month", "2026-03"], ["2026-03", "2026-03"]),
        (["--filter", "a.b=1", "--month", "2026-03", "--month", "2026-01"], ["2026-01", "2026-03"]),
    ],
)
def test_month_and_filter_are_both_applied(tmp_path, monkeypatch, command, args, months):
    _ksef_cli_config(tmp_path, monkeypatch)
    with respx.mock:
        respx.get("https://api.scanye.pl/auth/info").mock(
            return_value=httpx.Response(200, json={"clientId": "test-client-id"})
        )
        route = respx.post("https://api.scanye.pl/invoices/fetch").mock(return_value=httpx.Response(200, json=[]))

        result = CliRunner().invoke(cli.cli, ["invoices", command, *args])

    assert result.exit_code == 0, result.output
    expected = "data.accounting.sales=true,dateAuthenticated?isNotNull,a.b=1"
    if months:
        expected += f",annotations.accountingMonth>={months[0]},annotations.accountingMonth<={months[1]}"
    assert json.loads(route.calls.last.request.content)["filter"] == expected

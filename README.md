# Scanye Python Library and CLI

A Python library and CLI tool for interacting with the Scanye API.

> **Unofficial project.** This library is not created, maintained, sponsored, or endorsed by Scanye. It's a community-built client for the unofficial Scanye API (`api.scanye.pl`), reverse-engineered from the Scanye web app's network traffic. Use at your own risk.

## Features
- Login and authentication
- List sales and purchase invoices
- Show a single invoice's details and history
- Filter invoices by KSeF status
- Send invoices to KSeF
- E-mail invoices to buyers
- Download invoices as PDF
- CLI for easy access

## Installation
```bash
pip install scanye-py
```

## CLI Usage
First, login to your account:
```bash
scanye login --email your@email.com
```

List your sales invoices:
```bash
scanye invoices list --type sales
```

List purchase invoices that are not yet sent to KSeF:
```bash
scanye invoices list --type purchase --unsent
```

Show a single invoice's details and history:
```bash
scanye invoices show <invoice-id>
```

Download all sales and purchase invoices from a given month as PDF (multiple invoices are downloaded as a single ZIP and extracted automatically):
```bash
scanye invoices download --type sales --month 2026-07 -o ./invoices/2026-07/sales
scanye invoices download --type purchase --month 2026-07 -o ./invoices/2026-07/purchase
```

`--filter` passes a raw API filter to `list`, `download` and `download-ksef`. Used together with `--month`, both apply; used alone, it is not limited to any month.

Download a single invoice by ID:
```bash
scanye invoices download <invoice-id> -o ./invoices
```

Send sales invoices to KSeF. `--all` finds unsent ones from the current and the two previous accounting months; check them with `--dry-run` first, because sending can't be undone. Only confirmed, not deleted sales invoices without any trace of an earlier KSeF submission are sent; an invoice that fails these checks, or lacks the data for them, is listed with the reason:

```bash
scanye invoices send-ksef --all --dry-run
scanye invoices send-ksef --all
scanye invoices send-ksef <invoice-id>
```

If the connection breaks after an invoice was sent to KSeF or e-mailed, the command says that the result is unknown. Check the invoice (`scanye invoices show <invoice-id>`) before trying again. The library raises `ScanyeUncertainResultError` in that case.

E-mail an invoice to its buyer:
```bash
scanye invoices send-email <invoice-id> --to buyer@example.com
```

### Shell completion

The CLI is built on [click](https://click.palletsprojects.com/), which provides tab-completion of commands, options, and choice values (e.g. `--type <TAB>`) for free. To enable it in bash, add this to your `~/.bashrc`:
```bash
eval "$(_SCANYE_COMPLETE=bash_source scanye)"
```
(zsh and fish are supported too — see [click's shell completion docs](https://click.palletsprojects.com/en/stable/shell-completion/) for the equivalent line.) Open a new terminal afterwards for it to take effect.

## Library Usage
```python
from scanye.client import ScanyeClient

client = ScanyeClient()
client.login("your@email.com", "your_password")

invoices = client.fetch_invoices(is_sales=True)
for inv in invoices:
    print(f"{inv.invoice_no}: {inv.ksef_status}")
```

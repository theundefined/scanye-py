from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple


def parse_sales_flag(data: Dict[str, Any]) -> Optional[bool]:
    """
    Whether a raw invoice payload is a sales invoice; None if it doesn't say. The flag comes
    either bare or wrapped as {"value": ...}, and either as a boolean or as "true"/"false".
    """
    inner_data = data.get("data")
    accounting = inner_data.get("accounting") if isinstance(inner_data, dict) else None
    flag = accounting.get("sales") if isinstance(accounting, dict) else None
    if isinstance(flag, dict):
        flag = flag.get("value")
    if isinstance(flag, bool):
        return flag
    if isinstance(flag, str):
        return {"true": True, "false": False}.get(flag.strip().lower())
    return None


@dataclass
class Invoice:
    id: str
    invoice_no: str
    is_sales: bool
    # The other party on the invoice: the buyer for sales invoices, the seller for purchase invoices.
    counterparty_name: Optional[str]
    counterparty_tax_no: Optional[str]
    counterparty_email: Optional[str]
    issue_date: Optional[str]
    due_date: Optional[str]
    transfer_date: Optional[str]
    gross_amount: Optional[str]
    net_amount: Optional[str]
    vat_amount: Optional[str]
    currency: Optional[str]
    payment_method: Optional[str]
    date_authenticated: Optional[str]
    accounting_month: Optional[str]
    ksef_status: Optional[str]
    ksef_reference: Optional[str]
    origin: Optional[str]
    raw_data: Dict[str, Any] = field(repr=False)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Invoice":
        inner_data = data.get("data", {})
        annotations = data.get("annotations", {})

        # New parsing logic for nested 'value' fields
        def get_val(obj: Any, key: str) -> Any:
            if isinstance(obj, dict):
                val_obj = obj.get(key)
                if isinstance(val_obj, dict) and "value" in val_obj:
                    return val_obj["value"]
                return val_obj
            return None

        # KSeF status logic. Depending on how the invoice was sent, the information is in one of
        # these places (issuedInvoice: issued in Scanye; ksef: e.g. ongoing sending).
        issued_data = data.get("issuedInvoice")
        ksef_places = [
            place
            for place in (
                data.get("sentToKsef"),
                data.get("ksef"),
                issued_data.get("sentToKsef") if isinstance(issued_data, dict) else None,
            )
            if isinstance(place, dict)
        ]

        def first_ksef(*keys: str) -> Any:
            for place in ksef_places:
                for key in keys:
                    if place.get(key) and place[key] != "N/A":
                        return place[key]
            return None

        ksef_status = first_ksef("type", "sendingStatus", "status")
        ksef_reference = first_ksef("ksefReferenceNumber", "referenceNumber") or get_val(inner_data, "ksefNo")
        if ksef_reference == "N/A":
            ksef_reference = None
        # Any trace of sending counts, even without a status: otherwise a sent invoice would look
        # unsent (and `send-ksef --all` would send it again).
        if not ksef_status and (ksef_reference or first_ksef("dateSend") or data.get("dateSentToKsef")):
            ksef_status = "SENT"

        invoice_no = get_val(inner_data, "invoiceNo") or ""

        is_sales = parse_sales_flag(data) is True

        # "payer" is the buyer and "payee" is the seller; on a sales invoice the buyer is the
        # counterparty, on a purchase invoice the seller (payee) is.
        counterparty_obj = inner_data.get("payer", {}) if is_sales else inner_data.get("payee", {})
        counterparty_name = get_val(counterparty_obj, "name")
        counterparty_tax_no = get_val(counterparty_obj, "taxNo")

        # Only observed for sales invoices sent via Scanye's own KSeF issuance flow.
        counterparty_email = None
        issued_invoice = data.get("issuedInvoice", {})
        if isinstance(issued_invoice, dict):
            counterparty_email = issued_invoice.get("sentToBuyer", {}).get("email")
            if not counterparty_email:
                counterparty_email = issued_invoice.get("data", {}).get("buyer", {}).get("email")

        dates = inner_data.get("dates", {})
        issue_date = get_val(dates, "issue")
        due_date = get_val(dates, "due")

        amounts = inner_data.get("amounts", {})
        gross_amount = get_val(amounts, "gross")
        net_amount = get_val(amounts, "net")
        vat_amount = get_val(amounts, "vat")

        return cls(
            id=data.get("id", ""),
            invoice_no=invoice_no,
            is_sales=is_sales,
            counterparty_name=counterparty_name,
            counterparty_tax_no=counterparty_tax_no,
            counterparty_email=counterparty_email,
            issue_date=issue_date,
            due_date=due_date,
            transfer_date=data.get("dateTransferOrdered"),
            gross_amount=gross_amount,
            net_amount=net_amount,
            vat_amount=vat_amount,
            currency=get_val(inner_data, "currency"),
            payment_method=get_val(inner_data, "paymentMethod"),
            date_authenticated=data.get("dateAuthenticated"),
            accounting_month=annotations.get("accountingMonth"),
            ksef_status=ksef_status,
            ksef_reference=ksef_reference,
            origin=data.get("origin"),
            raw_data=data,
        )

    def history(self) -> List[Tuple[str, str]]:
        """
        Returns (date, operation) entries derived from the raw payload's date* fields
        (dateCreated, dateSentToKsef, etc.), sorted chronologically. Mirrors the invoice
        history shown on the invoice detail page in the web app.
        """
        raw = self.raw_data
        issued_invoice = raw.get("issuedInvoice")
        issued_invoice = issued_invoice if isinstance(issued_invoice, dict) else {}

        entries: List[Tuple[str, str]] = []

        def add(date: Any, label: str) -> None:
            if date:
                entries.append((date, label))

        add(raw.get("dateCreated"), "Utworzono")
        add(raw.get("dateSentToAccounting"), "Wysłano do księgowości")
        add(raw.get("dateSucceeded"), "Przetworzono")
        add(raw.get("dateValidated"), "Zweryfikowano")
        add(raw.get("dateAuthenticated"), "Zautoryzowano")

        sent_to_ksef = issued_invoice.get("sentToKsef")
        sent_to_ksef = sent_to_ksef if isinstance(sent_to_ksef, dict) else {}
        ksef_reference = sent_to_ksef.get("ksefReferenceNumber") or self.ksef_reference
        ksef_label = f"Wysłano do KSeF (nr: {ksef_reference})" if ksef_reference else "Wysłano do KSeF"
        add(sent_to_ksef.get("dateSend"), ksef_label)

        export_target = raw.get("exportTarget")
        export_label = f"Wyeksportowano ({export_target})" if export_target else "Wyeksportowano"
        add(raw.get("dateExported"), export_label)

        sent_to_buyer = issued_invoice.get("sentToBuyer")
        sent_to_buyer = sent_to_buyer if isinstance(sent_to_buyer, dict) else {}
        buyer_email = sent_to_buyer.get("email")
        email_label = f"Wysłano do nabywcy e-mailem ({buyer_email})" if buyer_email else "Wysłano do nabywcy e-mailem"
        add(raw.get("dateSentToBuyer"), email_label)

        add(self.transfer_date, "Oznaczono jako zapłacona")

        entries.sort(key=lambda entry: entry[0])
        return entries

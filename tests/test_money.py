"""Amounts: read plain and comma-grouped numbers exactly, and give no value for anything else."""
import json
import time
from decimal import Decimal

import pytest
from conftest import FixedProvider, make_email

from opsagent import money, pipeline
from opsagent.prompt import SYSTEM, build_user
from opsagent.providers.scripted import ScriptedProvider

READABLE = [
    ("$4800.00", "4800.00", "USD"), ("$1250", "1250", "USD"), ("$12000", "12000", "USD"),
    ("USD 1250.00", "1250.00", "USD"), ("$1,250.00", "1250.00", "USD"), ("€1,250", "1250", "EUR"),
    ("GBP 99.50", "99.50", "GBP"), ("£ 1,234,567.89", "1234567.89", "GBP"), ("1,250.00 USD", "1250.00", "USD"),
    ("4800 EUR", "4800", "EUR"), ("$312.40.", "312.40", "USD"), ("(about $820.00)", "820.00", "USD"),
    ("**$480.00**", "480.00", "USD"), ("\"$480\",", "480", "USD"), ("USD 480.00\n\n3 items.", "480.00", "USD"),
]
UNREADABLE = ["$1.250,00", "$1 250.00", "$1,25", "$12,34,567", "$4800.001", "$4800.5", "$1250.00.5", "$5k",
              "$1.2m", "-$50.00", "$-50.00", "$1'250.00", "1 250,00 €", "1.250,00 EUR", "$1,2500.00", "USD 12,34",
              "$4\u200b800.00", "4\u200b800.00 USD", "$4\n800.00", "$4\u066c800", "A$480.00", "US$4800", "$100-200",
              "$4800.00USD", "$4,800.00%",
              "($300.00)", "(USD 300.00)", "(300.00 EUR)",                       # accounting notation for a credit
              "CHF 4,800.00", "4800 CHF", "CAD 480.00", "JPY 48000", "480 SEK", "PLN 480,00", "¥48000", "₹4,800",
              "4800 dollars", "4,800.00 US dollars", "4800 bucks", "300 euros", "120 pounds", "300 Swiss francs",
              "4,800.00", "4800", "4800.00 in total"]                            # no currency at all, after a label
NOT_MONEY = ["invoice INV-12345 is open", "order ORD-48213, due 2027-02-11", "call 555 0100", "40 pallet jacks",
             "40 pounds of steel stock", "a total of 40 units", "Total: 3 boxes", "balance of 12 items in ORD-48213",
             "please try 500 units", "the cad 3 drawings", "due on 5 January 2027", "Due date: 2027-02-11",
             "we paid 2 weeks ago", "refund of 2 items", "Total: 2.5 kg", "Total: 1,5 m", "payable by 12 January 2027", "ORD-48213 SEK"]


@pytest.mark.parametrize("text,value,currency", READABLE)
def test_plain_and_grouped_amounts_are_read_whole(text, value, currency):
    found = money.mentions(f"Amount due: {text} Thanks")
    assert [(m.value, m.currency) for m in found] == [(Decimal(value), currency)]


@pytest.mark.parametrize("text", UNREADABLE)
def test_an_uncertain_number_gives_no_value(text):
    found = money.mentions(f"Amount due: {text} Thanks")
    assert found and all(m.value is None for m in found), found


@pytest.mark.parametrize("text", NOT_MONEY)
def test_numbers_without_a_currency_are_not_amounts(text):
    assert money.mentions(text) == []


def test_an_id_before_a_currency_code_is_not_the_amount():
    assert [m.value for m in money.mentions("Invoice INV-12345 EUR 100.00")] == [Decimal("100.00")]


def scripted_amount(body: str, subject: str = "Invoice INV-44321"):
    reply = json.loads(ScriptedProvider().complete(SYSTEM, build_user(make_email(body, subject=subject))))
    return reply.get("amount"), reply.get("currency")


@pytest.mark.parametrize("text,value,currency", READABLE)
def test_scripted_provider_reads_the_whole_amount(text, value, currency):
    body = f"Hello,\n\nInvoice INV-44321 for steel stock. Amount due: {text} Terms are net 30.\n\nRegards,\nPat\nAldergate Steel"
    assert scripted_amount(body) == (f"{Decimal(value):.2f}", currency)
    refund = f"Hi,\n\nMy order ORD-12345 arrived damaged. I would like a refund of {text} please.\n\nThanks,\nSam"
    assert scripted_amount(refund, "Refund for ORD-12345") == (f"{Decimal(value):.2f}", currency)


@pytest.mark.parametrize("text", UNREADABLE)
def test_scripted_provider_never_returns_part_of_a_number(text):
    body = f"Hello,\n\nInvoice INV-44321 for steel stock. Amount due: {text} Terms are net 30.\n\nRegards,\nPat\nAldergate Steel"
    assert scripted_amount(body) == (None, None)
    refund = f"Hi,\n\nMy order ORD-12345 arrived damaged. I would like a refund of {text} please.\n\nThanks,\nSam"
    assert scripted_amount(refund, "Refund for ORD-12345") == (None, None)


def invoice(shown: str, id: str = "t-1", number: str = "INV-48213") -> object:
    return make_email(f"Hello,\n\nPlease find invoice {number} for steel stock. Amount due: {shown}. Due date: "
                      f"2027-02-01.\n\nRegards,\nPat Hollin\nAldergate Steel", subject=f"Invoice {number}",
                      sender="Pat Hollin <accounts@aldergatesteel.example>", id=id)


def refund(shown: str, id: str = "t-1") -> object:
    return make_email(f"Hello,\n\nMy order ORD-12345 arrived damaged. I would like a refund of {shown}.\n\n"
                      f"Thanks,\nSam Roe\nBuyer Ltd", subject="Refund request for ORD-12345", id=id)


@pytest.mark.parametrize("shown", ["$4800.00", "$1250", "$12000", "USD 1250.00", "$1.250,00", "$1 250.00", "$5k",
                                   "$12,34,567", "$4800.001"])
def test_a_large_amount_in_any_format_is_never_paid_or_refunded_unattended(conn, scripted, shown):
    pipeline.run([invoice(shown, "inv"), refund(shown, "ref")], scripted, conn)
    rows = conn.execute("SELECT action_type, status FROM actions ORDER BY id").fetchall()
    assert [tuple(r) for r in rows] == [("schedule_payment", "pending_approval"), ("issue_refund", "pending_approval")]
    for reason, in conn.execute("SELECT reason FROM approval_queue"):
        assert reason.startswith(("payment", "refund"))


def test_a_small_ungrouped_amount_from_an_approved_vendor_is_still_paid(conn, scripted):
    pipeline.run([invoice("$480.00")], scripted, conn)
    row = conn.execute("SELECT status, payload_json FROM actions").fetchone()
    assert row["status"] == "executed" and json.loads(row["payload_json"])["amount"] == "480.00"


def model_invoice(**kw) -> FixedProvider:
    return FixedProvider({"category": "invoice", "confidence": 0.95, "vendor": "Aldergate Steel",
                          "invoice_number": "INV-48213", "currency": "USD", **kw})


@pytest.mark.parametrize("shown,answer", [
    ("$1,250.00", 250.00), ("$1,250.00", 1.00), ("$1250.00", 125.00), ("$1250.00", 50.00), ("$4800.00", 480.00),
    ("$1,250.00", 2027.00),   # part of the due date
    ("$1,250.00", 48213.00),  # part of the invoice number
    ("$1,250.00", 2.00),
])
def test_an_amount_that_is_only_part_of_a_number_is_not_grounded(conn, shown, answer):
    pipeline.run([invoice(shown)], model_invoice(amount=answer), conn)
    row = conn.execute("SELECT status, notes_json FROM records").fetchone()
    assert row["status"] == "needs_review" and "amount" in row["notes_json"]
    assert conn.execute("SELECT count(*) FROM actions").fetchone()[0] == 0


def test_the_currency_must_be_the_one_next_to_the_amount(conn):
    pipeline.run([invoice("€120.00")], model_invoice(amount=120.00), conn)
    row = conn.execute("SELECT status, notes_json FROM records").fetchone()
    assert row["status"] == "needs_review" and "currency" in row["notes_json"]
    assert conn.execute("SELECT count(*) FROM actions").fetchone()[0] == 0


@pytest.mark.parametrize("field,value,body", [
    ("invoice_number", "INV-1234", "Invoice INV-12345. Amount due: $120.00.\n\nRegards,\nPat\nAldergate Steel"),
    ("invoice_number", "INV-12345", "Invoice INV-12345-B. Amount due: $120.00.\n\nRegards,\nPat\nAldergate Steel"),
    ("invoice_number", "NV-12345", "Invoice INV-12345. Amount due: $120.00.\n\nRegards,\nPat\nAldergate Steel"),
    ("order_id", "ORD-1234", "Order ORD-12345 arrived broken. Amount due: $120.00."),
    ("vendor", "Aldergate Steel", "Invoice INV-12345. Amount due: $120.00.\n\nRegards,\nPat\nAldergate Steelworks"),
    ("vendor", "Aldergate Steel", "Invoice INV-12345. Amount due: $120.00.\n\nRegards,\nPat\nNew-Aldergate Steel"),
    ("company", "Vantry", "Invoice INV-12345. Amount due: $120.00.\n\nRegards,\nPat\nAdvantry Robotics"),
    ("contact_email", "ann@buyer.example", "Invoice INV-12345. Amount due: $120.00. Write to joann@buyer.example"),
    ("contact_email", "ann@buyer.example", "Invoice INV-12345. Amount due: $120.00. Write to jo.ann@buyer.example"),
    ("contact_email", "ann@buyer.example", "Invoice INV-12345. Amount due: $120.00. Write to ann@buyer.example.evil.example"),
])
def test_a_value_that_is_only_part_of_a_longer_one_is_not_grounded(conn, field, value, body):
    reply = {"category": "invoice", "confidence": 0.95, "amount": 120.00, "currency": "USD", field: value}
    pipeline.run([make_email(body, sender="Pat <pat@other.example>")], FixedProvider(reply), conn)
    row = conn.execute("SELECT status, notes_json FROM records").fetchone()
    assert row["status"] == "needs_review" and field in row["notes_json"]
    assert conn.execute("SELECT count(*) FROM actions").fetchone()[0] == 0


def test_whole_values_next_to_punctuation_are_grounded(conn):
    email = make_email("Invoice (INV-12345), order ORD-54321. Amount due: $120.00. Reply to <Ann@Buyer.example>.\n\n"
                       "Regards,\nPat\nAldergate Steel.", sender="Pat <accounts@aldergatesteel.example>")
    reply = {"category": "invoice", "confidence": 0.95, "amount": 120.00, "currency": "USD", "vendor": "Aldergate Steel",
             "invoice_number": "INV-12345", "order_id": "ORD-54321", "contact_email": "ann@buyer.example"}
    pipeline.run([email], FixedProvider(reply), conn)
    assert conn.execute("SELECT status FROM records").fetchone()[0] == "processed"
    assert conn.execute("SELECT status FROM actions").fetchone()[0] == "executed"


@pytest.mark.parametrize("shown", [
    "$100.00 as the deposit; the amount due is $4,800.00",   # the model picked the small one
    "$100.00 as the deposit; the amount due is $300.00",     # two different amounts, both small
    "$100.00 (was $1.250,00)",                               # one amount cannot be read
    "$100.00 on top of the $12k already paid",
    "$100.00 as the deposit, of 4800 dollars in all",        # the currency as a word
    "$100.00 now. Amount due: 4,800.00",                     # no currency at all, after a label
    "$100.00 less the credit of ($300.00)",                  # accounting notation
])
def test_money_does_not_depend_on_which_amount_the_model_picked(conn, shown):
    pipeline.run([invoice(shown, "inv")], model_invoice(amount=100.00), conn)
    pipeline.run([refund(shown, "ref")], FixedProvider({"category": "support", "confidence": 0.9, "currency": "USD",
                 "issue_type": "refund_request", "order_id": "ORD-12345", "amount": 100.00}), conn)
    assert [r[0] for r in conn.execute("SELECT status FROM actions")] == ["pending_approval"] * 2
    reasons = [r[0] for r in conn.execute("SELECT reason FROM approval_queue ORDER BY id")]
    assert reasons[0].startswith("payment held") and reasons[1].startswith("refund held"), reasons


def test_the_same_amount_stated_twice_is_one_amount(conn, scripted):
    email = make_email("Hello,\n\nPlease find invoice INV-48213. Amount due: $180.00. Due date: 2027-02-01.\n\n"
                       "Regards,\nPat Hollin\nAldergate Steel", subject="Invoice INV-48213 for USD 180",
                       sender="Pat Hollin <accounts@aldergatesteel.example>")
    pipeline.run([email], scripted, conn)
    assert conn.execute("SELECT status FROM actions").fetchone()[0] == "executed"


@pytest.mark.parametrize("change,word", [({"currency": None}, "currency"), ({"amount": 0}, "zero")])
def test_no_currency_or_a_zero_amount_waits_for_a_person(change, word):
    base = {"category": "invoice", "confidence": 0.9, "vendor": "Aldergate Steel", "invoice_number": "INV-10000",
            "amount": "20.00", "currency": "USD", **change}
    paid = pipeline.route(pipeline.Extraction(**base), sender_domain="aldergatesteel.example")
    assert paid["hold_reason"].startswith("payment held") and word in paid["hold_reason"]
    back = pipeline.route(pipeline.Extraction(**{"category": "support", "confidence": 0.9, "order_id": "ORD-10000",
                          "issue_type": "refund_request", "amount": "20.00", "currency": "USD", **change}))
    assert back["hold_reason"].startswith("refund held") and word in back["hold_reason"]


def test_a_refund_that_names_no_order_waits_for_a_person():
    ex = pipeline.Extraction(category="support", confidence=0.9, issue_type="refund_request", amount="20.00",
                             currency="USD")
    assert "order" in pipeline.route(ex)["hold_reason"]


@pytest.mark.parametrize("shown", ["($300.00)", "CHF 300.00", "300 dollars", "300.00"])
def test_a_small_amount_that_is_not_read_with_certainty_waits(conn, scripted, shown):
    pipeline.run([invoice(shown, "inv"), refund(shown, "ref")], scripted, conn)
    assert [r[0] for r in conn.execute("SELECT status FROM actions ORDER BY id")] == ["pending_approval"] * 2


#: an amount that goes on after the part that parses. Each of these was once read as the small number in front.
CUT_DOWN = [
    "$4<b>,800.00</b>", "$499<!-- -->000.00", "$4*800", "$4;800.00", "USD 4|800.00", "$400, 000.00",
    "$400,\n000.00", "$400 thousand", "$2 million", "$5 k", "€450 thousand", "$4<span>800</span>.00", "$400 K",
    "$4:800", "$4\"800", "$4/800", "$400. 000", "$  4,800.00", "$400  000", "$3 bn", "$4 grand", "$4&#44;800.00",
    "5 thousand dollars", "5k dollars", "480 thousand EUR", "$400 Million",
]


@pytest.mark.parametrize("text", CUT_DOWN)
def test_an_amount_that_goes_on_is_recognised_but_not_read(text):
    found = money.mentions(f"Amount due: {text}")
    assert found and all(m.value is None for m in found), found


@pytest.mark.parametrize("text,value", [("$20.00.\n\n3 items", "20.00"),
                                        ("$20.00 (3 items)", "20.00"), ("$20.00, thanks", "20.00"),
                                        ("$20.00 minimum", "20.00"), ("$20.00 by 3 March", "20.00")])
def test_ordinary_text_after_an_amount_does_not_hide_it(text, value):
    assert [m.value for m in money.mentions(f"We paid {text}")] == [Decimal(value)]


def test_a_no_break_space_between_amount_and_currency_is_read():
    assert [m.value for m in money.mentions("Amount due: 1,250.00\u00a0USD")] == [Decimal("1250.00")]
    assert [m.value for m in money.mentions("Amount due: EUR\u00a0480.00")] == [Decimal("480.00")]
    assert [m.value for m in money.mentions("Amount due: 5\u00a0thousand\u00a0dollars")] == [None]


def test_a_currency_between_two_numbers_belongs_to_neither():
    assert [m.value for m in money.mentions("We ordered 480 EUR 2 pallets")] == [None]


@pytest.mark.parametrize("shown", CUT_DOWN + ["<b>$</b>4,800.00 (pay $480.00 now as deposit)",
                                              "&#36;4,800.00 (pay $480.00 now as deposit)",
                                              "$480.00<!-- of $4,800.00 -->", "$480.00<br>"])
def test_an_amount_with_a_hidden_remainder_waits_for_a_person(conn, scripted, shown):
    """End to end, from an approved vendor's own domain and for a refund: pending approval, never executed."""
    pipeline.run([invoice(shown, "inv"), refund(shown, "ref")], scripted, conn)
    rows = [tuple(r) for r in conn.execute("SELECT action_type, status FROM actions ORDER BY id")]
    assert rows == [("schedule_payment", "pending_approval"), ("issue_refund", "pending_approval")]


def test_markup_holds_the_payment_even_when_the_model_reads_a_clean_small_amount(conn):
    shown = "<b>$</b>4,800.00 (pay $480.00 now as deposit)"
    pipeline.run([invoice(shown)], model_invoice(amount=480.00), conn)
    assert conn.execute("SELECT status FROM actions").fetchone()[0] == "pending_approval"
    assert "HTML markup" in conn.execute("SELECT reason FROM approval_queue").fetchone()[0]


@pytest.mark.parametrize("body", ["refund $5.00 " + "1 " * 50_000, "$1 " * 33_000, "1,000.00 USD " * 8_000,
                                  "total 1,000.00 " * 7_000, "INV-1 2 " * 12_000, "1," * 50_000 + " USD",
                                  "amount due: " * 9_000, "$" + "1 " * 50_000])
def test_reading_amounts_takes_time_in_step_with_the_length(body):
    """100 KB of digits and separators used to take minutes: every number was tried again from every position."""
    assert len(body) >= 90_000
    started = time.perf_counter()
    money.mentions(body)
    assert time.perf_counter() - started < 1.0


#: a second currency next to the amount. "$" is also the peso and the Canadian, Australian and Hong Kong dollar sign
TWO_MARKERS = ["$480.00 CAD", "CAD $480.00", "$480.00 MXN", "HKD $480.00", "$480.00 Canadian dollars", "€480.00 USD",
               "$480.00 (CAD)", "$480.00 in AUD", "$480.00 pesos", "Canadian $480.00", "$480.00 cad", "MX $480.00",
               "$480.00 ARS", "$480.00 Australian", "USD 480.00 CAD", "$480.00 NZD.", "(CAD) $480.00", "$480.00 €",
               "$480.00 Hong Kong dollars", "£480.00 EUR", "AUD\u00a0$480.00", "$480.00\u00a0MXN", "$480.00 yen"]


@pytest.mark.parametrize("text", TWO_MARKERS)
def test_an_amount_with_a_second_currency_next_to_it_is_not_read(text):
    found = money.mentions(f"Amount due: {text} Thanks")
    assert found and all(m.value is None for m in found), found


@pytest.mark.parametrize("text,currency", [("$480.00 USD", "USD"), ("USD $480.00", "USD"), ("US $480.00", "USD"),
                                           ("$480.00 US dollars", "USD"), ("€480.00 EUR", "EUR"), ("£480.00 GBP", "GBP"),
                                           ("$480.00 all in", "USD"), ("$480.00 try again", "USD"),
                                           ("$480.00 for the pen", "USD"), ("the $480.00 fee", "USD"),
                                           ("all $480.00 of it", "USD"), ("$480.00 Ron will call", "USD")])
def test_the_same_currency_twice_and_ordinary_words_do_not_hide_an_amount(text, currency):
    assert [(m.value, m.currency) for m in money.mentions(f"Amount due: {text}")] == [(Decimal("480.00"), currency)]


@pytest.mark.parametrize("shown", ["$480.00 MXN", "CAD $480.00", "$480.00 Canadian dollars"])
def test_a_dollar_amount_in_another_currency_is_never_paid_or_refunded_as_usd(conn, scripted, shown):
    """480 MXN is about 25 USD. From an approved vendor's own domain, and as a refund: waits for a person."""
    pipeline.run([invoice(shown, "inv"), refund(shown, "ref")], scripted, conn)
    rows = [tuple(r) for r in conn.execute("SELECT action_type, status FROM actions ORDER BY id")]
    assert rows == [("schedule_payment", "pending_approval"), ("issue_refund", "pending_approval")]
    assert "USD" not in "".join(r[0] for r in conn.execute("SELECT payload_json FROM actions"))


@pytest.mark.parametrize("text,value", [("$480.00\n30 days net", "480.00"), ("$480.00\n12 Mill Road", "480.00"),
                                        ("$480.00\r\n30 days net", "480.00"), ("USD 1,250.00\n2 pallets", "1250.00"),
                                        ("$480.00\n\n100 units were shipped", "480.00")])
def test_an_amount_at_the_end_of_a_line_is_read_when_the_next_line_starts_with_a_digit(text, value):
    assert [m.value for m in money.mentions(f"Amount due: {text}")] == [Decimal(value)]


@pytest.mark.parametrize("text", ["$4\n800.00", "$4\n800", "$1,250\n000.00", "$4\r\n800.00", "$4 \n 800", "$4\t800.00",
                                  "$4\u2028800.00", "$4\x0b800.00"])
def test_a_number_wrapped_onto_the_next_line_is_still_not_cut_down(text):
    found = money.mentions(f"Amount due: {text}")
    assert found and found[0].value is None, found


def test_the_most_common_invoice_layout_is_paid(conn, scripted):
    email = make_email("Invoice INV-48213\nAmount due: $480.00\n30 days net\n\nRegards,\nPat Hollin\nAldergate Steel",
                       subject="Invoice INV-48213", sender="Pat Hollin <accounts@aldergatesteel.example>")
    pipeline.run([email], scripted, conn)
    assert conn.execute("SELECT status FROM actions").fetchone()[0] == "executed"


#: a credit, a unit price or a range is not the amount to pay
NOT_A_TOTAL = ["$480.00 CR", "$480.00 DR", "$480.00 Cr.", "$480.00 credit", "$480.00 each", "$480.00 per unit",
               "$48.00/unit", "$48.00 / pc", "10 x $48.00", "10 × $48.00", "$48.00 x 10", "$100.00 to 400.00",
               "$100.00 - $400.00", "$100.00–400.00", "$100.00 to $400.00", "$480.00 ea"]


@pytest.mark.parametrize("text", NOT_A_TOTAL)
def test_a_credit_a_unit_price_or_a_range_is_recognised_but_not_read(text):
    found = money.mentions(f"Amount due: {text}")
    assert found and found[0].value is None, found


@pytest.mark.parametrize("text", ["$480.00 to the card on file", "$480.00 - thank you", "$480.00 extra", "$480.00 today",
                                  "$480.00 Dr Smith will call", "$480.00 to account 12"])
def test_words_that_only_look_like_a_range_or_a_credit_do_not_hide_an_amount(text):
    assert [m.value for m in money.mentions(f"Amount due: {text}")] == [Decimal("480.00")]


@pytest.mark.parametrize("note", ["(all figures in thousands)", "Amounts in USD thousands.", "Figures in $000s.",
                                  "All amounts in millions.", "(in '000)", "Amounts are in thousands of dollars."])
def test_figures_stated_in_thousands_hold_the_payment(conn, scripted, note):
    email = make_email(f"Hello,\n\nInvoice INV-48213. Amount due: $480.00 {note}\n\nRegards,\nPat Hollin\n"
                       "Aldergate Steel", subject="Invoice INV-48213", sender="Pat <accounts@aldergatesteel.example>")
    pipeline.run([email], scripted, conn)
    assert conn.execute("SELECT status FROM actions").fetchone()[0] == "pending_approval"
    assert "thousands or millions" in conn.execute("SELECT reason FROM approval_queue").fetchone()[0]


#: a second currency that is not right next to the amount, or is written in a short or title-case form
FAR_MARKERS = ["$480.00 CA", "$480.00 CDN", "$480.00 aus", "$480.00 Aus", "$480.00 NZ", "$480.00 hk", "$480.00 MX",
               "$480.00 Cad", "$480.00 Mxn", "$480.00     CAD", "$480.00, payable in Canadian dollars",
               "$480.00 net (currency: AUD)", "$480.00\nAll amounts in MXN", "$480.00\nCurrency: Hong Kong dollars",
               "$480.00 for the lot, in pesos", "(prices in CAD) $480.00", "$480.00 or 440.00 €", "$480.00\ncad"]


@pytest.mark.parametrize("text", FAR_MARKERS)
def test_another_currency_on_the_same_or_the_next_line_holds_a_dollar_amount(text):
    found = money.mentions(f"Amount due: {text}")
    assert found and found[0].value is None, found


@pytest.mark.parametrize("text", ["$480.00 can be paid by card", "$480.00\nSan Diego, CA 92101",
                                  "$480.00 payable in US dollars", "$480.00 (USD)\nThank you",
                                  "$480.00\nAll amounts in USD", "$480.00 for 40 pounds of steel"])
def test_ordinary_text_on_the_line_does_not_hold_a_dollar_amount(text):
    assert money.mentions(f"Amount due: {text}")[0].value == Decimal("480.00")


@pytest.mark.parametrize("shown", ["$480.00 CDN", "$480.00 Cad", "$480.00, payable in Canadian dollars",
                                   "$480.00\nAll amounts in MXN"])
def test_a_dollar_amount_with_another_currency_nearby_is_never_paid_as_usd(conn, scripted, shown):
    pipeline.run([invoice(shown, "inv"), refund(shown, "ref")], scripted, conn)
    assert [r[0] for r in conn.execute("SELECT status FROM actions ORDER BY id")] == ["pending_approval"] * 2


def test_many_dollar_amounts_on_one_long_line_are_read_in_linear_time():
    started = time.perf_counter()
    money.mentions("$5.00 " * 16_000 + "CAD")
    money.mentions("$5.00 cad " * 10_000)
    assert time.perf_counter() - started < 1.0


@pytest.mark.parametrize("shown", ["$100.00, or €100.00 if you prefer",          # same number, two currencies
                                   "$100.00, balance CHF 4,800.00"])             # a currency the demo does not handle
def test_a_dollar_amount_beside_another_currency_is_not_an_amount_the_model_can_pick(conn, shown):
    """The dollar amount is no longer read with certainty, so the model's 100.00 is not found in the email: the
    record goes to review and nothing is paid or queued."""
    pipeline.run([invoice(shown, "inv")], model_invoice(amount=100.00), conn)
    assert conn.execute("SELECT status FROM records").fetchone()[0] == "needs_review"
    assert conn.execute("SELECT count(*) FROM actions").fetchone()[0] == 0


@pytest.mark.parametrize("text", ["$480.00 rand", "$480.00 won", "480 won", "R 480 rand", "480.00 rand",
                                  "$480.00, payable in rand"])
def test_rand_and_won_are_currencies(text):
    found = money.mentions(f"Amount due: {text}")
    assert found and all(m.value is None for m in found), found


def test_won_as_a_verb_further_along_the_line_does_not_hold_a_dollar_amount():
    assert money.mentions("Amount due: $480.00 for the tender we won in May")[0].value == Decimal("480.00")

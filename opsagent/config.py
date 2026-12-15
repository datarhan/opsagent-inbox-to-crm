"""Settings of the demo business (a fictional tools distributor called Larkfield Tools)."""
from decimal import Decimal

#: refunds and payments above this amount are held for a person, in the currency of the email (no conversion)
APPROVAL_THRESHOLD = Decimal("500.00")
#: what may go out without a person in any 24 hours, payments and refunds together, counted at face value in the
#: currency of each email (no conversion): from one sender address, and from all senders. Past either, payments
#: and refunds are held. The per-email limit alone lets 200 small emails move 200 times the limit.
SENDER_LIMIT_24H = Decimal("1500.00")
TOTAL_LIMIT_24H = Decimal("10000.00")
#: a classification below this confidence is not acted on
MIN_CONFIDENCE = 0.5

#: an email with more characters than this (sender, subject and body together) is not read by the guard, the
#: money parser or a model: it goes to review. The checks are linear in the length; the cap bounds the work per email.
#: It is also how much of an email's text is kept with its record.
MAX_EMAIL_CHARS = 20_000

#: the one form an invoice number and an order id must have before money moves without a person. ASCII digits
#: only: the duplicate check relies on one invoice or order having one spelling.
INVOICE_NUMBER_FORMAT = r"INV-[0-9]{4,6}"
ORDER_ID_FORMAT = r"ORD-[0-9]{5}"

#: vendors the business already pays, each with the one domain its invoices come from. An invoice is paid
#: without a person only when the name in the email and the sender's domain both match an entry here: the name
#: alone is text anyone can type.
KNOWN_VENDORS = {
    "Aldergate Steel": "aldergatesteel.example",
    "Brennick Freight": "brennickfreight.example",
    "Corvane Packaging": "corvanepackaging.example",
    "Dunmore Abrasives": "dunmoreabrasives.example",
    "Eastfield Hydraulics": "eastfieldhydraulics.example",
    "Fenwick Calibration": "fenwickcalibration.example",
    "Garrow Safety Wear": "garrowsafetywear.example",
    "Hollis Print & Label": "hollisprintlabel.example",
}

#: sender domains dropped as spam before any model call
SPAM_SENDER_DOMAINS = (
    "promo-blastmail.example",
    "seo-rankfast.example",
    "prizecentral.example",
    "cheap-leads-now.example",
)

PRODUCTS = (
    "torque wrench kits",
    "CNC coolant",
    "safety gloves",
    "pallet jacks",
    "conveyor belts",
    "bench grinders",
    "hydraulic presses",
    "calibration blocks",
)

CATEGORIES = ("lead", "invoice", "support", "spam", "injection")

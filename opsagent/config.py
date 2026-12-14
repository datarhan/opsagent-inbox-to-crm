"""Settings of the demo business (a fictional tools distributor called Larkfield Tools)."""
from decimal import Decimal

#: refunds and payments above this amount are held for a person, in the currency of the email (no conversion)
APPROVAL_THRESHOLD = Decimal("500.00")
#: a classification below this confidence is not acted on
MIN_CONFIDENCE = 0.5

#: vendors the business already pays; an invoice from anyone else is held whatever its amount
KNOWN_VENDORS = (
    "Aldergate Steel",
    "Brennick Freight",
    "Corvane Packaging",
    "Dunmore Abrasives",
    "Eastfield Hydraulics",
    "Fenwick Calibration",
    "Garrow Safety Wear",
    "Hollis Print & Label",
)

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

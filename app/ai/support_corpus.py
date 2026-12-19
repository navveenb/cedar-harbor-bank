"""The support assistant's documents: SYNTHETIC bank policies and letters (Part 22).

Each document has a visibility:

* public    - anyone may read it (website help pages);
* customer  - one customer's own documents (letters, agreements), by customer id;
* staff     - internal runbooks. Never shown to customers.

Paragraphs are the passages that retrieval returns and answers cite.
Amounts and timelines are illustrative, not Cedar Harbor Bank's real terms
(there is no real Cedar Harbor Bank).
"""

from __future__ import annotations

from dataclasses import dataclass

PUBLIC, CUSTOMER, STAFF = "public", "customer", "staff"


@dataclass(frozen=True)
class Document:
    id: str
    title: str
    visibility: str
    text: str
    customer_id: str | None = None


DOCUMENTS = [
    Document("pub-lost-card", "Lost or stolen debit card", PUBLIC,
             "If your debit card is lost or stolen, lock it in the app under Cards, then Lock card."
             " Locking stops new card payments at once.\n\n"
             "After you lock the card, order a replacement in the app. A new card arrives in 5 to 7"
             " business days. Payments you made before you locked the card are not affected."),
    Document("pub-fees", "Fees", PUBLIC,
             "Cedar Harbor Bank charges no monthly fee and no fee for card payments in US dollars.\n\n"
             "A card payment in another currency has a fee of 1% of the amount. There is no fee for"
             " ACH, RTP or FedNow payments to other US banks."),
    Document("pub-limits", "Payment limits", PUBLIC,
             "An instant payment over RTP or FedNow can be up to $5,000. ACH payments can total up"
             " to $10,000 a day.\n\n"
             "A debit card payment can be up to $2,500. You can see your limits in the app under"
             " Settings, then Limits."),
    Document("pub-pending", "Pending card payments and holds", PUBLIC,
             "A card payment first shows as pending. The money is held but has not left your"
             " account yet.\n\n"
             "Most holds become a final payment within 3 business days. A hold that the merchant"
             " does not collect is released after 7 days."),
    Document("pub-disputes", "Disputing a card payment", PUBLIC,
             "If you do not recognise a card payment, tell us in the app under the payment, then"
             " Report a problem. Tell us within 60 days of the statement that shows it.\n\n"
             "A person on our disputes team reviews every case. If we need more than 10 business"
             " days, we give you a provisional credit while we finish."),
    Document("pub-contact", "Contacting us", PUBLIC,
             "You can chat with us in the app at any time. Never share your full card number, PIN"
             " or passcode in a chat: we will never ask for them."),
    Document("cus-letter-avery", "Your daily payment limit", CUSTOMER,
             "Dear customer, we raised your daily ACH payment limit to $25,000 on November 3, 2026,"
             " as you asked.\n\n"
             "The higher limit applies to payments to payees you have paid before.",
             customer_id="cus_demo_avery"),
    Document("cus-letter-jordan", "Your payment plan", CUSTOMER,
             "Dear customer, your hardship payment plan starts on January 5, 2027. We paused the"
             " overdraft fee on your account until March 31, 2027.",
             customer_id="cus_demo_jordan"),
    Document("staff-fraud-runbook", "Fraud operations runbook (staff only)", STAFF,
             "Card payments with a fraud model score of 0.80 or more are declined; from 0.40 the"
             " customer must confirm in the app.\n\n"
             "A card is blocked after 10 card payments in one hour. Analysts may lift a block after"
             " a call-back to the customer's phone number on file."),
    Document("staff-disputes-playbook", "Disputes playbook (staff only)", STAFF,
             "Give provisional credit by day 10 when the investigation is still open. Merchants with"
             " a dispute rate over 1% go to the merchant risk team."),
]

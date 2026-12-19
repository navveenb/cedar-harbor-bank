# ADR 0020: Fraud: one model call, rules decide

Status: accepted · Checkpoint V6 · Course part 20 (Stage 7)

Course ADR-020. The model is SIMULATED: a logistic regression trained on synthetic data
(`app/ai/fraud_training.py`, `app/ai/fraud_model_v1.json`).

## 1. What problem are we solving?
Card payments now come through a (mock) card network. Some are fraud. We must answer each
authorisation in milliseconds, catch as much fraud as we can, decline as few honest
customers as we can, and explain every decision. The spec's failure segment:
*"The model is unavailable."* The wrong architecture: *"an LLM authorising a payment."*

## 2. What constraints do we have?
- The answer is needed in tens of milliseconds, for every authorisation.
- Every decline must be explainable to the customer, to the disputes team and to model
  risk reviewers (the revised US model risk guidance covers this kind of model).
- Card payments must keep flowing when the model or its features are unavailable.
- Some limits are policy, not prediction (a card limit, a blocked merchant).
- Fairness: the model must not treat groups of customers differently without reason.

## 3. What alternatives exist?
- Rules only (limits, velocity, blocked merchants).
- **Rules plus one model score** (chosen, step 1 on the AI ladder).
- The model decides by itself (approve if the score is low).
- A language model reads the payment and answers approve or decline.
- A vendor's fraud service (build, buy or partner; course ADR-009).

## 4. Why did we choose this approach?
`app/ai/fraud.py` and `app/card_authorizations.py`:
1. **Features.** Online, from the ledger now: debits in the last hour; first payment to this
   merchant. Batch, from a nightly table: usual card payment, account age; used only while
   younger than 26 hours (`CHB_FRAUD_FEATURE_MAX_AGE_S`). Batch or streaming is course
   ADR-013; here the velocity feature is computed at request time.
2. **Hard rules first**: over $2,500, a blocked merchant, 10 or more debits in an hour. No
   model call is made.
3. **One model call** through the gateway (50 ms timeout). It returns a number.
4. **Rules decide**: review from 0.40 (the customer confirms in the app), decline from 0.80.
5. **Without the model** (down, slow, not a number, stale features), rules decide alone:
   review over $1,000, or over $250 online at a new merchant; approve the rest.
6. Every decision is stored (`fraud_decisions`, append-only) with the score, the model
   version, the features and plain-word reasons from the features that raised the score.
7. Payments to other banks are scored in **shadow mode**: recorded, never acted on, because
   this model was trained on card payments (`CHB_FRAUD_PAYMENTS_MODE`).

An LLM never authorises a payment: the fraud policy has no LLM on its route, and only a
number between 0 and 1 is accepted (`test_an_llm_never_authorises_a_payment`). Nothing in
`app/ai` can write ledger entries (`tests/test_architecture.py`).

## 5. What are we giving up?
- Some fraud the model would catch is approved while it is down (rules alone are coarser).
- Thresholds are a trade-off between caught fraud and honest customers asked to confirm.
- A model to retrain, version, validate and monitor, with its own review cycle.
- The fairness check (`scripts/fraud_fairness.py`) passes the four-fifths ratio but shows
  customers aged 18 to 25 get about three times the false alarms, through account age. A
  person must review that before this version ships, and every version after it.

## 6. What would make us reconsider?
- Fraud patterns the features cannot see (device, location, merchant risk): more features
  or a richer model, still behind the same rules.
- Model drift: falling holdout performance or rising decline rates on live data.
- A fairness review that finds the account-age proxy unacceptable.
- A vendor service that beats ours on caught fraud per false alarm, at an acceptable risk.

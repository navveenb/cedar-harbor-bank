# ADR 0021: KYC: AI workflow with structured outputs, rules and people decide

Status: accepted · Checkpoint V6 · Course part 21 (Stage 8)

Course ADR-021. The document reader is SIMULATED; documents are SYNTHETIC; the issuer
check is a MOCK.

## 1. What problem are we solving?
New customers apply online with a photo of a driver's licence. People reading every
document do not scale to thousands of applications a day, but a wrong approval lets an
impostor open an account. The spec's failure segment: *"AI extracts the wrong identity."*

## 2. What constraints do we have?
- The Customer Identification Program requires verifying identity; the bank, not a
  model, is accountable for the decision.
- Identity documents may go only to a provider with zero data retention (ADR 0019).
- Models make confident mistakes. Confidence alone cannot be trusted.
- Applicants must get a fast answer when everything matches.

## 3. What alternatives exist?
- People read every document.
- **A workflow: the model reads into a fixed schema, rules check, people decide the rest**
  (chosen, step 2 on the AI ladder).
- An agent that decides which checks to run.
- The model reads and decides.
- A vendor identity-verification service.

## 4. Why did we choose this approach?
`app/ai/kyc.py`, fixed steps:
1. The model reads the document into **structured output**: five fields, each with a
   confidence. A noisy scan is "hard" and goes to the large model first.
2. A **schema check** rejects anything else: missing fields, wrong formats, or extra keys
   such as a `"decision"` the model was not asked for.
3. **Rules**: every confidence at least 0.90; name and date of birth equal to the
   application; the (mock) **issuer** confirms the document number belongs to that person;
   a synthetic watch list; age at least 18; not expired.
4. A rule approves only when everything passes. Everything else goes to the **review
   queue** (`kyc_reviews`) and a named person decides. A database CHECK refuses any
   decision not made by `rule:...` or `person:...`.

The issuer check is independent of the model: it catches a misread name (the small model
reading "ISSUING OFFICER NAME") and a forged licence that matches its application. Modes
`off`, `shadow` and `assist` (`CHB_KYC_AI_MODE`) take the reader from experiment to
production: in shadow it reads every document while people still decide, so its accuracy
is measured first.

## 5. What are we giving up?
- Some honest applicants wait for a person (a misread, a low confidence, a provider down).
- A review team to staff, with service levels of its own.
- A dependency on the issuer check; when it is unavailable, everything goes to people.
- Schema checks catch shape, not truth: the rules and the issuer check carry the weight.

## 6. What would make us reconsider?
- Shadow-mode accuracy that shows the reader is not good enough for any automation.
- Review queues growing faster than the team: tune routing to the large model first.
- New document types (passports, state IDs) with different layouts and checks.
- Guidance that sets explicit requirements for automated identity verification.

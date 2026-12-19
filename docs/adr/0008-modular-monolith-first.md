# ADR 0008: Application architecture: modular monolith first

Status: accepted · Checkpoint V1 · Course parts 8 and 10

Course ADR-008 (file 0001 at tags v1 to v5).

## 1. What problem are we solving?
Cedar Harbor Bank needs a first release that moves money correctly and that a
small team can understand, test and change quickly.

## 2. What constraints do we have?
- A small team and a small number of customers at Stage 1.
- Money movements must be atomic: a transfer and its ledger entries succeed or fail together.
- AI coding tools will write much of the code, so boundaries must be easy to review.

## 3. What alternatives exist?
- A modular monolith: one deployable app, with clear modules inside it.
- Microservices from day one (accounts, ledger, transfers as separate services).
- A "big ball of mud" monolith with no internal boundaries.

## 4. Why did we choose this approach?
- One process and one database give us real ACID transactions for transfers, with no sagas.
- Modules (`accounts`, `ledger`, `transfers`, `idempotency`, `reads`) only touch their own
  tables and call each other through functions, so a later split has clear seams.
- One thing to deploy, monitor and debug.

## 5. What are we giving up?
- Independent deployment and scaling of each module.
- Team autonomy: everyone ships in the same release train.
- A fault in one module can take down the whole app.

## 6. What would make us reconsider?
- Teams blocking each other on releases (Part 17).
- One module needing very different scaling or availability from the rest.
- A regulatory or security need to isolate a component (for example card data under PCI DSS).

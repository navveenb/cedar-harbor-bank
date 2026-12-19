# ADR 0022: Support assistant: RAG with retrieval permissions

Status: accepted · Checkpoint V6 · Course part 22 (Stage 9)

Course ADR-022. Embeddings, reranking and writing are SIMULATED; the documents are
SYNTHETIC (`app/ai/support_corpus.py`).

## 1. What problem are we solving?
Customers ask the same questions all day: a lost card, fees, limits, pending payments.
Some answers are in public pages, some in the customer's own letters, and some only in
staff runbooks that must never reach a customer. The spec's failure segment: *"The
assistant answers from a document the customer may not see."*

## 2. What constraints do we have?
- An answer must come from the bank's documents, not from the model's general knowledge.
- A customer may see public pages and their own documents only.
- Wrong answers about money cost more than a hand-over to a person.
- Cost per question must stay low; many questions repeat.

## 3. What alternatives exist?
- A model answers from what it learned in training (no retrieval).
- RAG over every document, then filter what the answer may show.
- **RAG with permissions applied before ranking, grounding checks and hand-over** (chosen,
  step 2 on the AI ladder).
- A fixed FAQ with search, no model.

## 4. Why did we choose this approach?
`app/ai/support.py`:
1. **Permissions first**: only passages this person may read become candidates. Nothing
   later (ranking, reranking, writing, caching) ever sees the others.
2. **Hybrid search**: BM25 keywords and vector similarity, fused by rank.
3. **Reranking**, then a **grounding threshold**: no passage good enough, no answer; a
   person takes the question (`support_handoffs`).
4. The writer composes from the kept passages only, with **citations**; a **grounding
   check** requires every sentence to appear in a passage it cites.
5. A **semantic cache** answers repeated public FAQ questions for the price of one
   embedding. Never cached: staff answers, answers using a customer's documents, questions
   about the asker's own account, questions with numbers.
6. The gateway refuses a question with a card number before any model sees it.

Ranking everything and filtering afterwards is the wrong architecture: the staff runbook
would be the top match for "What fraud score gets a card payment declined?"
(`test_an_answer_never_uses_a_document_the_customer_may_not_see`).

## 5. What are we giving up?
- More hand-overs: a strict grounding threshold sends borderline questions to people.
- Extractive answers read less naturally than a free-written answer.
- The vectors live in memory, rebuilt at start-up from documents in code; a real bank keeps
  them in a vector database (pgvector, for instance) and re-indexes on change.
- A semantic cache can match two questions that differ in a detail; the similarity bar is
  high and only public answers are cached.

## 6. What would make us reconsider?
- Measured answer quality (Part 29 evaluations) showing the threshold is too strict or loose.
- Documents with finer permissions (per product, per region): permission metadata per
  passage, still applied before ranking.
- Volume where the vector search needs an index (HNSW) rather than a scan.

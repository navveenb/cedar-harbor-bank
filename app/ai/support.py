"""The support assistant (V6, Part 22, ADR 0022): RAG with retrieval permissions.

Step 2 on the AI ladder: a workflow. For each question:

1. EMBED the question (SIMULATED embedding model, through the gateway).
2. SEMANTIC CACHE, for public FAQ questions only: a very similar question
   answered from public documents in the last day is answered again, free.
3. PERMISSIONS FIRST: only passages this person may read are candidates
   (public pages; their own letters; staff runbooks for staff). Everything
   after this step only ever sees allowed passages.
4. HYBRID SEARCH: keyword (BM25) and vector similarity, fused by rank.
5. RERANK the candidates (SIMULATED reranker) and keep only passages that
   answer the question well enough. None? Hand over to a person.
6. COMPOSE an answer from those passages only, with citations (SIMULATED LLM).
7. CHECK GROUNDING: every sentence must appear in a passage it cites.
   Anything unsupported, and the answer is not sent: a person takes over.

The vectors live in memory, rebuilt at start-up from the documents in code; a
real bank keeps them in a vector database (pgvector, for instance).
"""

from __future__ import annotations

import hashlib
import math
import re
from dataclasses import dataclass

import psycopg
from psycopg.types.json import Jsonb

from app.ai import models
from app.ai.gateway import AIGateway, AIUnavailable, PolicyViolation
from app.ai.support_corpus import CUSTOMER, DOCUMENTS, PUBLIC, STAFF, Document

DIMENSIONS = 256
GROUNDED_AT = 0.8        # reranker score a passage needs to be used in an answer
CACHE_SIMILARITY = 0.92  # cosine similarity for a semantic cache hit
CACHE_HOURS = 24
STOP_WORDS = set("""a an and are as at be before by can could do does for from get got has have how
i if in is it its me much many my of on or our per should so than that the their then there
this to too under up us was we what when where which who why will with within would you your
long stay send take need happen work use know tell want make go""".split())  # question filler
# What a simulated embedding treats as "the same idea". A real model learns this.
SYNONYMS = {"stolen": "lost", "missing": "lost", "misplaced": "lost", "freeze": "lock",
            "block": "lock", "blocked": "lock", "locking": "lock", "locked": "lock",
            "charge": "fee", "cost": "fee", "price": "fee", "pay": "payment", "paid": "payment",
            "maximum": "limit", "max": "limit", "declined": "decline", "pending": "hold",
            "held": "hold", "recognise": "dispute", "recognize": "dispute",
            "unauthorized": "dispute", "unauthorised": "dispute", "abroad": "currency",
            "foreign": "currency", "daily": "day"}
# A question about the asker's own account is never answered from, or stored in, the cache.
_FIRST_PERSON = re.compile(r"\b(i|me|my|mine|our|us)\b")
_ACCOUNT_WORDS = re.compile(r"\b(limits?|accounts?|balances?|letters?|plans?|statements?|fees?|"
                            r"disputes?|transactions?|payments?|transfers?)\b")


@dataclass(frozen=True)
class Asker:
    customer_id: str | None = None   # in production: from the signed-in session, never the body
    staff: bool = False


@dataclass(frozen=True)
class Passage:
    id: str
    doc: Document
    text: str
    terms: tuple[str, ...]


def terms(text: str) -> list[str]:
    words = re.findall(r"[a-z0-9]+", text.lower())
    singular = [w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w
                for w in words if w not in STOP_WORDS]
    return [w for w in singular if w not in STOP_WORDS]


def concepts(text: str) -> set[str]:
    return {SYNONYMS.get(t, t) for t in terms(text)}


def is_personal(question: str) -> bool:
    text = question.lower()
    return bool(re.search(r"\d", text) or (_FIRST_PERSON.search(text) and _ACCOUNT_WORDS.search(text)))


def may_read(asker: Asker, doc: Document) -> bool:
    if doc.visibility == PUBLIC:
        return True
    if doc.visibility == CUSTOMER:
        return asker.customer_id is not None and doc.customer_id == asker.customer_id
    return doc.visibility == STAFF and asker.staff


# ---------------------------------------------------------------- simulated models


def _embed(text: str) -> list[float]:
    """Hashing-trick embedding over concepts. Similar ideas land in the same buckets."""
    vector = [0.0] * DIMENSIONS
    for concept in sorted(concepts(text)):
        digest = hashlib.sha256(concept.encode()).digest()
        vector[int.from_bytes(digest[:4], "big") % DIMENSIONS] += 1.0 if digest[4] % 2 else -1.0
    norm = math.sqrt(sum(v * v for v in vector)) or 1.0
    return [round(v / norm, 4) for v in vector]


@models.task("support.embed", "embedding")
def _simulated_embedder(model, payload, faults):
    return {"vectors": [_embed(text) for text in payload["texts"]]}


@models.task("support.rerank", "reranker")
def _simulated_reranker(model, payload, faults):
    """Share of the question's ideas that a passage covers."""
    wanted = concepts(payload["question"]) or {""}
    scores = []
    for passage in payload["passages"]:
        scores.append(round(len(wanted & concepts(passage["text"])) / len(wanted), 3))
    return {"scores": scores}


@models.task("support.compose", "llm")
def _simulated_writer(model, payload, faults):
    """Picks the sentences that best match the question, each citing its passage."""
    wanted = concepts(payload["question"])
    scored = []
    for order, passage in enumerate(payload["passages"]):
        for index, sentence in enumerate(re.split(r"(?<=[.!?])\s+", passage["text"])):
            overlap = len(wanted & concepts(sentence))
            if overlap:
                scored.append((-overlap, (order, index), sentence, passage["id"]))
    chosen = sorted(sorted(scored)[:2], key=lambda item: item[1])  # best two, in reading order
    sentences = [{"text": text, "cites": [pid]} for _, _, text, pid in chosen]
    if "support_hallucinates" in faults and payload["passages"]:
        sentences.append({"text": "We also refund any fee within 90 days if you ask.",
                          "cites": [payload["passages"][0]["id"]]})
    return {"sentences": sentences}


# ---------------------------------------------------------------- the assistant


class SupportAssistant:
    def __init__(self, gateway: AIGateway, documents: list[Document] = DOCUMENTS) -> None:
        self.gateway = gateway
        self.passages = [Passage(f"{doc.id}#{n}", doc, text, tuple(terms(text)))
                         for doc in documents for n, text in enumerate(doc.text.split("\n\n"))]
        self.vectors: dict[str, list[float]] = {}
        for doc in documents:  # one embedding call per document, at start-up
            mine = [p for p in self.passages if p.doc.id == doc.id]
            data = "customer_documents" if doc.visibility == CUSTOMER else "bank_policy_text"
            result = gateway.call("support_assistant", "support.embed",
                                  {"texts": [p.text for p in mine]}, data_classes={data},
                                  ref=f"index:{doc.id}")
            self.vectors |= {p.id: v for p, v in zip(mine, result.output["vectors"])}
        self.document_frequency: dict[str, int] = {}
        for passage in self.passages:
            for term in set(passage.terms):
                self.document_frequency[term] = self.document_frequency.get(term, 0) + 1
        self.average_length = sum(len(p.terms) for p in self.passages) / len(self.passages)

    # -- retrieval

    def search(self, asker: Asker, question: str, question_vector: list[float],
               k: int = 5) -> list[Passage]:
        """Hybrid search over the passages this person may read. Permissions come FIRST."""
        allowed = [p for p in self.passages if may_read(asker, p.doc)]
        return self._hybrid(allowed, question, question_vector, k)

    def search_ignoring_permissions(self, question: str, k: int = 5) -> list[Passage]:
        """THE WRONG ARCHITECTURE, kept for the demo and the test: rank everything."""
        return self._hybrid(self.passages, question, _embed(question), k)

    def _hybrid(self, passages, question, question_vector, k) -> list[Passage]:
        keyword = sorted(passages, key=lambda p: -self._bm25(p, terms(question)))
        vector = sorted(passages, key=lambda p: -_cosine(self.vectors[p.id], question_vector))
        fused: dict[str, float] = {}
        for ranking in (keyword, vector):  # reciprocal rank fusion
            for rank, passage in enumerate(ranking, start=1):
                fused[passage.id] = fused.get(passage.id, 0.0) + 1 / (60 + rank)
        by_id = {p.id: p for p in passages}
        return [by_id[pid] for pid in sorted(fused, key=lambda pid: -fused[pid])[:k]]

    def _bm25(self, passage: Passage, query: list[str], k1: float = 1.2, b: float = 0.75) -> float:
        n, score = len(self.passages), 0.0
        for term in set(query):
            tf = passage.terms.count(term)
            if tf:
                df = self.document_frequency.get(term, 0)
                idf = math.log(1 + (n - df + 0.5) / (df + 0.5))
                score += idf * tf * (k1 + 1) / (
                    tf + k1 * (1 - b + b * len(passage.terms) / self.average_length))
        return score

    # -- answering

    def ask(self, conn: psycopg.Connection, asker: Asker, question: str) -> dict:
        spent, steps = 0, []

        def call(task, payload, data, difficulty="easy"):
            nonlocal spent
            result = self.gateway.call("support_assistant", task, payload, data_classes=data,
                                       difficulty=difficulty, ref="support")
            spent += result.spent_usd_micros
            steps.append(f"{task.split('.')[1]}:{result.model}")
            return result.output

        cacheable = not asker.staff and not is_personal(question)
        try:
            vector = call("support.embed", {"texts": [question]}, {"customer_question"})["vectors"][0]
            if cacheable:
                cached = _cache_lookup(conn, vector)
                if cached:
                    return cached | {"cache": "hit", "usd_micros": spent, "steps": steps}
            candidates = self.search(asker, question, vector)
            data = {"customer_question"} | {
                "customer_documents" if p.doc.visibility == CUSTOMER else "bank_policy_text"
                for p in candidates}
            scores = call("support.rerank", {"question": question, "passages": [
                {"id": p.id, "title": p.doc.title, "text": p.text} for p in candidates]},
                data)["scores"]
            ranked = sorted(zip(scores, candidates), key=lambda item: -item[0])
            grounded = [p for score, p in ranked if score >= GROUNDED_AT][:2]
            if not grounded:
                return self._hand_over(conn, asker, question, "No source answers this well enough",
                                       spent, steps)
            draft = call("support.compose", {"question": question, "passages": [
                {"id": p.id, "text": p.text} for p in grounded]}, data)
        except PolicyViolation as exc:
            return self._hand_over(conn, asker, question, f"Not sent to a model: {exc}", spent, steps)
        except AIUnavailable:
            return self._hand_over(conn, asker, question, "The assistant is unavailable", spent, steps)

        problem = grounding_problem(draft, {p.id: p for p in grounded})
        if problem:
            return self._hand_over(conn, asker, question, problem, spent, steps)
        cited = sorted({pid for s in draft["sentences"] for pid in s["cites"]})
        by_id = {p.id: p for p in grounded}
        answer = {"answered": True, "handed_over": False,
                  "answer": " ".join(s["text"] for s in draft["sentences"]),
                  "citations": [{"passage": pid, "title": by_id[pid].doc.title} for pid in cited]}
        public_only = all(by_id[pid].doc.visibility == PUBLIC for pid in cited)
        if cacheable and public_only:
            conn.execute("INSERT INTO support_answer_cache (question, embedding, answer)"
                         " VALUES (%s, %s, %s)", (question[:500], Jsonb(vector), Jsonb(answer)))
        cache = "miss" if cacheable and public_only else "not_eligible"
        return answer | {"cache": cache, "usd_micros": spent, "steps": steps}

    def _hand_over(self, conn, asker, question, reason, spent, steps) -> dict:
        safe_question = re.sub(r"\d[\d -]{10,}\d", "[number removed]", question)[:500]
        conn.execute("INSERT INTO support_handoffs (customer_id, question, reason) VALUES (%s, %s, %s)",
                     (asker.customer_id, safe_question, reason))
        return {"answered": False, "handed_over": True, "reason": reason,
                "answer": "I can't answer that reliably. I've passed your question to a person"
                          " on our team, who will reply in this chat.",
                "citations": [], "cache": "not_eligible", "usd_micros": spent, "steps": steps}


def grounding_problem(draft: dict, sources: dict[str, Passage]) -> str | None:
    """Every sentence must cite a retrieved passage and appear in it, word for word."""
    sentences = draft.get("sentences") if isinstance(draft, dict) else None
    if not sentences:
        return "The draft answer was empty"
    for sentence in sentences:
        cites = sentence.get("cites") or []
        if not cites or any(pid not in sources for pid in cites):
            return "The draft answer cites a source that was not retrieved"
        if not any(_squash(sentence["text"]) in _squash(sources[pid].text) for pid in cites):
            return "The draft answer says something its sources do not support"
    return None


def _cache_lookup(conn: psycopg.Connection, vector: list[float]) -> dict | None:
    rows = conn.execute(
        "SELECT question, embedding, answer FROM support_answer_cache"
        " WHERE created_at > now() - make_interval(hours => %s) ORDER BY id DESC LIMIT 500",
        (CACHE_HOURS,)).fetchall()
    best = max(rows, key=lambda r: _cosine(r["embedding"], vector), default=None)
    if best and _cosine(best["embedding"], vector) >= CACHE_SIMILARITY:
        return best["answer"] | {"cached_question": best["question"]}
    return None


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    norm = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b))
    return dot / norm if norm else 0.0


def _squash(text: str) -> str:
    return " ".join(text.split()).lower()


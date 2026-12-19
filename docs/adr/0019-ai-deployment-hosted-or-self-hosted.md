# ADR 0019: AI deployment: hosted API or self-hosted model

Status: accepted · Checkpoint V6 · Course part 19

Course ADR-019. Everything AI in this repo is SIMULATED (`app/ai/models.py`); prices,
energy and latency are illustrative numbers, not measurements of any product.

## 1. What problem are we solving?
Four use cases now need models: fraud scoring (Part 20), KYC document reading (21), the
support assistant (22) and dispute case preparation (23). Each team could call whatever
model it likes, wherever it runs. We need to decide where models run, and how every call
is controlled, limited, logged and paid for.

## 2. What constraints do we have?
- **Data.** Identity documents, customer letters and case facts are customer information
  under GLBA. They may only go to a provider that does not keep or train on prompts.
  Some data never goes into any prompt: full card numbers, social security numbers.
- **Latency.** A card authorisation must answer in milliseconds: the fraud score gets 50 ms.
  A support answer can take seconds; a dispute case file can take minutes.
- **Availability.** A provider outage must not stop card payments or account opening.
- **Cost and energy.** High-volume calls (fraud, embeddings) must cost almost nothing each;
  hard tasks are rare and can cost more. Both are measured per call.
- **Vendor risk.** A hosted model is a third party; the interagency guidance on third-party
  risk applies (see the regulatory companion).

## 3. What alternatives exist?
- Hosted APIs only (every call to a vendor).
- Self-hosted only (our own GPU cluster runs every model, large ones included).
- **A mix, behind one gateway** (chosen).
- No gateway: each team calls models directly with its own SDK and keys.
- Buy a gateway product instead of writing a module.

## 4. Why did we choose this approach?
**Where models run** (`MODELS`, `PROVIDERS`):

| Model | Runs | Used for | Why there |
|---|---|---|---|
| `fraud-lr-v1` classifier | self-hosted | fraud score | 3 ms, every card payment, no data leaves |
| `sim-embed-1`, `sim-rerank-1` | self-hosted | support search | high volume, cheap, sees customer letters |
| `sim-small-1` | self-hosted | easy KYC reads, support answers, summaries | about 1/20 of the large model's price |
| `sim-large-1` | hosted-a (zero data retention contract) | hard documents, disputes | better on hard inputs |
| `sim-large-b` | hosted-b (keeps prompts 30 days) | fallback when hosted-a is down | only for data allowed to go there |

**One gateway for every call** (`app/ai/gateway.py`). Per use case, a policy says which
data classes may be sent, which models in which order for easy and hard work, token and
cost limits per call and per day, a timeout, and the no-AI path ("rules" or "person"). The
gateway refuses what the policy does not allow before any model sees it, routes by
difficulty, skips providers that may not see the data, falls back on outage or timeout,
and logs every attempt (`ai_calls`: tokens, cost, energy, latency, outcome and a prompt
hash, never the prompt). Tests: `tests/test_ai_gateway.py`.

Green prompting starts at the platform: compact prompts, capped output tokens, the small
model first, a semantic cache for public questions (ADR 0022), and energy logged per call.

## 5. What are we giving up?
- A GPU cluster to run, patch and size, for the self-hosted models.
- The gateway is on the critical path of every AI call. Here it is a module inside the
  monolith (no network hop); at scale it becomes a service, with its own availability target.
- A second hosted provider only helps for data it may see: hard identity documents have no
  AI fallback and go to a person when hosted-a is down.
- The worst-case cost check is conservative: it reserves the maximum output tokens.
- Timed-out calls are still billed: fallback costs money (retry amplification, Part 24).

## 6. What would make us reconsider?
- Cost per successful task (Part 24) showing a self-hosted large model is cheaper at our
  volume, or a hosted small model is cheaper than our cluster.
- A provider offering zero retention in our region for the fallback too.
- A latency target the hosted model cannot meet, or a regulator's view on where customer
  data may be processed.
- The small model's success rate on easy work falling below what the policy assumes.

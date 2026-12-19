# Payday load test plan (V8, Part 30)

> Illustrative. The workload numbers are Part 4's; the simulator runs a scaled-down version
> on one machine, so its results describe that machine, not production.

## Why payday

At 9 AM on payday, salaries land and customers do two things at once: check their balance
and move money. Part 4's workload model puts national scale (50 million customers) at about
6,944 requests per second on average and 69,444 at a tenfold peak. Payday morning is that
peak. Capstone 1 (Part 33) adds a partner outage and replication lag on top.

## What we test

| Item | Value |
|---|---|
| Traffic mix | 45% balance reads, 35% transfers, 20% history reads (`--profile payday`) |
| Shape | Ramp in four equal steps to the target arrival rate, a few minutes each in a real test (seconds in the lab) |
| Arrival model | Open: requests arrive on schedule whether or not earlier ones have answered, as customers do |
| Data | Synthetic customers with history; at least as many accounts as the stage's active users |
| Target | Production: the stage's peak (Part 4) plus headroom. Lab: one app instance, 160 requests/s |

## Pass criteria (per step)

- The bank keeps up: at least 95% of the target rate answered.
- Server errors (5xx and no answer) at or under 0.1%.
- Move money p99 under 2 s; balance p99 under 300 ms (Part 3's targets).
- The business checks stay clean during and after: no unbalanced transactions, no
  difference between what we confirmed and what we moved, no stuck payments.

## What we watch

Database CPU and lock waits, connection pool waits (503s), the payment queue depth and
dead letters, replica lag, cache hit ratio, AI gateway latency and cost (fraud scores on
card payments), and the error budget burn rate on `/ops/status`.

## Stress: find the breaking point

After the ramp, raise the rate a quarter at a time until a step fails, and write down which
signal failed first. That signal is the next bottleneck; the number tells how much headroom
the stage has. In the lab, one uvicorn process on a shared 4 vCPU machine broke between
195 and 244 requests per second in two runs: first it no longer kept up with the
arrival rate, and p99 rose with the queue.

## Stop rules

Stop the test at once if a business check fails (money wrong), if it runs against anything
but its own environment, or if the error budget of a shared dependency starts burning.

## What the test costs

Count it: CPU-seconds, energy and carbon of the run (`scripts/load_lab.py` prints them),
and the cloud bill of the test environment. Run the full test before payday releases and
after capacity changes, not on every commit; the performance smoke in the gates covers
every commit.

## Run it

```bash
python3 -m scripts.load_lab                         # ramp to 160/s, then stress, about 40 s
CHB_API_KEY=... python3 -m scripts.load --ramp 160 --profile payday --base-url http://127.0.0.1:8000
CHB_API_KEY=... python3 -m scripts.load --stress --start-rps 80 --base-url http://127.0.0.1:8000
```

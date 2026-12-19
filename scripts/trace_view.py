"""Print a trace as a waterfall, from the spans file (V7, Part 31).

    python3 -m scripts.trace_view /tmp/chb-traces.jsonl             # the latest traces
    python3 -m scripts.trace_view /tmp/chb-traces.jsonl TRACE_ID    # one trace

Every process (bank API, worker, rail gateway) appends its finished spans to
the file named by CHB_TRACES_PATH. In production a collector receives them
(OTLP) and a tracing backend (Jaeger, Grafana Tempo, a vendor) draws this.
"""

from __future__ import annotations

import argparse

from telemetry.tracing import read_spans, waterfall


def main() -> None:
    parser = argparse.ArgumentParser(description="Show traces from a spans file")
    parser.add_argument("path")
    parser.add_argument("trace_id", nargs="?")
    parser.add_argument("--last", type=int, default=5, help="how many recent traces to list")
    args = parser.parse_args()
    spans = read_spans(args.path)
    if args.trace_id:
        print("\n".join(waterfall(spans, args.trace_id)))
        return
    roots = [s for s in spans if s["parent_span_id"] is None]
    for root in sorted(roots, key=lambda s: s["start_ns"])[-args.last:]:
        services = sorted({s["service"] for s in spans if s["trace_id"] == root["trace_id"]})
        count = sum(1 for s in spans if s["trace_id"] == root["trace_id"])
        print(f"{root['trace_id']}  {root['name']:<40} {count:>3} spans  {', '.join(services)}")


if __name__ == "__main__":
    main()

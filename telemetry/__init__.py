"""Shared observability library (V7, Part 31): traces and metrics.

Both the bank (``app``) and the rail gateway (``services.rail_gateway``) use
it, the way teams share a platform library. It imports nothing from either,
so the gateway still imports nothing from the bank.

No OpenTelemetry or Prometheus package is installed in this repo (it adds no
packages). These two small modules follow the same models, so the mapping is
one to one: see the docstrings and docs/observability/README.md.
"""

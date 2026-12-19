"""Rail gateway: the payment rail adapter, extracted from the bank (V5, ADR 0017).

A separate service with its own process, its own data (schema ``rail_gateway``;
its own database in production) and a versioned HTTP API. It imports nothing
from the bank's ``app`` package: tests/test_architecture.py checks that.
Everything behind it is a MOCK payment network.
"""

"""Request and response models. Validation happens here, at the edge."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

ACCOUNT_ID_PATTERN = r"^acc_[a-z0-9_]{1,40}$"
MAX_TRANSFER_CENTS = 100_000_000  # $1,000,000.00 per transfer in the simulator

AccountId = Annotated[str, StringConstraints(pattern=ACCOUNT_ID_PATTERN)]
# strict=True: 1050 is accepted, 10.50 and "1050" are rejected. Money is never a float.
PositiveCents = Annotated[int, Field(strict=True, gt=0, le=MAX_TRANSFER_CENTS)]
Description = Annotated[str, StringConstraints(max_length=140, pattern=r"^[^\x00-\x1f\x7f]*$")]


class TransferRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    from_account_id: AccountId
    to_account_id: AccountId
    amount_cents: PositiveCents
    description: Description = ""

    @model_validator(mode="after")
    def _different_accounts(self) -> "TransferRequest":
        if self.from_account_id == self.to_account_id:
            raise ValueError("from_account_id and to_account_id must differ")
        return self


class TransferResponse(BaseModel):
    transfer_id: int
    status: str
    from_account_id: str
    to_account_id: str
    amount_cents: int
    currency: str
    description: str
    created_at: datetime


class BalanceResponse(BaseModel):
    account_id: str
    currency: str
    posted_cents: int
    pending_cents: int
    available_cents: int


class HistoryEntry(BaseModel):
    entry_id: int
    transaction_id: int
    kind: str
    layer: str
    amount_cents: int
    description: str
    created_at: datetime


class HistoryResponse(BaseModel):
    account_id: str
    entries: list[HistoryEntry]
    next_before: int | None = Field(
        description="Pass as ?before= to get the next (older) page; null when done."
    )

"""Validated requests exchanged by the parts of Spectra."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class CommitImportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    idempotency_key: str
    transactions: list[dict[str, Any]]
    learning_feedback: list[dict[str, Any]] = Field(default_factory=list)
    merchant_mappings: dict[str, str] = Field(default_factory=dict)
    overrides: dict[str, dict[str, str]] = Field(default_factory=dict)
    existing_transfer_updates: list[dict[str, Any]] = Field(default_factory=list)
    account_links: dict[str, str] = Field(default_factory=dict)
    import_format: dict[str, str] = Field(default_factory=dict)
    statement_dates: dict[str, str] = Field(default_factory=dict)


class CategorizeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    transactions: list[dict[str, Any]]
    categories: list[str] = Field(default_factory=list)
    provider: str = "local"
    base_currency: str = "EUR"
    training_data: list[dict[str, str]] = Field(default_factory=list)
    merchant_categories: dict[str, str] = Field(default_factory=dict)


class FxConvertRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    amount: str
    from_currency: str
    to_currency: str
    rate_date: str
    persist_rate: bool = True

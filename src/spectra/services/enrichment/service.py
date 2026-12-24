"""Categorization providers and exchange rates."""

from __future__ import annotations

import logging
from typing import Any

from spectra.ai import CategorisedTransaction, categorise
from spectra.config import Settings
from spectra.fx import ConversionResult, FXConversionError, convert_currency_result
from spectra.local_categorizer import categorise_local
from spectra.ml_classifier import train_classifier
from spectra.services.contracts import CategorizeRequest, FxConvertRequest
from spectra.services.enrichment.storage import FXRateCache
from spectra.services.errors import ServiceUnavailable

logger = logging.getLogger("spectra.services.enrichment")


class Enrichment:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def categorize(self, request: CategorizeRequest) -> list[CategorisedTransaction]:
        settings = self._settings
        provider = str(request.provider or "local").strip().lower()
        if provider != "local" and provider != settings.ai_provider:
            # The configuration is authoritative: a caller may always fall
            # back to local, but can never opt statement data into a cloud provider.
            logger.warning("Rejected a cloud categorization request that is not enabled")
            raise ServiceUnavailable("The requested categorization provider is not enabled")
        if not (provider == "local" or settings.provider_ready):
            raise ServiceUnavailable("The categorization provider has no API key")
        sources: list[dict[str, Any]] = [dict(row) for row in request.transactions]
        try:
            if provider == "local":
                return categorise_local(
                    sources,
                    merchant_db=request.merchant_categories,
                    ml_classifier=train_classifier(request.training_data),
                )
            openai = provider == "openai"
            return categorise(
                sources,
                request.categories,
                provider=provider,
                api_key=settings.openai_api_key if openai else settings.gemini_api_key,
                model=settings.openai_model if openai else settings.gemini_model,
                base_currency=request.base_currency,
            )
        except Exception as exc:
            # Avoid logging statement rows or model output.
            logger.warning("Categorization failed (%s)", type(exc).__name__)
            raise ServiceUnavailable("The transactions could not be categorized. Try again.") from exc

    def convert(self, request: FxConvertRequest) -> ConversionResult:
        """Convert with a verified rate, or raise ``FXConversionError``."""
        cache = None
        try:
            if request.persist_rate:
                cache = FXRateCache(self._settings.fx_db_path)
            return convert_currency_result(
                request.amount, request.from_currency, request.to_currency, request.rate_date,
                rate_store=cache,
            )
        except (FXConversionError, ValueError):
            raise
        except Exception as exc:
            logger.warning("FX conversion failed (%s)", type(exc).__name__)
            raise ServiceUnavailable("Exchange rates are unavailable. Try again.") from exc
        finally:
            if cache is not None:
                cache.close()

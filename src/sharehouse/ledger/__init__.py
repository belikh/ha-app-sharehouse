"""ShareHouse Financial Ledger, Splitting, Proration, Debt Simplification & PDF Package."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sharehouse.ledger.service import LedgerService
from sharehouse.ledger.settlement_pdf import PdfRenderer

if TYPE_CHECKING:
    from sharehouse.config import RuntimeOptions
    from sharehouse.contracts import ServiceRegistry


def register_services(registry: ServiceRegistry, options: RuntimeOptions) -> None:
    """Register LedgerService and ReportLab PdfRenderer on the shared ServiceRegistry."""
    _ = options
    registry.ledger = LedgerService(registry=registry)
    registry.pdf_renderer = PdfRenderer(semaphore=registry.ocr_pdf_semaphore)


__all__ = ["LedgerService", "PdfRenderer", "register_services"]

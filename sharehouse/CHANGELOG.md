# Changelog

## 1.0.1

- Build multi-arch `frontend-builder` stage natively on `$BUILDPLATFORM` to eliminate QEMU `linux/arm64` emulation hangs during container builds.

## 1.0.0

- Initial release of the ShareHouse Home Assistant App.
- Double-entry 64-bit integer minor-unit ledger (`1010`–`5190`), occupancy proration, Hamilton rounding, and move-out settlement PDFs.
- Multi-channel email ingestion and 4-stage cascading bill parser with fail-closed local reversible PII redaction gateway.
- Provider-agnostic Australian `BankTransactionEvent` bus with Up Bank API v1, OFX/QFX/CSV/PDF imports, DKIM bank alerts, and `PRIVATE_QUARANTINE`.
- Dual-listener isolation (`:8099` HA Ingress + opt-in `:8098` External Portal + Phase 2 `:8097` HACS Companion), 4-role RBAC, AES-256-GCM `/data/vault.db`, and hash-chained `audit_events`.

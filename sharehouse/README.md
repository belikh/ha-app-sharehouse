# ShareHouse Home Assistant App

Local-first share house management for Home Assistant: automated email bill parsing, double-entry expense splitting, Australian banking reconciliation, and peer household operations.

## Highlights

- **8/8 Home Assistant Security Rating**: Ingress-first (`panel_admin: false`), custom AppArmor confinement, S6-Overlay v3 non-root runtime (`sharehouse:sharehouse`), and AES-256-GCM `/data/vault.db`.
- **64-Bit Integer Double-Entry Ledger**: Zero floating-point currency math (`*_cents`), arrears protection, occupancy proration, and Hamilton rounding.
- **Australian Banking & Privacy Quarantine**: Native Up Bank API v1, OFX/QFX/CSV/PDF imports, DKIM-verified alerts, and fail-closed `PRIVATE_QUARANTINE` on mixed accounts.
- **Peer Household Ops**: Fair rotating chores, shared consumables synced with `todo.*`, house rules, polls, calendar, and low-tech email digests.

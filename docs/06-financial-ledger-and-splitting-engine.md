# Double-Entry Financial Ledger, Splitting & Settlement Engine

> **Document Scope**: Features **F17** (Double-Entry Ledger & Arrears Anti-Double-Counting) and **F18** (Occupancy Proration, Hamilton Rounding & Settlements).
> **Cross-Module Contracts**: Conforms strictly to `PROJECT.md` **Contract #1** (HA App Identity & RBAC), **Contract #2** (`ExtractedBill`), **Contract #3** (`BankTransactionEvent`), **Contract #4** (Financial Ledger & Splitting Invariants), **Contract #5** (HA Events, MQTT & Actionable Notifications), and **Contract #6** (Documentation Quality & Verified Citations).
> **Machine-Readable Specifications**: [bill-extraction.schema.json](../specs/bill-extraction.schema.json) · [bank-transaction-event.schema.json](../specs/bank-transaction-event.schema.json) · [schema.sql](../specs/schema.sql) · [openapi.yaml](../specs/openapi.yaml)

---

## 1. Architectural Principles & Financial Invariants

Shared housing disputes are empirically dominated by financial opacity and unfairness. A Nationwide UK survey of over 2,000 shared-housing residents found that **83%** experience housemate disagreements, driven by **cleaning (60%)**, **food/shared supplies (33%)**, **bills (30%)**, and **money (18%)** ([Nationwide UK Shared Housing Study](https://www.nationwide.co.uk/media/news/house-share-from-hell-brits-reveal-lack-of-sharing-leads-to-housemate-squabbles); [Shelter England Shared Housing Problems](https://england.shelter.org.uk/housing_advice/private_renting/shared_housing_problems); [UCSC Housemate Conflict Guide](https://communityrentals.ucsc.edu/living/housemate-conflict/)). Smart-home and multi-occupant research ([ACM CSCW 2024](https://arxiv.org/html/2409.09363v2); [Aalborg University 2025](https://vbn.aau.dk/en/publications/unpacking-creepiness-a-study-on-smart-home-sensor-surveillance/)) further shows that peer trust collapses when one resident holds opaque administrative power over shared expenses.

ShareHouse eliminates head-tenant markup suspicion, rounding drift, arrears double-billing, and move-out bond drama through five non-negotiable financial invariants (**Contract #4**):

1. **64-Bit Signed Integer Minor Units (`*_cents`), Zero IEEE 754 Floats**: Every monetary value across SQLite (`/data/sharehouse.db`), FastAPI, and domain logic is stored and computed strictly as a 64-bit signed integer (`INTEGER` in SQLite, `BIGINT` in optional PostgreSQL) in minor currency units (`±9,223,372,036,854,775,807`). IEEE 754 `float`/`REAL` is strictly forbidden for currency. Display formatting consults the ISO 4217 minor-unit exponent (`2` for `AUD`/`USD`/`EUR`/`GBP`/`CHF`/`NZD`, `0` for `JPY`/`KRW`, `3` for `KWD`/`BHD`). This mirrors Up Bank API v1's native 64-bit integer `valueInBaseUnits` field ([Up Bank API Docs](https://developer.up.com.au/)).
2. **Immutable Double-Entry Bookkeeping**: Every financial state change posts a sealed `JournalEntry` containing two or more single-sided positive `LedgerLine` rows enforcing `SUM(debit_cents) == SUM(credit_cents)` at **both** application and SQLite database trigger layers. Posted entries are never `UPDATE`d or `DELETE`d; amendments atomically post a reversing entry plus a replacement entry.
3. **Arrears Anti-Double-Counting**: Bills separate `previous_balance_cents`, `payments_received_cents`, `new_charges_cents`, `adjustments_credits_cents`, and `total_amount_due_cents`. The default splittable principal is strictly `new_charges_cents + adjustments_credits_cents` — never blindly `total_amount_due_cents`.
4. **Zero-Bias Hamilton (Largest Remainder) Cent Allocation**: Every split preserves exact integer sum (`SUM(share_cents) == principal_cents`) using exact integer/rational arithmetic and a persisted per-resident `cent_debt_micro_units` rotating tie-breaker guaranteeing **0-cent** long-run bias across **tied remainders** (including all equal splits and identical-weight subsets) while faithfully preserving Hamilton's primary largest-remainder criterion on strictly unequal remainders.
5. **Day-by-Day Occupancy Proration with Explicit Vacancy Policy**: Mid-cycle move-ins, move-outs, and empty-room gaps are prorated day-by-day across inclusive `[period_start, period_end]` under an explicit house-configured policy (`absorb_by_active`, `charge_house_fund`, or `charge_landlord`).

---

## 2. Immutable Double-Entry Ledger Architecture (F17)

### 2.1 Share-House Chart of Accounts (CoA)

Inspired by production open-source double-entry systems ([Firefly III](https://www.firefly-iii.org/)) adapted specifically for co-living governance, every account carries a numeric `code`, `account_type`, `normal_balance` (`DEBIT` | `CREDIT`), and optional `subledger_scope` (`NONE` | `RESIDENT` | `VENDOR` | `BANK_ACCOUNT`):

| Code | Account Name | Type | Normal Balance | Subledger Scope | Share-House Role & Accounting Semantics |
|---|---|---|---|---|---|
| `1010` | **House Bank Account — Operating** | `ASSET` | `DEBIT` | `BANK_ACCOUNT` | Dedicated house account (e.g., Up Everyday, Up Essentials Saver, 2Up) or virtual House Pool balance on a quarantined mixed account. |
| `1020` | **House Kitty / Petty Cash Fund** | `ASSET` | `DEBIT` | `NONE` | Physical cash jar or dedicated Up Saver sub-account reserved for shared consumables and kitty-funded vacancy absorption. |
| `1100` | **Resident Receivables** | `ASSET` | `DEBIT` | `RESIDENT` | Operational running balance per resident (`1100:<resident_id>`). **Positive (`> 0`)** = resident owes house; **Negative (`< 0`)** = house owes resident (overpayment, solar credit, or autopay reimbursement). |
| `1200` | **Landlord / Property Manager Receivable** | `ASSET` | `DEBIT` | `NONE` | Amounts owed by the landlord (e.g., vacant-room share under `charge_landlord` policy or approved emergency repairs fronted by tenants). |
| `1300` | **Security Bonds Lodged Externally** | `ASSET` | `DEBIT` | `RESIDENT` | Bond principal held by a statutory bond authority (e.g., NSW RBO, VIC RTBA, QLD RTA) or agent trust; offsets `2200`. |
| `2010` | **Vendor Payables** | `LIABILITY` | `CREDIT` | `VENDOR` | Approved unpaid utility/service invoices owed to external vendors (Origin Energy, Sydney Water, Aussie Broadband). |
| `2020` | **Landlord Payable — Rent** | `LIABILITY` | `CREDIT` | `NONE` | Accrued periodic rent collected/due to landlord or real estate agency. |
| `2200` | **Security Bonds Held (Ring-Fenced)** | `LIABILITY` | `CREDIT` | `RESIDENT` | Per-resident bond liability (`2200:<resident_id>`). **Strictly ring-fenced** from operational `1100` receivables until Move-Out Final Settlement. |
| `2300` | **Prepaid Rent & Advance Deposits** | `LIABILITY` | `CREDIT` | `RESIDENT` | Rent paid in advance (e.g., 2 weeks upfront at lease start), applied automatically during final tenancy proration. |
| `2400` | **Accrued Unbilled Utilities Holdback** | `LIABILITY` | `CREDIT` | `RESIDENT` | Optional temporary holdback retained at move-out until actual utility invoices arrive and final true-up completes. |
| `3010` | **Opening Balance Equity** | `EQUITY` | `CREDIT` | `NONE` | Used once during onboarding migration (importing initial bank balances, existing IOUs, and lodged bonds). |
| `3020` | **House Kitty Retained Reserve** | `EQUITY` | `CREDIT` | `NONE` | Unspent equity of the pooled House Kitty (`contributions - kitty spend - kitty vacancy absorption`). Matches `1020` when fully collected. |
| `3900` | **Settlement & Rounding Clearing** | `EQUITY` | `CREDIT` | `NONE` | Transient clearing account for external FX conversion spread (`fx_clearing_delta_cents`) and bank-fee conversions (never used for Hamilton splits). |
| `4010` | **Solar Feed-In & Utility Rebate Credits** | `REVENUE_CREDIT` | `CREDIT` | `VENDOR` | Net-negative solar feed-in tariff bills, government energy rebates, and vendor refund credit notes. |
| `4900` | **Expense Allocation Recovery (Contra-Expense)** | `REVENUE_CREDIT` | `CREDIT` | `NONE` | Offsets gross `5xxx` expenses when allocated to `1100:<resident_id>`, `3020`, or `1200`. Preserves gross historical spend on `5xxx` for analytics/Energy Dashboard while enforcing **`SUM(5xxx) - SUM(4xxx) == 0`** (explicitly `SUM(5xxx) - (SUM(4010) + SUM(4900)) == 0`, accounting for both `4900` allocations and `4010` Solar Feed-In / Rebate `CREDIT_NOTE` postings) when 100% allocated. |
| `5010` | **Expense — Electricity** | `EXPENSE` | `DEBIT` | `VENDOR` | Gross electricity charges (`ExtractedBill.category = "electricity"`). |
| `5020` | **Expense — Gas** | `EXPENSE` | `DEBIT` | `VENDOR` | Gross gas charges (`category = "gas"`). |
| `5030` | **Expense — Water & Sewerage** | `EXPENSE` | `DEBIT` | `VENDOR` | Gross water/sewerage charges (`category = "water"`, typically GST-free in AU). |
| `5040` | **Expense — Internet & Telecom** | `EXPENSE` | `DEBIT` | `VENDOR` | Gross internet/NBN charges (`category = "internet"`). |
| `5050` | **Expense — Rent** | `EXPENSE` | `DEBIT` | `NONE` | Scheduled periodic rent (`category = "rent"`). |
| `5060` | **Expense — Council Rates & Strata** | `EXPENSE` | `DEBIT` | `VENDOR` | Council rates/strata (`category = "council_rates"`, typically GST-free in AU). |
| `5070` | **Expense — Insurance** | `EXPENSE` | `DEBIT` | `VENDOR` | Shared contents insurance (`category = "insurance"`). |
| `5080` | **Expense — Streaming & Subscriptions** | `EXPENSE` | `DEBIT` | `VENDOR` | Shared streaming/subscriptions (`category = "streaming"`). |
| `5090` | **Expense — Shared Consumables** | `EXPENSE` | `DEBIT` | `NONE` | Toilet paper, detergent, pantry staples (`category = "consumables"`). |
| `5100` | **Expense — Maintenance & Repairs** | `EXPENSE` | `DEBIT` | `NONE` | Shared minor repairs/maintenance. |
| `5110` | **Expense — Vacancy Absorption** | `EXPENSE` | `DEBIT` | `NONE` | Explicit visibility into unoccupied-room utility costs absorbed by the House Fund under `charge_house_fund`: debited ONLY for the vacant-room portion while occupied charges debit `5010`–`5080`, preserving `SUM(5xxx) == SUM(4xxx)` with zero double-counting (§2.3 #6). |
| `5120` | **Expense — Late Fees & Interest** | `EXPENSE` | `DEBIT` | `VENDOR` | Overdue penalty/interest charges separated from base consumption so `$/kWh` metrics stay clean. |
| `5190` | **Expense — Other Shared Costs** | `EXPENSE` | `DEBIT` | `NONE` | Catch-all (`category = "other"`). |

### 2.2 `JournalEntry`, `LedgerLine`, Dual-Layer Balance Enforcement & Immutability Triggers

- **`journal_entries`**: `id`, `entry_number` (monotonic gap-free sequence per house), `entry_type` (`BILL_POST` | `BILL_REVERSAL` | `CREDIT_NOTE` | `PAYMENT_INFLOW` | `VENDOR_PAYMENT` | `PEER_SETTLEMENT` | `KITTY_CONTRIBUTION` | `KITTY_SPEND` | `BOND_LODGE` | `BOND_REFUND` | `HOLDBACK_RESERVE` | `HOLDBACK_TRUEUP` | `ADJUSTMENT` | `OPENING_BALANCE`), `is_posted` (`INTEGER NOT NULL DEFAULT 0 CHECK (is_posted IN (0, 1))`, `0` → `1` two-phase commit guard), `reverses_entry_id` (nullable FK with `CHECK (reverses_entry_id IS NULL OR reverses_entry_id != id)` preventing self-reversal and unique partial index ensuring any sealed entry can be reversed at most once), `bill_id`, `bank_tx_event_id`, `idempotency_key` (`UNIQUE`, e.g., `bill_post:<bill_id>:v1`, `bank_tx:<event_id>`, `bill_rev:<orig_entry_id>`), `currency`, `effective_date`, `posted_at_utc`, `created_by_ha_user_id` (strictly bound to Ingress `X-Remote-User-Id` per [HA Ingress Guide](https://contributors.home-assistant.io/apps/guides/ingress/), `:8098` authenticated user ID, or `system:auto_approve`/`system:bank_reconciler`), and `memo`.
- **`ledger_lines`**: `id`, `journal_entry_id`, `account_code`, `resident_id`, `vendor_id`, `bank_account_id`, `debit_cents` (`INTEGER NOT NULL DEFAULT 0 CHECK (debit_cents >= 0)`), `credit_cents` (`INTEGER NOT NULL DEFAULT 0 CHECK (credit_cents >= 0)`), single-sided positive check `CHECK ((debit_cents > 0 AND credit_cents = 0) OR (credit_cents > 0 AND debit_cents = 0))`, and `cent_debt_delta_micro_units` (`INTEGER NOT NULL DEFAULT 0`, storing the exact micro-unit rounding delta so `BILL_REVERSAL` undoes it cleanly).

**Dual-Layer Enforcement (Application `BEGIN IMMEDIATE` + SQLite Triggers in [schema.sql](../specs/schema.sql))**:

```sql
-- 0a. Prevent bypassing seal validation via direct INSERT with is_posted != 0
CREATE TRIGGER trg_journal_entries_must_start_unsealed
BEFORE INSERT ON journal_entries
WHEN NEW.is_posted != 0
BEGIN
    SELECT RAISE(ABORT, 'JOURNAL_ENTRY_MUST_START_UNSEALED');
END;

-- 0b. Prevent reversing an unsealed (draft/in-flight) journal entry
CREATE TRIGGER trg_journal_entries_reverse_only_sealed
BEFORE INSERT ON journal_entries
WHEN NEW.reverses_entry_id IS NOT NULL
 AND COALESCE((SELECT is_posted FROM journal_entries WHERE id = NEW.reverses_entry_id), 0) != 1
BEGIN
    SELECT RAISE(ABORT, 'CANNOT_REVERSE_UNSEALED_ENTRY');
END;

-- 1. Enforce SUM(debit_cents) == SUM(credit_cents) and >= 2 lines on seal transition
CREATE TRIGGER trg_journal_entries_seal_balance
BEFORE UPDATE OF is_posted ON journal_entries
WHEN NEW.is_posted = 1 AND OLD.is_posted = 0
BEGIN
    SELECT RAISE(ABORT, 'UNBALANCED_JOURNAL_ENTRY')
    WHERE (SELECT COALESCE(SUM(debit_cents), 0) - COALESCE(SUM(credit_cents), 0)
           FROM ledger_lines WHERE journal_entry_id = NEW.id) != 0
       OR (SELECT COUNT(*) FROM ledger_lines WHERE journal_entry_id = NEW.id) < 2;
END;

-- 2. Enforce strict post-seal immutability on journal_entries and ledger_lines
CREATE TRIGGER trg_journal_entries_immutable_update
BEFORE UPDATE ON journal_entries
WHEN OLD.is_posted = 1
BEGIN
    SELECT RAISE(ABORT, 'IMMUTABLE_JOURNAL_ENTRY');
END;

CREATE TRIGGER trg_journal_entries_immutable_delete
BEFORE DELETE ON journal_entries
BEGIN
    SELECT RAISE(ABORT, 'IMMUTABLE_JOURNAL_ENTRY');
END;

CREATE TRIGGER trg_ledger_lines_no_insert_after_seal
BEFORE INSERT ON ledger_lines
WHEN (SELECT is_posted FROM journal_entries WHERE id = NEW.journal_entry_id) = 1
BEGIN
    SELECT RAISE(ABORT, 'IMMUTABLE_JOURNAL_ENTRY');
END;

CREATE TRIGGER trg_ledger_lines_immutable_update
BEFORE UPDATE ON ledger_lines
BEGIN
    SELECT RAISE(ABORT, 'IMMUTABLE_LEDGER_LINE');
END;

CREATE TRIGGER trg_ledger_lines_immutable_delete
BEFORE DELETE ON ledger_lines
BEGIN
    SELECT RAISE(ABORT, 'IMMUTABLE_LEDGER_LINE');
END;
```

Every `LedgerService.post_entry()` call executes inside `BEGIN IMMEDIATE`, writes the unsealed `journal_entries` row (`is_posted = 0`, strictly enforced by `trg_journal_entries_must_start_unsealed`), inserts all `ledger_lines`, updates `resident_cent_debts` atomically, appends an `INSERT`-only `audit_events` row bound to `X-Remote-User-Id` ([04-security-privacy-and-auth.md](./04-security-privacy-and-auth.md)), and sets `is_posted = 1`. To amend or void a posted entry `E1`, `reverse_entry(E1)` inserts `E2` (`entry_type = 'BILL_REVERSAL'`, `reverses_entry_id = E1.id`, verified sealed by `trg_journal_entries_reverse_only_sealed`) swapping `debit_cents ↔ credit_cents` and negating `cent_debt_delta_micro_units`, followed by replacement `E3` (`BILL_POST`) in the **same atomic transaction**.

### 2.3 Canonical Double-Entry Posting Templates

1. **Standard Utility Bill Approved (Manual Pay, `$240.00` Origin Energy split equally across Alice/Bob/Carol)**:
   - `Dr 5010 Expense: Electricity             24000` · `Cr 2010 Vendor Payable: Origin 24000`
   - `Dr 1100:alice 8000` · `Dr 1100:bob 8000` · `Dr 1100:carol 8000` · `Cr 4900 Expense Allocation Recovery 24000`
   *(Debits = `48000`, Credits = `48000`; Gross Electricity Spend = `$240.00`; `SUM(5xxx) - SUM(4xxx) == 0`.)*
2. **Resident Incoming Transfer to House Bank (Osko/PayID `$80.00` from Alice)**:
   - `Dr 1010 House Bank Account 8000` · `Cr 1100:alice Resident Receivable 8000`
3. **House Bank Pays Utility Bill (BPAY/PayTo `$240.00` to Origin Energy)**:
   - `Dr 2010 Vendor Payable: Origin 24000` · `Cr 1010 House Bank Account 24000`
4. **Autopay / Direct Debit from Resident's Personal Card (`$90.00` Aussie Broadband paid by Bob, split A/B/C `$30.00` each)**:
   - `Dr 5040 Expense: Internet 9000` · `Cr 1100:bob 9000` *(reimbursement credit to payer Bob)*
   - `Dr 1100:alice 3000` · `Dr 1100:bob 3000` · `Dr 1100:carol 3000` · `Cr 4900 Expense Allocation Recovery 9000`
   *(Net change: Bob `-$60.00` credit, Alice `+$30.00`, Carol `+$30.00`; Vendor Payable = `$0.00`.)*
5. **Direct Peer-to-Peer Settlement (Alice transfers `$30.00` directly to Bob)**:
   - `Dr 1100:bob 3000` *(reduces Bob's credit from `-$60.00` to `-$30.00`)* · `Cr 1100:alice 3000` *(reduces Alice's debt from `+$30.00` to `$0.00`)*
6. **Utility Bill with Vacancy Absorption under `charge_house_fund` (`$180.00` Water Bill: `$167.00` Occupied + `$13.00` Vacant, §4.3 Part A)**:
   - `Dr 5030 Expense: Water 16700` · `Dr 5110 Expense: Vacancy Absorption 1300` · `Cr 2010 Vendor Payable: Water 18000`
   - `Dr 1100:alice 4600` · `Dr 1100:bob 9000` · `Dr 1100:dave 3100` · `Dr 3020 House Kitty Retained Reserve 1300` · `Cr 4900 Expense Allocation Recovery 18000`
   *(Debits = `36000`, Credits = `36000`; `SUM(5xxx) == 5030 (16700) + 5110 (1300) == 18000 == SUM(4xxx)` — zero double-counting of `5xxx` while preserving separate vacancy-cost reporting on `5110`!)*
7. **House-Paid (`1010`) Itemized Receipt with `personal_excluded_cents > 0` (`$100.00` Woolworths receipt paid from House Bank `1010`: `$75.00` shared `5090` consumables + `$25.00` Alex's `personal_excluded` item)**:
   - `Dr 5090 Expense: Shared Consumables 7500` · `Dr 1100:alex Resident Receivable 2500` · `Cr 1010 House Bank Account — Operating 10000` *(or via `2010:vendor` when approved before bank match)*
   - `Dr 1100:<shared_residents> 7500` *(Hamilton-allocated across shared/subset lines)* · `Cr 4900 Expense Allocation Recovery 7500`
   *(Debits = `17500`, Credits = `17500`; `5090` records strictly the `$75.00` shared household expense so `SUM(5xxx) - SUM(4xxx) == 0`, while Alex's `$25.00` personal exclusion charges directly to `1100:alex` without inflating shared spending.)*

---

## 3. Carried-Over Arrears Anti-Double-Counting Engine (F17)

### 3.1 Exact Accounting Invariant & Sign Conventions (Contract #2)

$$\text{previous\_balance\_cents} - \text{payments\_received\_cents} + \text{new\_charges\_cents} + \text{adjustments\_credits\_cents} == \text{total\_amount\_due\_cents}$$

- `previous_balance_cents` (`int64`): Positive = unpaid prior arrears; `0` = clear; Negative = prior credit balance.
- `payments_received_cents` (`int64 >= 0`): Non-negative magnitude of vendor-credited payments since the prior bill (subtracted in equation to eliminate sign-inversion bugs).
- `new_charges_cents` (`int64`): Current billing-period charges (typically `>= 0`; `0` on `$0.00` statements; GST-inclusive on Australian retail invoices).
- `adjustments_credits_cents` (`int64`): Negative for solar feed-in credits/rebates/discounts (e.g., `-4520`), positive for late/dishonour fees (e.g., `+1500`).
- `tax_cents` (`int64 >= 0`): Non-negative tax/GST component reported on the invoice (already included within GST-inclusive Australian `new_charges_cents` — never added a second time on top of `new_charges_cents`; strictly permits `tax_cents == 0` for GST-free Australian residential water/sewerage and council rates per Contract #2 and [bill-extraction.schema.json](../specs/bill-extraction.schema.json)).
- **Default Splittable Principal**: $\text{splittable\_principal\_cents} = \text{new\_charges\_cents} + \text{adjustments\_credits\_cents} - \text{personal\_excluded\_cents}$ (where `personal_excluded_cents = 0` for standard utility invoices, preserving `total_amount_due_cents` equality on mixed itemized receipts while excluding personal lines from shared splits).
- **Overdue Carryover Balance**: $\text{overdue\_carryover\_cents} = \text{previous\_balance\_cents} - \text{payments\_received\_cents}$.

### 3.2 Worked Multi-Month Proof: Preventing Arrears Double-Charging

**Setup**: 3 residents (Alice, Bob, Carol), equal split, Origin Energy (`2010:origin`).
- **Month 1 (Bill #101)**: `previous_balance_cents = 0`, `payments_received_cents = 0`, `new_charges_cents = 18000` (`$180.00`), `adjustments_credits_cents = 0`, `total_amount_due_cents = 18000`. Split = `$60.00` each. Alice pays `$60.00` and Bob pays `$60.00` into House Bank (`1010 = $120.00`), while Carol forgets (`1100:carol = +$60.00`). Head Tenant holds off paying Origin (`2010:origin = +$180.00`).
- **Month 2 (Bill #102)**: Arrives with `previous_balance_cents = 18000`, `payments_received_cents = 0`, `new_charges_cents = 24000` (`$240.00`), `adjustments_credits_cents = 0`, `total_amount_due_cents = 42000` (`$420.00`). Invariant check: `18000 - 0 + 24000 + 0 == 42000` ✅.

| Metric | Naive App (Splits `total_amount_due` = `$420.00`) | ShareHouse Engine (Splits `new_charges + adjustments` = `$240.00`) |
|---|---|---|
| **Month 2 Split per Resident** | Alice `$140.00`, Bob `$140.00`, Carol `$140.00` | Alice `$80.00`, Bob `$80.00`, Carol `$80.00` |
| **Alice Total Paid + Owed (M1+M2)** | `$60.00 + $140.00 = $200.00` (**Overcharged `+$60.00`**) | `$60.00 + $80.00 = $140.00` (Exact) |
| **Bob Total Paid + Owed (M1+M2)** | `$60.00 + $140.00 = $200.00` (**Overcharged `+$60.00`**) | `$60.00 + $80.00 = $140.00` (Exact) |
| **Carol Total Paid + Owed (M1+M2)** | `$60.00 + $140.00 = $200.00` (**Overcharged `+$60.00`**) | `$60.00 + $80.00 = $140.00` (Exact: `$60` Jan + `$80` Feb) |
| **Total Collected Across House** | **`$600.00`** for `$420.00` of bills (**`$180.00` phantom double-count**) | **`$420.00`** (`$120` Bank + `$80` Alice + `$80` Bob + `$140` Carol) |
| **`2010:origin` Vendor Payable** | Corrupted (`$180 + $420 = $600.00`) | Exact (`$180 + $240 = $420.00` == Statement Total Due) |

### 3.3 Ledger Cross-Check, `sharehouse_arrears_detected` Event & Late-Fee Policy

Whenever `overdue_carryover_cents > 0`:
1. Set `validation_status = "WARN"` and force HITL review (blocking auto-approve).
2. Query `ledger_unpaid_vendor_cents` on `2010:<vendor_id>` prior to the new bill's `issue_date`:
   - **Case A (`overdue_carryover_cents == ledger_unpaid_vendor_cents`)**: Genuine unpaid prior bill. Emit `sharehouse_arrears_detected` (`severity: "warning"`, `prior_bill_marked_paid: false`, `payment_not_credited_alert: false`) pointing to open resident arrears (Carol `$60.00`).
   - **Case B (`overdue_carryover_cents > ledger_unpaid_vendor_cents`)**: Prior bill was already marked `PAID` in ShareHouse! Emit critical `sharehouse_arrears_detected` (`severity: "critical"`, `prior_bill_marked_paid: true`, `payment_not_credited_alert: true`, `discrepancy_cents = overdue_carryover_cents - ledger_unpaid_vendor_cents`) alerting Admin to check BPAY CRN, settlement cutoff date, or bounced Direct Debit.
3. **Late Fees & Overdue Interest (`adjustments_credits_cents > 0`)**: Posted separately to `5120 Expense: Late Fees & Interest` (never mixed into `5010` consumption) and split in HITL under the house's configured `late_fee_policy`: `shared_equal` *(non-punitive default)*, `proportional_to_delinquent_arrears` (Hamilton-allocated proportionally across residents with past-due balances on the prior bill), or `custom_hitl_override` (requires audit memo).

---

## 4. Occupancy-Aware Day-by-Day Proration Algorithm (F18)

### 4.1 Inclusive Date Convention & Why Day-by-Day Slicing Is Exact

- **Bill Period**: Inclusive calendar dates `[period_start, period_end]`, total days $T = (\text{period\_end} - \text{period\_start}).\text{days} + 1$.
- **Occupancy Range**: Inclusive `[move_in_date, move_out_date]` (`NULL` = ongoing through `period_end`). On same-day room handovers, the outgoing tenant's `move_out_date` is set to `handover_date - 1 day` (or exclusive-checkout toggle) so two residents are never double-charged for the same room on handover day.
- **Why Day-by-Day Slicing Beats Naive Person-Day Sums**: Naive `days_r / SUM(days_all)` leaks empty-room vacancy costs onto tenants who were not even living in the house during the vacancy gap! Day-by-day slicing partitions `[period_start, period_end]` into contiguous intervals $s = 1, \dots, S$ of length $d_s$ ($\sum d_s = T$) with constant active occupant sets $A(s)$, computes exact `fractions.Fraction` shares per slice, sums exact fractions across all slices, converts to exact integer Hamilton weights via `lcm(denominators)`, and executes **one single Hamilton rounding pass** at the end.

### 4.2 Exact Formulas for All 3 Vacancy Policies (Contract #4)

Let each room $m \in M$ have positive integer weight $w_m$ (default `1000` for equal rooms) with total house capacity $W_{\text{house}} = \sum_{m \in M} w_m$. On day $d$, let $k_m(d) \ge 0$ be the active resident headcount occupying room $m$. To ensure **couples sharing a room never mask a vacant room**, weighting is defined strictly at the room level using exact `fractions.Fraction` arithmetic:
- Each active resident $r \in A(d)$ occupying room $m$ receives daily room-weight share $w_r(d) = \frac{w_m}{k_m(d)}$ (so two partners sharing Room 1 each receive $w_{\text{R1}} / 2$ and together sum to exactly $w_{\text{R1}}$).
- Active house weight is $W_{\text{active}}(d) = \sum_{r \in A(d)} w_r(d) = \sum_{m : k_m(d) \ge 1} w_m$.
- Vacant house weight is strictly room-level: $W_{\text{vacant}}(d) = \sum_{m : k_m(d) = 0} w_m = W_{\text{house}} - W_{\text{active}}(d)$ (guaranteed $\ge 0$, so a couple in Room 1 while Room 2 is empty still produces $W_{\text{vacant}}(d) = w_{\text{R2}} > 0$!). *(When a house configures `headcount` utility weighting across occupied rooms, occupied rooms split the occupied house share $W_{\text{active}}(d) / W_{\text{house}}$ equally per headcount while $W_{\text{vacant}}(d) / W_{\text{house}}$ remains computed at the room level.)*

| Policy (`vacancy_policy`) | Active Resident $r \in A(d)$ Daily Fraction | Vacant Weight Daily Fraction | Ledger Target for Vacancy |
|---|---|---|---|
| **`absorb_by_active`** | $\frac{1}{T} \cdot \frac{w_r(d)}{W_{\text{active}}(d)}$ *(for days with $W_{\text{active}}(d) > 0$)* | Absorbed by active residents *(see exact partial-gap & total-period fallbacks below)* | `1100:<active_residents>` *(or `3020`/`1200` on total-period vacancy)* |
| **`charge_house_fund`** | $\frac{1}{T} \cdot \frac{w_r(d)}{W_{\text{house}}}$ | $q_{\text{house\_fund}}(d) = \frac{1}{T} \cdot \frac{W_{\text{vacant}}(d)}{W_{\text{house}}}$ | `3020 House Kitty Retained Reserve` *(with vacant expense split to `5110`, §2.3 #6)* |
| **`charge_landlord`** | $\frac{1}{T} \cdot \frac{w_r(d)}{W_{\text{house}}}$ | $q_{\text{landlord}}(d) = \frac{1}{T} \cdot \frac{W_{\text{vacant}}(d)}{W_{\text{house}}}$ | `1200 Landlord Receivable` |

**Mandatory Full-House Empty-Day & Total-Period Vacancy Guardrails (`absorb_by_active`)**:
1. **Partial Full-House Vacancy Gap** ($W_{\text{active}}(d) = 0$ on some days, $W_{\text{active}}(d) > 0$ on other days): First accumulate each period occupant's raw occupied-day fraction $f_r = \sum_{d : W_{\text{active}}(d) > 0} \frac{1}{T} \cdot \frac{w_r(d)}{W_{\text{active}}(d)}$ (where $\sum_i f_i < 1$), then rescale exactly in `Fraction` arithmetic via:
   $$f_r' = \frac{f_r}{\sum_{i} f_i}$$
   and emit HITL flag `FULL_HOUSE_VACANCY_GAP`.
2. **Total-Period Vacancy Fallback** ($W_{\text{active}}(d) = 0$ for **ALL** days $d \in [\text{period\_start}, \text{period\_end}]$, so `period_occupants` $= \emptyset$): **Never divide by zero** (`ZeroDivisionError` prevented). Route 100% of `splittable_principal_cents` to `3020 House Kitty Retained Reserve` (or house-configured fallback `1200 Landlord Receivable`), emit mandatory HITL flag **`TOTAL_PERIOD_VACANCY_NO_OCCUPANTS`**, and block auto-approve so an admin explicitly confirms how to settle the empty-house standing charge.

### 4.3 Worked Numeric Proof: 90-Day Quarterly Water Bill with 13-Day Vacancy Gap

**Setup**: 2 equal-weight rooms ($w_{\text{R1}} = 1, w_{\text{R2}} = 1, W_{\text{house}} = 2$), billing period `2026-01-01` through `2026-03-31` ($T = 90$ days):
- **Alice** (Room 1): `2026-01-01` .. `2026-02-15` (**46 days**)
- **Vacancy Gap** (Room 1): `2026-02-16` .. `2026-02-28` (**13 days**)
- **Dave** (Room 1): `2026-03-01` .. `2026-03-31` (**31 days**)
- **Bob** (Room 2): `2026-01-01` .. `2026-03-31` (**90 days**)

#### Part A — Clean Divisible Bill (`$180.00` = `18000` cents, `$2.00/day`)
- Slice 1 (`46d`, `$92.00`): Alice + Bob · Slice 2 (`13d`, `$26.00`): Bob only (Room 1 vacant) · Slice 3 (`31d`, `$62.00`): Dave + Bob.

| Payee / Ledger Account | `absorb_by_active` | `charge_house_fund` | `charge_landlord` | *(Contrast: Naive `days/167` — WRONG)* |
|---|---|---|---|---|
| **Alice** (`1100:alice`) | `$46.00` (`4600`) | `$46.00` (`4600`) | `$46.00` (`4600`) | *`$49.58` (unfairly pays vacancy)* |
| **Bob** (`1100:bob`) | `$103.00` (`10300`) | `$90.00` (`9000`) | `$90.00` (`9000`) | *`$97.01`* |
| **Dave** (`1100:dave`) | `$31.00` (`3100`) | `$31.00` (`3100`) | `$31.00` (`3100`) | *`$33.41` (unfairly pays vacancy)* |
| **House Fund (`3020`)** | `$0.00` (`0`) | **`$13.00` (`1300`)** | `$0.00` (`0`) | *`$0.00`* |
| **Landlord (`1200`)** | `$0.00` (`0`) | `$0.00` (`0`) | **`$13.00` (`1300`)** | *`$0.00`* |
| **Exact Sum** | **`$180.00` (`18000`)** | **`$180.00` (`18000`)** | **`$180.00` (`18000`)** | `$180.00` |

#### Part B — Non-Divisible GST-Free AU Sydney Water Bill (`$194.60` = `19460` cents, `absorb_by_active`)
Exact rational shares over common denominator $D = 180$:
- Alice: $46/180 \Rightarrow 19460 \times 46 = 895160$; floor $= 4973$, remainder $r = 20$.
- Bob: $(46 + 26 + 31)/180 = 103/180 \Rightarrow 19460 \times 103 = 2004380$; floor $= 11135$, remainder $r = 80$.
- Dave: $31/180 \Rightarrow 19460 \times 31 = 603260$; floor $= 3351$, remainder $r = 80$.
- Floor sum = `19459` cents; leftover $k = 1$ cent with an **exact remainder tie** (`80 == 80`) between Bob and Dave! Resolved deterministically by `cent_debt_micro_units` (lowest debt wins `+1` cent; on cold start, `bob < dave` yields **Alice `$49.73` (`4973`), Bob `$111.36` (`11136`), Dave `$33.51` (`3351`)**; exact sum = `19460`).

---

## 5. Flexible Split Rules Engine (F18)

All seven strategies compute strictly in integers (zero floats) and compose seamlessly with occupancy proration:

1. **`equal`**: Every active resident has integer weight `1`.
2. **`room_weight`**: Rooms store integer **milli-weights** (`weight_milli`: e.g., Master Ensuite `1300`, Standard `1000`, Small `850`). Couples sharing a room use an explicit per-category rule (`room_weight` for rent, `headcount` or `hybrid` for utilities).
3. **`fixed_plus_remainder`**: Assigns explicit integer `fixed_cents[r]` (e.g., `1500` cents parking bay), asserts `SUM(fixed_cents) <= principal_cents` (routes to HITL if violated), and splits `principal_cents - SUM(fixed_cents)` via a secondary rule + Hamilton rounding.
4. **`percentage_bps`**: Custom percentages stored in **integer basis points (`bps`)** where `10000 bps == 100.00%` (hard invariant `SUM(bps) == 10000`, zero float `0.9999999999` errors).
5. **`hybrid_supply_plus_usage`** *(Critical for Australian Electricity/Gas/Water Bills)*: Splits `splittable_principal_cents` into `supply_charge_cents` (fixed daily service fee split by occupancy `equal`/`room_weight` regardless of holiday away-mode) and `usage_charge_cents = splittable_principal_cents - supply_charge_cents` (split by active presence, room weight, or `ha_submeter_kwh`), showing itemized Supply vs Usage sub-lines per resident.
6. **`ha_submeter_kwh` (Home Assistant Sub-Meter Attribution)**:
   - Queries HA Core WebSocket `recorder/statistics_during_period` ([HA Energy Individual Devices](https://www.home-assistant.io/docs/energy/individual-devices/)) across `[period_start, period_end]` for opt-in resident-bound `total_increasing` sensors (e.g., EV charger, bedroom split-system AC).
   - Converts `ExtractedBill.usage.quantity` to integer milli-units (`bill_total_wh = round(kwh * 1000)`), computes monotonic deltas `sub_wh[r]` from HA's long-term statistics `sum` column (immune to smart-plug reboots), sets `common_wh = bill_total_wh - SUM(sub_wh)`, and passes exact integer weights `(sub_wh[r] + occupancy_share(common_wh))` into Hamilton against `usage_charge_cents`.
   - **Guardrails & Anti-Surveillance Compliance**: If sensor coverage `< 95%` or gap `> 24h` (`SUBMETER_INCOMPLETE_DATA`), or if `SUM(sub_wh) > bill_total_wh` (`SUBMETER_EXCEEDS_BILL` due to uncalibrated CT clamps or estimated utility reads), ShareHouse blocks auto-approval and presents explicit human-confirmed HITL choices (attribute recorded only, extrapolate daily average, or fall back to equal split). Strictly opt-in per resident with symmetric visibility ([ACM CSCW 2024](https://arxiv.org/html/2409.09363v2); [Aalborg 2025](https://vbn.aau.dk/en/publications/unpacking-creepiness-a-study-on-smart-home-sensor-surveillance/)).
7. **`itemized_lines` (Per-Line-Item Receipt Itemization & Subset Assignment)**:
   - Each `bill_line_items` row supports `allocation_mode ∈ {'house_split', 'subset_split', 'personal_excluded'}` and `assigned_resident_ids_json`.
   - **`personal_excluded`** items (e.g., one housemate's personal shampoo on a shared Coles/Woolworths receipt) accumulate into `bills.personal_excluded_cents` so `total_amount_due_cents` still validates the receipt total while `splittable_principal_cents = new_charges_cents + adjustments_credits_cents - personal_excluded_cents` excludes personal spend.
   - Proportional receipt discounts/taxes across shared and subset lines are allocated strictly in integers via Hamilton rounding (`bill_line_item_allocations`), conserving exact `SUM(share_cents) == splittable_principal_cents` with zero floating-point drift.

### 5.1 Multi-Currency & Integer-Rational FX Conversion
For foreign-currency subscriptions or bills (`currency != house_settings.default_currency`, e.g., `USD` streaming converted to `AUD` base):
- `bills` and `journal_entries` record exact integer rational exchange rates `(fx_numerator, fx_denominator)` (plus generated integer `fx_rate_micros`, `fx_source ∈ {'rba_reference','card_settlement','manual_override','same_currency'}`, and integer `fx_fee_cents`), computing `base_splittable_principal_cents` via **deterministic integer half-up rounding** (zero IEEE 754 floats) before running Hamilton allocation in `base_currency`:
  ```python
  # Half-up integer FX conversion (for negative credit notes, preserve sign around abs)
  sign = -1 if splittable_principal_cents < 0 else 1
  base_splittable_principal_cents = (
      sign * ((abs(splittable_principal_cents) * fx_numerator + fx_denominator // 2) // fx_denominator)
      + fx_fee_cents
  )
  ```
- When the authoritative bank/card settlement (`reconciliation_links.settled_base_amount_cents`) differs from the provisional invoice-date `base_splittable_principal_cents`, compute `fx_clearing_delta_cents = settled_base_amount_cents - base_splittable_principal_cents` and clear cleanly through **`3900 Settlement & Rounding Clearing`** without altering historical posted `5xxx` expense lines:
  - **Higher settlement (`fx_clearing_delta_cents > 0`)**: `Dr 2010:<vendor_id> <base_splittable_principal_cents>` · `Dr 3900 Settlement & Rounding Clearing <fx_clearing_delta_cents>` / `Cr 1010 <settled_base_amount_cents>`.
  - **Lower settlement (`fx_clearing_delta_cents < 0`)**: `Dr 2010:<vendor_id> <base_splittable_principal_cents>` / `Cr 1010 <settled_base_amount_cents>` · `Cr 3900 Settlement & Rounding Clearing <abs(fx_clearing_delta_cents)>`.

### 5.2 Recurring Scheduled Expenses (`recurring_schedules`)
Households can schedule fixed rent, internet, or subscription bills via `recurring_schedules` (`cadence ∈ {'weekly', 'fortnightly', 'monthly', 'quarterly', 'annual'}`, `rrule`, `next_run_date`, `split_strategy`, `vacancy_policy`, `auto_post`):
- When `auto_post = 0` (default), generates a `NEEDS_REVIEW` draft bill for HITL confirmation; when `auto_post = 1`, generates, splits, and seals `BILL_POST` deterministically under the configured `vacancy_policy` and `split_strategy`.

---

## 6. Hamilton (Largest Remainder) Cent Allocation with Persisted Rotating Cent-Debt Tie-Breaker (F18)

### 6.1 Exact Zero-Float Integer Implementation

Each resident maintains a persisted `cent_debt_micro_units` integer per `(house_id, currency, resident_id)` scaled at **$M = 1{,}000{,}000$ micro-units per 1 cent** (positive = cumulatively overpaid rounding fractions; negative = cumulatively underpaid and next in line to absorb a tied odd cent):

```python
MICRO_SCALE = 1_000_000

def int_trunc_div(num: int, den: int) -> int:
    """Exact integer division truncated toward zero (zero IEEE 754 floats)."""
    q, _ = divmod(abs(num), den)
    return -q if num < 0 else q

def hamilton_allocate(
    principal_cents: int,
    weights: dict[str, int],
    cent_debt_micro_units: dict[str, int],
) -> tuple[dict[str, int], dict[str, int]]:
    """Returns (share_cents_by_resident, cent_debt_delta_micro_units_by_resident)."""
    if principal_cents == 0:
        return {r: 0 for r in weights}, {r: 0 for r in weights}

    W = sum(weights.values())
    assert W > 0 and all(w > 0 for w in weights.values())
    sign = 1 if principal_cents > 0 else -1
    P = abs(principal_cents)

    floors, remainders = {}, {}
    for r, w in weights.items():
        n = P * w
        floors[r] = n // W
        remainders[r] = n % W

    k = P - sum(floors.values())  # Guaranteed 0 <= k < len(weights)

    if sign > 0:
        # Positive bill: largest remainder, then LOWEST cent_debt (underpaid most), then resident_id
        ranked = sorted(weights.keys(), key=lambda r: (-remainders[r], cent_debt_micro_units.get(r, 0), r))
    else:
        # Negative credit note: largest remainder, then HIGHEST cent_debt (overpaid most), then resident_id
        ranked = sorted(weights.keys(), key=lambda r: (-remainders[r], -cent_debt_micro_units.get(r, 0), r))

    winners = set(ranked[:k])
    shares, deltas = {}, {}
    for r, w in weights.items():
        mag = floors[r] + (1 if r in winners else 0)
        shares[r] = sign * mag
        # Exact rounding residual in micro-units: (share - exact_share) * 1,000,000
        deltas[r] = int_trunc_div((shares[r] * W - principal_cents * w) * MICRO_SCALE, W)

    assert sum(shares.values()) == principal_cents
    return shares, deltas
```

Because `deltas[r]` is persisted on each `ledger_lines.cent_debt_delta_micro_units` row, any `BILL_REVERSAL` subtracts `deltas[r]` symmetrically with zero residual drift.

**Mathematical Precision & Scope Notes**:
- **Tie-Breaker Scope**: `cent_debt_micro_units` is strictly a **secondary tie-breaker** behind Hamilton's primary largest-remainder criterion (`-remainders[r]`). Across all **tied remainders** (including every equal split and identical-weight subset, plus cross-bill remainder ties), `cent_debt_micro_units` guarantees exact **`0`-cent** long-run bias. On repeated identical bills with **strictly unequal remainders** (e.g., identical `$100.00` bills split by unequal room weights `1300 : 1000 : 850` every month), Hamilton intentionally awards the extra cent to the largest fractional remainder on each bill without overriding the primary criterion.
- **Sub-Micro-Unit Truncation Bound**: Because `int_trunc_div` truncates fractional micro-units toward zero, $|\sum_r \Delta_r| < n$ micro-units per bill ($< 0.00001$ cents for a 10-person house), while monetary conservation `SUM(share_cents) == principal_cents` holds identically to `0` cents on every bill.

### 6.2 Exact 12-Month Worked Proof: `$100.00 / 3` (`10000` Cents Across Alice, Bob, Carol)

- Parameters: `principal_cents = 10000`, `weights = {"alice": 1, "bob": 1, "carol": 1}`, `W = 3`, `floor = 3333`, `remainder = 1` (exact 3-way tie), `k = 1`, `Δ_win = +666,666`, `Δ_lose = -333,333` (`+666,666 - 333,333 - 333,333 == 0`).
- Initial state (Month 0): `cent_debt_micro_units = {"alice": 0, "bob": 0, "carol": 0}`.

| Month | Winner (`+1¢`) | Alice Split | Bob Split | Carol Split | Monthly Sum | Alice Running | Bob Running | Carol Running | Post-Split `cent_debt_micro_units` (A / B / C) |
|---|---|---|---|---|---|---|---|---|---|
| **M01** | **Alice** *(id tie)* | `3334` (`$33.34`) | `3333` (`$33.33`) | `3333` (`$33.33`) | `10000` | `3334` | `3333` | `3333` | `+666,666` / `-333,333` / `-333,333` |
| **M02** | **Bob** *(min tie)* | `3333` (`$33.33`) | `3334` (`$33.34`) | `3333` (`$33.33`) | `10000` | `6667` | `6667` | `6666` | `+333,333` / `+333,333` / `-666,666` |
| **M03** | **Carol** *(unique min)* | `3333` (`$33.33`) | `3333` (`$33.33`) | `3334` (`$33.34`) | `10000` | `10000` | `10000` | `10000` | `0` / `0` / `0` |
| **M04** | **Alice** | `3334` (`$33.34`) | `3333` (`$33.33`) | `3333` (`$33.33`) | `10000` | `13334` | `13333` | `13333` | `+666,666` / `-333,333` / `-333,333` |
| **M05** | **Bob** | `3333` (`$33.33`) | `3334` (`$33.34`) | `3333` (`$33.33`) | `10000` | `16667` | `16667` | `16666` | `+333,333` / `+333,333` / `-666,666` |
| **M06** | **Carol** | `3333` (`$33.33`) | `3333` (`$33.33`) | `3334` (`$33.34`) | `10000` | `20000` | `20000` | `20000` | `0` / `0` / `0` |
| **M07** | **Alice** | `3334` (`$33.34`) | `3333` (`$33.33`) | `3333` (`$33.33`) | `10000` | `23334` | `23333` | `23333` | `+666,666` / `-333,333` / `-333,333` |
| **M08** | **Bob** | `3333` (`$33.33`) | `3334` (`$33.34`) | `3333` (`$33.33`) | `10000` | `26667` | `26667` | `26666` | `+333,333` / `+333,333` / `-666,666` |
| **M09** | **Carol** | `3333` (`$33.33`) | `3333` (`$33.33`) | `3334` (`$33.34`) | `10000` | `30000` | `30000` | `30000` | `0` / `0` / `0` |
| **M10** | **Alice** | `3334` (`$33.34`) | `3333` (`$33.33`) | `3333` (`$33.33`) | `10000` | `33334` | `33333` | `33333` | `+666,666` / `-333,333` / `-333,333` |
| **M11** | **Bob** | `3333` (`$33.33`) | `3334` (`$33.34`) | `3333` (`$33.33`) | `10000` | `36667` | `36667` | `36666` | `+333,333` / `+333,333` / `-666,666` |
| **M12** | **Carol** | `3333` (`$33.33`) | `3333` (`$33.33`) | `3334` (`$33.34`) | `10000` | **`40000` (`$400.00`)** | **`40000` (`$400.00`)** | **`40000` (`$400.00`)** | **`0` / `0` / `0`** |

**Proof Result**: Every month sums to exactly `10000` cents, inter-resident discrepancy never exceeds `1` cent, and after 12 months (`$1,200.00`), all three residents pay **`$400.00` (`40000` cents)** with **`0` cents cumulative bias** (eliminating the `+$0.12` annual bias of fixed-order tie-breaking).

---

## 7. Financial Lifecycle State Machine & Edge Cases (F17, F18)

```mermaid
stateDiagram-v2
    [*] --> DRAFT: ExtractedBill ingested
    DRAFT --> NEEDS_REVIEW: WARN / FAIL / New Vendor / Auto-Approve OFF
    DRAFT --> APPROVED: Opted-in Trusted Vendor PASS >= 0.95 & 0 Anomalies
    NEEDS_REVIEW --> APPROVED: Admin HITL Approval (BILL_POST / CREDIT_NOTE)
    NEEDS_REVIEW --> PAID_ZERO: $0.00 Statement Approved (No Ledger Lines)
    APPROVED --> DISPUTED: Resident Flags Dispute (Freezes Reminders)
    DISPUTED --> APPROVED: Dispute Dismissed
    DISPUTED --> VOIDED_AMENDED: Admin Reversal + Replacement (BILL_REVERSAL + BILL_POST)
    APPROVED --> VOIDED_AMENDED: Amended Tax Invoice Approved
    APPROVED --> PARTIALLY_PAID: Partial Inflow / Vendor Payment
    PARTIALLY_PAID --> PAID: Remaining Balance Settled
    APPROVED --> PAID: Full Payment Confirmed
```

### 7.1 Financial Edge-Case Specifications

1. **Amended / Re-Issued Invoices**: When Invoice `#1001-R` (`$265.00`) supersedes Invoice `#1001` (`$300.00`, already paid `$100.00` each by Alice and Bob), admin approval executes in one atomic transaction: (a) posts `BILL_REVERSAL` (`-$300.00`), reverses `#1001`'s `cent_debt_delta_micro_units`, sets `#1001.status = 'VOIDED_AMENDED'`; (b) posts `BILL_POST` for `#1001-R` (`+$265.00`, Hamilton split: Alice `$88.34`, Bob `$88.33`, Carol `$88.33`). Because Alice already paid `$100.00`, `1100:alice` automatically becomes **`-$11.66` (credit)** (and `1100:bob` becomes `-$11.67`), with zero double-charging.
2. **Credit Notes & Negative Solar Feed-In Bills**: When `new_charges_cents = 13200` and `adjustments_credits_cents = -17720` (`splittable_principal_cents = -4520`, i.e., `-$45.20 CR`), posts `CREDIT_NOTE`: `Dr 2010 Vendor Payable 4520 / Cr 4010 Solar Feed-In Credits 4520` and `Dr 4900 Expense Allocation Recovery 4520 / Cr 1100:<residents> 4520` (symmetric Hamilton allocation favoring residents with highest `cent_debt_micro_units`, or optionally retained in `3020 House Kitty Retained Reserve`).
3. **`$0.00` Notification Statements**: Allowed by [bill-extraction.schema.json](../specs/bill-extraction.schema.json) (e.g., solar credit exact zero-out or Swiss QR-bill `CHF 0.00` `"do not use for payment"`). Stored in `bills` as `PAID_ZERO` for continuous billing-period and meter-read audit history without posting empty `ledger_lines` or sending payment reminders.
4. **Partial Payments, Lump-Sum Transfers & Overpayments (Contract #3)**:
   - Partial payment (`$100.00` toward `$140.00` share) posts `Dr 1010 10000 / Cr 1100:res 10000` and transitions open share to `PARTIALLY_PAID` (`$40.00` open).
   - Lump-sum rounded transfer (resident owes `$350.00` rent + `$47.82` electricity + `$25.00` internet = `$422.82`, sends single Osko/PayID transfer of `$423.00`): M4's subset-sum matcher ([07-australian-banking-and-reconciliation.md](./07-australian-banking-and-reconciliation.md)) links all three shares via `reconciliation_links` on a single `PAYMENT_INFLOW` (`Dr 1010 42300 / Cr 1100:res 42300`), leaving `-$0.18` (`-18` cents) as an automatic credit on `1100:res` toward the next bill.
   - **Trust Gating & Quarantine**: Only `authoritative_api` / `authoritative_file` events (or human-confirmed `verified_dkim_email`/`tentative_push`) post final `PAYMENT_INFLOW`/`VENDOR_PAYMENT` entries. Upgrading a tentative alert to `authoritative_api` within `±3 days` updates `bank_tx_event_id` metadata idempotently without double-posting. `PRIVATE_QUARANTINE` events never enter the ledger.
5. **Disputed Bills**: Any `member` or `admin` can flag a bill/share `DISPUTED` with a logged reason (`X-Remote-User-Id`). Never mutates the sealed `JournalEntry`; freezes overdue reminders and excludes the disputed share from automated settlement nags until dismissed or superseded by audited `BILL_REVERSAL` + `BILL_POST`.
6. **Autopay / Direct Debit / PayTo Reimbursement Credits**: When `payment_method ∈ {autopay, direct_debit, payto}` and `paid_by_resident_id` is set, approval credits `1100:<payer>` (immediately or upon BECS/PayTo bank debit settlement) so housemates reimburse the payer rather than paying the utility twice. When paid from House Bank (`1010`), matching the outgoing bank debit against the `APPROVED` bill posts `VENDOR_PAYMENT` (`Dr 2010 / Cr 1010`), never a duplicate `5xxx` expense.

---

## 8. Debt Simplification Engine (F18)

### 8.1 House-Pool Mode vs Peer-to-Peer Minimum-Transfer Mode

- **House-Pool Mode** *(Recommended for AU dedicated Up Essentials Saver / 2Up accounts)*: Each net debtor (`balance(1100:r) > 0`) makes a single transfer to House Bank (`1010`); House Bank pays vendors (`2010`) and refunds net creditors (`balance(1100:r) < 0`) — at most $n$ transfers total.
- **Peer-to-Peer (P2P) Minimum-Transfer Mode**: Computes net operational balances $b_i = \text{balance}(1100:i)$ (strictly excluding ring-fenced Security Bonds `2200`, Prepaid Rent `2300`, and frozen `DISPUTED` shares) where $\sum b_i = 0$.

### 8.2 Greedy Max-Heap Algorithm with Exact-Pair Pre-Pass

1. Partition non-zero balances into Debtors $D = \{(i, b_i) \mid b_i > 0\}$ and Creditors $C = \{(j, -b_j) \mid b_j < 0\}$.
2. **Exact-Pair Pre-Pass**: Match any `(i ∈ D, j ∈ C)` where `b_i == -b_j` (breaking ties by `resident_id ASC`), emitting `i → j : b_i` and removing both participants in 1 transfer.
3. **Greedy Max-Heap Loop**: Push remaining $D$ and $C$ into max-heaps keyed by `(magnitude_cents DESC, resident_id ASC)`. Repeatedly pop largest debtor `(d_amt, d_id)` and largest creditor `(c_amt, c_id)`, emit `d_id → c_id : t = min(d_amt, c_amt)`, and re-push any non-zero remainder.
4. **Complexity & Optional Exact DP**: Runs in $O(n \log n)$ (`< 0.1 ms` for $n \le 20$), guarantees **$\le n - 1$ transfers**, and preserves exact integer conservation (`post-settlement balance == 0` for every resident). Because share houses typically have $n \le 12$, an optional exact bitmask DP ($O(n \cdot 2^n)$, `2^12 = 4096` states, `< 1 ms`) can find the global minimum zero-sum subset partition ($n - k$ transfers) before falling back to greedy for $n > 12$.

### 8.3 Worked 4-Resident Proof (6 Pairwise Obligations → 3 Transfers)

**Fronted Monthly Expenses** (equal 4-way split across Alice, Bob, Carol, Dave; total `$320.00` → `$80.00` each):
- **Alice** fronted `$110.00` (Internet `$90` + Cleaning `$20`) → Net `1100:alice` = `-$30.00` (`-3000`, Creditor)
- **Bob** fronted `$55.00` (Shared Groceries) → Net `1100:bob` = `+$25.00` (`+2500`, Debtor)
- **Carol** fronted `$130.00` (Water Bill) → Net `1100:carol` = `-$50.00` (`-5000`, Creditor)
- **Dave** fronted `$25.00` (Streaming) → Net `1100:dave` = `+$55.00` (`+5500`, Debtor)
- *(Zero-sum check: `-3000 + 2500 - 5000 + 5500 == 0`.)*

| Phase | Required Transfers | Total Transfers | Total Money Moved |
|---|---|---|---|
| **Before Simplification** *(pairwise netted obligations)* | Bob→Alice `$13.75`, Alice→Carol `$5.00`, Dave→Alice `$21.25`, Bob→Carol `$18.75`, Dave→Bob `$7.50`, Dave→Carol `$26.25` | **6 transfers** | **`$92.50`** |
| **After Greedy Max-Heap Simplification** | 1. **Dave → Carol `$50.00`** (`5000`¢)<br>2. **Bob → Alice `$25.00`** (`2500`¢)<br>3. **Dave → Alice `$5.00`** (`500`¢) | **3 transfers** *(50% reduction)* | **`$80.00`** *(exact net flow)* |

Post-settlement balances: Alice `-3000 + 2500 + 500 = 0`, Bob `+2500 - 2500 = 0`, Carol `-5000 + 5000 = 0`, Dave `+5500 - 5000 - 500 = 0` ✅.

---

## 9. Shared House Kitty & Move-Out Final Settlement PDF Statement Generator (F18)

### 9.1 Shared House Kitty / Petty Cash Flows
- **Monthly Pooled Top-Up** (`$20.00 × 3 = $60.00`): Assessment `Dr 1100:alice/bob/carol 2000 each / Cr 3020 House Kitty Retained Reserve 6000`; funding `Dr 1020 House Kitty Cash 6000 / Cr 1100:* 6000`.
- **Direct Petty-Cash Consumables Spend** (`$18.50`): `Dr 5090 Shared Consumables 1850 / Cr 1020 1850` + `Dr 3020 1850 / Cr 4900 1850` (remaining `1020 == 3020 == $41.50`).
- **"Bought It" Shortcut** (linked to HA `todo.*` per [02-user-personas-ux-and-governance.md](./02-user-personas-ux-and-governance.md)): When Bob buys `$18.50` detergent out-of-pocket funded by Kitty: `Dr 5090 1850 / Cr 1100:bob 1850` + `Dr 3020 1850 / Cr 4900 1850` (giving Bob an `$18.50` credit or Kitty cash payout).
- **Low-Fund Alert & Move-Out Kitty Policy**: Configurable `kitty_low_threshold_cents` drives MQTT `binary_sensor.sharehouse_kitty_low`; move-out policy is explicitly configured as `non_refundable_pool` *(default)* or `pro_rata_refund`.

### 9.2 Move-Out Final Settlement 5-Part Formula

1. **Open Posted Ledger Balance (`open_receivable_cents`)**: Exact balance of `1100:<resident_id>`.
2. **Prorated Final Rent (`prorated_final_rent_cents`)**: Exact day-count proration through `move_out_date`, offset by `2300:<resident_id>` Prepaid Rent (`prepaid_rent_refund_cents`).
3. **Accrued Unbilled Utilities (`accrued_utility_cents`)**: For each active utility whose latest `period_end < move_out_date`:
   - *Method A (Opt-In HA Meter Delta)*: HA `recorder` kWh/kL delta from `last_bill.period_end + 1d` to `move_out_date` × effective unit rate + daily supply charge × elapsed days.
   - *Method B (Historical Daily Run-Rate Fallback)*: Exact integer floor $\lfloor (\sum \text{principal\_cents}_k \cdot \text{elapsed\_days}) / \sum \text{period\_days}_k \rfloor$ across the last 2–4 bills, split via Hamilton.
   - *Estimated-Read Guardrail*: If the last bill had `meter_read_type == "estimated"`, displays a prominent self-meter-read prompt before `move_out_date`.
   - *Settlement Mode*: `final_clean_break` (posted immediately to `1100:<resident_id>`) or `holdback_and_trueup` (reserves `accrued_utility_cents` + optional buffer in `2400:<resident_id>`, posting `HOLDBACK_TRUEUP` when actual bills arrive).
4. **Ring-Fenced Security Bond Reconciliation (`cash_bond_refund_cents`)**:
   - Reads `2200:<resident_id>` minus itemized, photo-evidenced, mutually confirmed deductions.
   - **Australian Statutory Bond Authority Guardrail**: Tracks `bond_custodian ∈ {statutory_authority, landlord_agent, head_tenant_sublease}`. Because Australian residential bonds are lodged with statutory state/territory authorities (NSW Rental Bonds Online, VIC RTBA, QLD RTA, WA Bond Administrator, SA CBS) and released via statutory co-tenant transfer forms, `bond_custodian == "statutory_authority"` displays the bond in a dedicated **Statutory Bond Transfer** block and sets `cash_bond_refund_cents = 0` in the House Bank net cash formula so a head tenant is never instructed to pay out government-held bond money personally.
5. **Net Final Cash Transfer & Offboarding**:
   $$\text{net\_cash\_to\_resident\_cents} = \text{cash\_bond\_refund\_cents} + \text{prepaid\_rent\_refund\_cents} + \text{kitty\_refund\_cents} - \text{open\_receivable\_cents} - \text{prorated\_final\_rent\_cents} - \text{accrued\_utility\_or\_holdback\_cents}$$
   - Positive = House / Incoming Tenant pays outgoing resident; Negative = Outgoing resident transfers `abs(...)` with structured Osko memo `SH-SETTLE-<RES_CODE>-<YYYYMMDD>` ([AusPayPlus Osko](https://www.auspayplus.com.au/solutions/osko)).
   - Transitions resident role `member → former_tenant` (read-only access to their settlement statement via Ingress or `:8098` portal per Contract #1) and displays the offboarding checklist (HA user & smart-lock PIN revocation).

### 9.3 Low-RAM Move-Out PDF Statement Generator (HA Green / RPi 4 Budget)

| PDF Engine | License | Image Overhead | Peak Render RAM (ARM64) | Architectural Verdict |
|---|---|---|---|---|
| **Headless Chromium / Playwright / `wkhtmltopdf`** | Various | +300–500 MB | +200–400 MB | **EXCLUDED** — breaches 300 MB peak RAM budget on 2–4 GB Pi (`wkhtmltopdf` archived). |
| **WeasyPrint** | BSD-3-Clause | +60–100 MB (Pango/Cairo/GLib) | +80–150 MB | **Secondary Only** — heavier native C dependencies on Alpine ARM64. |
| **ReportLab** (Pure Python + Pillow) | **BSD-3-Clause** | **~5–10 MB** | **~15–25 MB** (<200 ms) | **ADOPTED (Primary)** — permissive BSD-3-Clause license, tiny ARM64 footprint, deterministic tables/UTF-8. |

- **Dual-Output Pattern**: Generates both a print-ready **HTML Settlement Statement** (viewable in Ingress / `:8098` portal and emailable to low-tech/former tenants) and an archival **ReportLab (BSD-3-Clause) PDF** guarded by the shared `asyncio.Semaphore(1)` heavy-task lock (preventing simultaneous OCR + PDF spikes), archived to `/data/attachments/settlements/<settlement_id>.pdf` with its SHA-256 digest logged in `audit_events`.

---

## 10. Cross-Module Contract Alignment, HA Events, MQTT & Citations

### 10.1 Home Assistant Events, MQTT Discovery & Actionable Notifications (Contract #5)
- **Custom HA Events Emitted**: `sharehouse_bill_approved`, `sharehouse_bill_due`, `sharehouse_payment_matched`, `sharehouse_payment_confirmed`, `sharehouse_arrears_detected`.
- **MQTT Discovery (`homeassistant/<component>/sharehouse_<object_id>/config`)**:
  - Parent Device (`sharehouse_hub`): `sensor.sharehouse_house_pool_balance`, `sensor.sharehouse_kitty_balance`, `binary_sensor.sharehouse_kitty_low`, `sensor.sharehouse_unpaid_bills_count`, `sensor.sharehouse_disputed_bills_count`.
  - Child Device (`sharehouse_resident_<id>`): `sensor.sharehouse_resident_<id>_net_balance` (`device_class: monetary`, formatted from int64 minor units).
- **Actionable Notifications (`SH_<DOMAIN>_<ENTITY_ID>_<ACTION>`, max 3 buttons for Android, verifies `event.context.user_id`)**: `SH_BILL_<id>_MARK_PAID`, `SH_BILL_<id>_DISPUTE`, `SH_SETTLE_<id>_CONFIRM` ([HA Companion Actionable Notifications](https://companion.home-assistant.io/docs/notifications/actionable-notifications/)).

### 10.2 Related ShareHouse Documents & Specs
- [README.md](../README.md) · [02-user-personas-ux-and-governance.md](./02-user-personas-ux-and-governance.md) · [03-ha-addon-platform-architecture.md](./03-ha-addon-platform-architecture.md) · [04-security-privacy-and-auth.md](./04-security-privacy-and-auth.md) · [05-email-ingestion-and-bill-parsing.md](./05-email-ingestion-and-bill-parsing.md) · [07-australian-banking-and-reconciliation.md](./07-australian-banking-and-reconciliation.md) · [08-data-model-and-api-contracts.md](./08-data-model-and-api-contracts.md) · [09-implementation-roadmap-and-testing-plan.md](./09-implementation-roadmap-and-testing-plan.md)
- [bill-extraction.schema.json](../specs/bill-extraction.schema.json) · [bank-transaction-event.schema.json](../specs/bank-transaction-event.schema.json) · [schema.sql](../specs/schema.sql) · [openapi.yaml](../specs/openapi.yaml)

### 10.3 Verified External Citations & Standards
1. **Home Assistant Platform & Energy**: [HA Ingress Guide](https://contributors.home-assistant.io/apps/guides/ingress/) · [HA App Security Guide](https://contributors.home-assistant.io/apps/guides/security/) · [HA Energy Dashboard](https://www.home-assistant.io/docs/energy/) · [HA Energy Individual Devices](https://www.home-assistant.io/docs/energy/individual-devices/) · [HA Water Energy](https://www.home-assistant.io/docs/energy/water/) · [HA Companion Actionable Notifications](https://companion.home-assistant.io/docs/notifications/actionable-notifications/).
2. **Australian Banking & Payment Rails**: [Up Bank API v1 (`valueInBaseUnits`)](https://developer.up.com.au/) · [Up Product Tree (Essentials Saver / 2Up PayID)](https://up.com.au/tree/) · [AusPayPlus Osko](https://www.auspayplus.com.au/solutions/osko) · [AusPayPlus BPAY](https://www.auspayplus.com.au/solutions/bpay) · [AusPayPlus NPP](https://www.auspayplus.com.au/solutions/npp) · [AusPayPlus PayID FAQs](https://www.auspayplus.com.au/solutions/payid-faqs) · [Stripe AU NPP Guide](https://stripe.com/resources/more/what-is-the-npp) · [NAB BPAY User Guide](https://www.nab.com.au/content/dam/nabrwd/documents/guides/payment-and-merchants/bpay-user-guide.pdf) · [PayTo vs Direct Debit](https://qualyhq.com/blog/payto-vs-direct-debit-tuition-payments-australia/).
3. **Privacy, Conflict Research & Open-Source References**: [OAIC Privacy Act 1988 (s 16 household exemption)](https://www.oaic.gov.au/privacy/privacy-legislation/the-privacy-act) · [Nationwide UK Shared Housing Study](https://www.nationwide.co.uk/media/news/house-share-from-hell-brits-reveal-lack-of-sharing-leads-to-housemate-squabbles) · [Shelter England Shared Housing](https://england.shelter.org.uk/housing_advice/private_renting/shared_housing_problems) · [UCSC Housemate Conflict](https://communityrentals.ucsc.edu/living/housemate-conflict/) · [ACM CSCW 2024 Smart-Home Multi-User Trust](https://arxiv.org/html/2409.09363v2) · [ACM CSCW Roommate Surveillance Summary](https://medium.com/acm-cscw/could-my-roommate-spy-on-me-ce389dbb915d) · [Aalborg University 2025 Smart-Home Surveillance Study](https://vbn.aau.dk/en/publications/unpacking-creepiness-a-study-on-smart-home-sensor-surveillance/) · [Spliit](https://github.com/spliit-app/spliit) · [Firefly III](https://www.firefly-iii.org/) · [Actual Budget GoCardless Closure](https://actualbudget.org/docs/advanced/bank-sync/gocardless/).

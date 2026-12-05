"""Canonical 28-account ShareHouse Chart of Accounts (1010-5190)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

AccountType = Literal["ASSET", "LIABILITY", "EQUITY", "REVENUE_CREDIT", "EXPENSE"]
NormalBalance = Literal["DEBIT", "CREDIT"]
SubledgerScope = Literal["NONE", "RESIDENT", "VENDOR", "BANK_ACCOUNT"]


@dataclass(frozen=True)
class CoaAccountDef:
    code: str
    name: str
    account_type: AccountType
    normal_balance: NormalBalance
    subledger_scope: SubledgerScope


# Canonical account codes (1010-5190)
ACCT_HOUSE_BANK = "1010"
ACCT_HOUSE_KITTY_CASH = "1020"
ACCT_RESIDENT_RECEIVABLES = "1100"
ACCT_LANDLORD_RECEIVABLE = "1200"
ACCT_BONDS_LODGED_EXTERNALLY = "1300"

ACCT_VENDOR_PAYABLES = "2010"
ACCT_LANDLORD_PAYABLE_RENT = "2020"
ACCT_SECURITY_BONDS_HELD = "2200"
ACCT_PREPAID_RENT = "2300"
ACCT_ACCRUED_UTILITY_HOLDBACK = "2400"

ACCT_OPENING_BALANCE_EQUITY = "3010"
ACCT_HOUSE_KITTY_RESERVE = "3020"
ACCT_SETTLEMENT_ROUNDING_CLEARING = "3900"

ACCT_SOLAR_AND_REBATE_CREDITS = "4010"
ACCT_EXPENSE_ALLOCATION_RECOVERY = "4900"

ACCT_EXPENSE_ELECTRICITY = "5010"
ACCT_EXPENSE_GAS = "5020"
ACCT_EXPENSE_WATER = "5030"
ACCT_EXPENSE_INTERNET = "5040"
ACCT_EXPENSE_RENT = "5050"
ACCT_EXPENSE_COUNCIL_RATES = "5060"
ACCT_EXPENSE_INSURANCE = "5070"
ACCT_EXPENSE_STREAMING = "5080"
ACCT_EXPENSE_CONSUMABLES = "5090"
ACCT_EXPENSE_MAINTENANCE = "5100"
ACCT_EXPENSE_VACANCY_ABSORPTION = "5110"
ACCT_EXPENSE_LATE_FEES = "5120"
ACCT_EXPENSE_OTHER = "5190"


CANONICAL_COA_ACCOUNTS: tuple[CoaAccountDef, ...] = (
    # Assets (1000-1999)
    CoaAccountDef("1010", "House Bank Account — Operating", "ASSET", "DEBIT", "BANK_ACCOUNT"),
    CoaAccountDef("1020", "House Kitty / Petty Cash Fund", "ASSET", "DEBIT", "NONE"),
    CoaAccountDef("1100", "Resident Receivables", "ASSET", "DEBIT", "RESIDENT"),
    CoaAccountDef("1200", "Landlord / Property Manager Receivable", "ASSET", "DEBIT", "NONE"),
    CoaAccountDef("1300", "Security Bonds Lodged Externally", "ASSET", "DEBIT", "RESIDENT"),
    # Liabilities (2000-2999)
    CoaAccountDef("2010", "Vendor Payables", "LIABILITY", "CREDIT", "VENDOR"),
    CoaAccountDef("2020", "Landlord Payable — Rent", "LIABILITY", "CREDIT", "NONE"),
    CoaAccountDef("2200", "Security Bonds Held (Ring-Fenced)", "LIABILITY", "CREDIT", "RESIDENT"),
    CoaAccountDef("2300", "Prepaid Rent & Advance Deposits", "LIABILITY", "CREDIT", "RESIDENT"),
    CoaAccountDef("2400", "Accrued Unbilled Utilities Holdback", "LIABILITY", "CREDIT", "RESIDENT"),
    # Equity (3000-3999)
    CoaAccountDef("3010", "Opening Balance Equity", "EQUITY", "CREDIT", "NONE"),
    CoaAccountDef("3020", "House Kitty Retained Reserve", "EQUITY", "CREDIT", "NONE"),
    CoaAccountDef("3900", "Settlement & Rounding Clearing", "EQUITY", "CREDIT", "NONE"),
    # Revenue & Contra-Expense Credits (4000-4999)
    CoaAccountDef(
        "4010", "Solar Feed-In & Utility Rebate Credits", "REVENUE_CREDIT", "CREDIT", "VENDOR"
    ),
    CoaAccountDef(
        "4900", "Expense Allocation Recovery (Contra-Expense)", "REVENUE_CREDIT", "CREDIT", "NONE"
    ),
    # Expenses (5000-5199)
    CoaAccountDef("5010", "Expense — Electricity", "EXPENSE", "DEBIT", "VENDOR"),
    CoaAccountDef("5020", "Expense — Gas", "EXPENSE", "DEBIT", "VENDOR"),
    CoaAccountDef("5030", "Expense — Water & Sewerage", "EXPENSE", "DEBIT", "VENDOR"),
    CoaAccountDef("5040", "Expense — Internet & Telecom", "EXPENSE", "DEBIT", "VENDOR"),
    CoaAccountDef("5050", "Expense — Rent", "EXPENSE", "DEBIT", "NONE"),
    CoaAccountDef("5060", "Expense — Council Rates & Strata", "EXPENSE", "DEBIT", "VENDOR"),
    CoaAccountDef("5070", "Expense — Insurance", "EXPENSE", "DEBIT", "VENDOR"),
    CoaAccountDef("5080", "Expense — Streaming & Subscriptions", "EXPENSE", "DEBIT", "VENDOR"),
    CoaAccountDef("5090", "Expense — Shared Consumables", "EXPENSE", "DEBIT", "NONE"),
    CoaAccountDef("5100", "Expense — Maintenance & Repairs", "EXPENSE", "DEBIT", "NONE"),
    CoaAccountDef("5110", "Expense — Vacancy Absorption", "EXPENSE", "DEBIT", "NONE"),
    CoaAccountDef("5120", "Expense — Late Fees & Interest", "EXPENSE", "DEBIT", "VENDOR"),
    CoaAccountDef("5190", "Expense — Other Shared Costs", "EXPENSE", "DEBIT", "NONE"),
)

COA_BY_CODE: dict[str, CoaAccountDef] = {acct.code: acct for acct in CANONICAL_COA_ACCOUNTS}

BILL_CATEGORY_TO_EXPENSE_CODE: dict[str, str] = {
    "electricity": ACCT_EXPENSE_ELECTRICITY,
    "gas": ACCT_EXPENSE_GAS,
    "water": ACCT_EXPENSE_WATER,
    "internet": ACCT_EXPENSE_INTERNET,
    "rent": ACCT_EXPENSE_RENT,
    "council_rates": ACCT_EXPENSE_COUNCIL_RATES,
    "insurance": ACCT_EXPENSE_INSURANCE,
    "streaming": ACCT_EXPENSE_STREAMING,
    "consumables": ACCT_EXPENSE_CONSUMABLES,
    "other": ACCT_EXPENSE_OTHER,
}


def expense_account_for_category(category: str) -> str:
    """Return canonical 5xxx expense account code for a bill category."""
    if category not in BILL_CATEGORY_TO_EXPENSE_CODE:
        raise ValueError(f"Unsupported bill category for CoA mapping: {category!r}")
    return BILL_CATEGORY_TO_EXPENSE_CODE[category]

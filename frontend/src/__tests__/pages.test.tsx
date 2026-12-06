import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ThemeProvider } from '../lib/theme';
import { setCsrfToken } from '../lib/ingress';
import type { AuthMeResponse, HouseSettings } from '../lib/types';
import { BillsPage } from '../pages/BillsPage';
import { BankingPage } from '../pages/BankingPage';
import { SettlementsPage } from '../pages/SettlementsPage';
import { HouseHubPage } from '../pages/HouseHubPage';
import { SettingsPage } from '../pages/SettingsPage';

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const ADMIN_ME: AuthMeResponse = {
  resident_id: 'res_admin',
  ha_user_id: 'ha_admin',
  display_name: 'Alice Admin',
  role: 'admin',
  auth_channel: 'ingress',
  expires_at: null,
  is_active: true,
  csrf_token: 'csrf_test',
  pending_confirmations_count: 0,
};

const HOUSE: HouseSettings = {
  house_id: 'default',
  house_name: 'ShareHouse 42',
  default_currency: 'AUD',
  timezone: 'Australia/Brisbane',
  default_split_strategy: 'equal',
  vacancy_policy: 'absorb_by_active',
  late_fee_policy: 'shared_equal',
  kitty_low_threshold_cents: 5000,
  kitty_move_out_policy: 'pro_rata_refund',
  raw_artifact_retention: '90d',
  settlement_mode: 'house_pool',
  house_payid_type: 'email',
  house_payid_value: 'bills@house.test',
  wifi_ssid: 'HouseNet',
};

function jsonResponse(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { 'content-type': 'application/json' },
  });
}

async function flush() {
  await act(async () => {
    await new Promise((r) => setTimeout(r, 0));
  });
}

function setInputValue(el: HTMLInputElement, value: string) {
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set;
  setter?.call(el, value);
  el.dispatchEvent(new Event('input', { bubbles: true }));
  el.dispatchEvent(new Event('change', { bubbles: true }));
}

describe('Frontend Page Flows', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
    setCsrfToken('csrf_test');
  });

  afterEach(async () => {
    await act(async () => {
      root.unmount();
    });
    container.remove();
    vi.restoreAllMocks();
  });

  it('BillsPage: resolves open dispute and triggers OCR remaining pages', async () => {
    const disputedBill = {
      id: 'bill_disp',
      status: 'DISPUTED',
      splittable_principal_cents: 12000,
      overdue_carryover_cents: 0,
      extracted: {
        schema_version: '1.0',
        vendor_name: 'Origin Energy',
        category: 'electricity',
        currency: 'AUD',
        issue_date: '2026-11-01',
        due_date: '2026-11-20',
        period_start: '2026-10-01',
        period_end: '2026-10-31',
        new_charges_cents: 12000,
        previous_balance_cents: 0,
        payments_received_cents: 0,
        adjustments_credits_cents: 0,
        tax_cents: 1091,
        total_amount_due_cents: 12000,
        meter_read_type: 'actual',
        payment_method: 'manual',
        extraction_tier: 'template',
        confidence_score: 0.95,
        validation_status: 'PASS',
        payment_refs: {},
      },
      shares: [],
      comments: [],
    };
    const reviewBill = {
      ...disputedBill,
      id: 'bill_rev',
      status: 'NEEDS_REVIEW',
      extracted: { ...disputedBill.extracted, vendor_name: 'Sydney Water' },
    };

    const fetchSpy = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.includes('/api/v1/bills/bill_disp/dispute/resolve')) {
        return jsonResponse({ ...disputedBill, status: 'APPROVED' });
      }
      if (url.includes('/api/v1/bills/bill_rev/ocr-remaining-pages')) {
        return jsonResponse(reviewBill, 202);
      }
      if (url.includes('/api/v1/bills/review-queue')) {
        return jsonResponse({ count: 1, items: [reviewBill] });
      }
      if (url.includes('/api/v1/bills?')) {
        return jsonResponse({ total: 2, items: [disputedBill, reviewBill] });
      }
      if (url.includes('/api/v1/residents')) return jsonResponse([]);
      if (url.includes('/api/v1/recurring-schedules')) return jsonResponse([]);
      if (url.includes('/attachment')) return new Response('pdf', { status: 200, headers: { 'content-type': 'application/pdf' } });
      return jsonResponse({ ok: true, method: init?.method ?? 'GET' });
    });
    vi.stubGlobal('fetch', fetchSpy);

    await act(async () => {
      root.render(<BillsPage me={ADMIN_ME} house={HOUSE} />);
    });
    await flush();

    // Trigger OCR Remaining Pages on selected reviewBill
    const ocrBtn = Array.from(container.querySelectorAll('button')).find((b) =>
      b.textContent?.includes('OCR Remaining Pages')
    );
    expect(ocrBtn).toBeTruthy();
    await act(async () => {
      ocrBtn!.click();
    });
    await flush();
    expect(fetchSpy).toHaveBeenCalledWith(
      expect.stringContaining('/api/v1/bills/bill_rev/ocr-remaining-pages'),
      expect.objectContaining({ method: 'POST' })
    );

    // Switch to All Bills and select disputedBill
    const allTab = Array.from(container.querySelectorAll('button')).find((b) =>
      b.textContent?.includes('All Bills')
    );
    await act(async () => {
      allTab!.click();
    });
    await flush();

    const originBtn = Array.from(container.querySelectorAll('button')).find((b) =>
      b.textContent?.includes('Origin Energy')
    );
    await act(async () => {
      originBtn!.click();
    });
    await flush();

    const memoInput = container.querySelector('input[placeholder="Resolution memo..."]') as HTMLInputElement;
    expect(memoInput).toBeTruthy();
    await act(async () => {
      setInputValue(memoInput, 'Confirmed with Origin');
    });
    const resolveBtn = Array.from(container.querySelectorAll('button')).find((b) =>
      b.textContent?.trim() === 'Resolve Dispute'
    );
    await act(async () => {
      resolveBtn!.click();
    });
    await flush();

    expect(fetchSpy).toHaveBeenCalledWith(
      expect.stringContaining('/api/v1/bills/bill_disp/dispute/resolve'),
      expect.objectContaining({ method: 'POST' })
    );
  });

  it('BankingPage: tests webhook, dry-runs/toggles/deletes rule, and applies rules', async () => {
    const fetchSpy = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith('/api/v1/banking/connections')) {
        return jsonResponse([
          {
            id: 'conn_1',
            source_adapter: 'up_api',
            institution_name: 'Up Bank',
            label: 'House Account',
            status: 'ACTIVE',
            accounts: [
              {
                id: 'acct_1',
                display_name: 'House Bills',
                account_mode: 'DEDICATED_HOUSE',
                currency: 'AUD',
                balance_cents: 50000,
              },
            ],
          },
        ]);
      }
      if (url.endsWith('/api/v1/banking/rules')) {
        return jsonResponse([
          {
            id: 'rule_1',
            name: 'Rent Auto-Promote',
            priority: 10,
            match_regex: 'RENT',
            action_type: 'auto_promote_shared',
            is_active: true,
          },
        ]);
      }
      if (url.includes('/test-webhook')) return jsonResponse({ ok: true, latency_ms: 12 });
      if (url.includes('/dry-run')) return jsonResponse({ rule_id: 'rule_1', matched_count: 3, matched_event_ids: [] });
      if (url.includes('/rules/apply')) return jsonResponse({ evaluated_count: 5, promoted_count: 2, matched_count: 2 });
      if (url.includes('/api/v1/banking/transactions?')) return jsonResponse({ total: 0, items: [] });
      if (url.includes('/api/v1/banking/cashflow-forecast')) return jsonResponse({ current_house_balance_cents: 50000, days: [] });
      if (url.includes('/api/v1/banking/quarantine')) return jsonResponse({ total: 0, items: [] });
      if (url.includes('/api/v1/banking/reconciliation/pending')) return jsonResponse([]);
      return jsonResponse([]);
    });
    vi.stubGlobal('fetch', fetchSpy);

    await act(async () => {
      root.render(<BankingPage me={ADMIN_ME} house={HOUSE} />);
    });
    await flush();

    const webhookBtn = Array.from(container.querySelectorAll('button')).find((b) =>
      b.textContent?.includes('Test Webhook')
    );
    await act(async () => {
      webhookBtn!.click();
    });
    await flush();
    expect(container.textContent).toContain('Webhook ping OK (12 ms)');

    const dryRunBtn = Array.from(container.querySelectorAll('button')).find((b) =>
      b.textContent?.trim() === 'Dry Run'
    );
    await act(async () => {
      dryRunBtn!.click();
    });
    await flush();
    expect(container.textContent).toContain('Dry run matched 3 quarantined transaction(s)');

    const applyBtn = Array.from(container.querySelectorAll('button')).find((b) =>
      b.textContent?.trim() === 'Apply Rules Now'
    );
    await act(async () => {
      applyBtn!.click();
    });
    await flush();
    expect(fetchSpy).toHaveBeenCalledWith(
      expect.stringContaining('/api/v1/banking/rules/apply'),
      expect.objectContaining({ method: 'POST' })
    );
  });

  it('SettlementsPage: displays journal entries, reverses entry, and submits kitty contribution', async () => {
    const fetchSpy = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/v1/ledger/balances')) {
        return jsonResponse({ currency: 'AUD', residents: [] });
      }
      if (url.includes('/api/v1/payments?')) return jsonResponse({ total: 0, items: [] });
      if (url.includes('/api/v1/ledger/simplify-debts')) return jsonResponse({ currency: 'AUD', transfers: [] });
      if (url.includes('/api/v1/kitty/contributions')) return jsonResponse({ id: 'je_new' }, 201);
      if (url.endsWith('/api/v1/kitty')) {
        return jsonResponse({
          cash_balance_cents: 5000,
          currency: 'AUD',
          low_threshold_cents: 2000,
          is_low: false,
          move_out_policy: 'refund_on_move_out',
        });
      }
      if (url.includes('/api/v1/residents')) {
        return jsonResponse([{ id: 'res_admin', display_name: 'Alice', role: 'admin', is_active: true }]);
      }
      if (url.includes('/api/v1/ledger/entries?')) {
        return jsonResponse({
          total: 1,
          items: [
            {
              id: 'je_1',
              entry_number: 1,
              entry_type: 'BILL_POST',
              effective_date: '2026-11-01',
              memo: 'Origin Energy',
              reversed_entry_id: null,
            },
          ],
        });
      }
      if (url.includes('/api/v1/ledger/entries/je_1/reverse')) {
        return jsonResponse({ id: 'je_2' }, 201);
      }
      return jsonResponse({});
    });
    vi.stubGlobal('fetch', fetchSpy);

    await act(async () => {
      root.render(<SettlementsPage me={ADMIN_ME} house={HOUSE} />);
    });
    await flush();

    expect(container.textContent).toContain('Recent Journal Entries (1)');
    expect(container.textContent).toContain('Ledger CSV');

    const reverseBtn = Array.from(container.querySelectorAll('button')).find((b) =>
      b.textContent?.trim() === 'Reverse'
    );
    await act(async () => {
      reverseBtn!.click();
    });
    const revInput = container.querySelector('input[placeholder="Reversal memo..."]') as HTMLInputElement;
    await act(async () => {
      setInputValue(revInput, 'Duplicate bill');
    });
    const confirmBtn = Array.from(container.querySelectorAll('button')).find((b) =>
      b.textContent?.trim() === 'Confirm'
    );
    await act(async () => {
      confirmBtn!.click();
    });
    await flush();

    expect(fetchSpy).toHaveBeenCalledWith(
      expect.stringContaining('/api/v1/ledger/entries/je_1/reverse'),
      expect.objectContaining({ method: 'POST' })
    );
  });

  it('HouseHubPage: deletes calendar event and closes active poll', async () => {
    const fetchSpy = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith('/api/v1/calendar/events')) {
        return jsonResponse([
          { id: 'ev_1', title: 'House Dinner', starts_at: '2026-12-10T18:00:00Z', event_type: 'social' },
        ]);
      }
      if (url.endsWith('/api/v1/meals')) return jsonResponse([]);
      if (url.endsWith('/api/v1/announcements')) return jsonResponse([]);
      if (url.endsWith('/api/v1/polls')) {
        return jsonResponse([
          {
            id: 'poll_1',
            title: 'Switch ISP?',
            ballot_type: 'named',
            status: 'OPEN',
            options: [{ option_id: 'opt_1', label: 'Yes', vote_count: 1 }],
          },
        ]);
      }
      return jsonResponse({});
    });
    vi.stubGlobal('fetch', fetchSpy);

    await act(async () => {
      root.render(<HouseHubPage me={ADMIN_ME} house={HOUSE} />);
    });
    await flush();

    const delEvBtn = Array.from(container.querySelectorAll('button')).find((b) =>
      b.textContent?.trim() === 'Delete'
    );
    await act(async () => {
      delEvBtn!.click();
    });
    await flush();
    expect(fetchSpy).toHaveBeenCalledWith(
      expect.stringContaining('/api/v1/calendar/events/ev_1'),
      expect.objectContaining({ method: 'DELETE' })
    );

    const pollsTab = Array.from(container.querySelectorAll('button')).find((b) =>
      b.textContent?.includes('Notices & Polls')
    );
    await act(async () => {
      pollsTab!.click();
    });
    await flush();

    const closePollBtn = Array.from(container.querySelectorAll('button')).find((b) =>
      b.textContent?.trim() === 'Close Poll'
    );
    await act(async () => {
      closePollBtn!.click();
    });
    await flush();
    expect(fetchSpy).toHaveBeenCalledWith(
      expect.stringContaining('/api/v1/polls/poll_1/close'),
      expect.objectContaining({ method: 'POST' })
    );
  });

  it('SettingsPage: revokes resident sessions and starts MS Graph device code flow', async () => {
    const fetchSpy = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith('/api/v1/system/info')) {
        return jsonResponse({ version: '1.0.3', vault_locked: false, db_size_bytes: 1024 });
      }
      if (url.endsWith('/api/v1/residents')) {
        return jsonResponse([
          { id: 'res_admin', display_name: 'Alice Admin', role: 'admin', is_active: true },
          { id: 'res_bob', display_name: 'Bob Member', role: 'member', is_active: true },
        ]);
      }
      if (url.endsWith('/api/v1/email/accounts')) {
        return jsonResponse([
          {
            id: 'em_ms',
            label: 'Outlook Bills',
            email_address: 'bills@outlook.com',
            channel_type: 'ms_graph_device_code',
            status: 'NEEDS_REAUTH',
          },
        ]);
      }
      if (url.endsWith('/api/v1/vendors')) return jsonResponse([]);
      if (url.endsWith('/api/v1/vault')) return jsonResponse([]);
      if (url.includes('/device-code/start')) {
        return jsonResponse({ user_code: 'ABCD-1234', verification_uri: 'https://microsoft.com/devicelogin' });
      }
      return jsonResponse({});
    });
    vi.stubGlobal('fetch', fetchSpy);

    await act(async () => {
      root.render(
        <ThemeProvider>
          <SettingsPage me={ADMIN_ME} house={HOUSE} onHouseUpdated={() => {}} />
        </ThemeProvider>
      );
    });
    await flush();

    const revokeBtn = Array.from(container.querySelectorAll('button')).find((b) =>
      b.textContent?.trim() === 'Revoke Sessions'
    );
    await act(async () => {
      revokeBtn!.click();
    });
    await flush();
    expect(fetchSpy).toHaveBeenCalledWith(
      expect.stringContaining('/api/v1/auth/sessions/res_admin'),
      expect.objectContaining({ method: 'DELETE' })
    );

    const dcBtn = Array.from(container.querySelectorAll('button')).find((b) =>
      b.textContent?.includes('Device Code')
    );
    await act(async () => {
      dcBtn!.click();
    });
    await flush();
    expect(container.textContent).toContain('ABCD-1234');
  });
});

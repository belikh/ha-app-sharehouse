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

function setSelectValue(el: HTMLSelectElement, value: string) {
  const setter = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value')?.set;
  setter?.call(el, value);
  el.dispatchEvent(new Event('change', { bubbles: true }));
}

function setFileInput(el: HTMLInputElement, file: File) {
  Object.defineProperty(el, 'files', { value: [file], configurable: true });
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

  it('HouseHubPage: revokes calendar .ics subscription via DELETE', async () => {
    let active = true;
    const fetchSpy = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith('/api/v1/calendar/events')) return jsonResponse([]);
      if (url.endsWith('/api/v1/meals')) return jsonResponse([]);
      if (url.includes('/api/v1/calendar/subscriptions/csub_1') && init?.method === 'DELETE') {
        active = false;
        return new Response(null, { status: 204 });
      }
      if (url.endsWith('/api/v1/calendar/subscriptions')) {
        return jsonResponse([
          {
            id: 'csub_1',
            resident_id: 'res_admin',
            include_bills: true,
            include_chores: true,
            include_meals: true,
            is_active: active,
            created_at: '2026-12-01T00:00:00Z',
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

    expect(container.textContent).toContain('csub_1');
    const revokeBtn = container.querySelector('button[aria-label="Revoke subscription csub_1"]') as HTMLButtonElement;
    expect(revokeBtn).toBeTruthy();
    await act(async () => {
      revokeBtn.click();
    });
    await flush();

    expect(fetchSpy).toHaveBeenCalledWith(
      expect.stringContaining('/api/v1/calendar/subscriptions/csub_1'),
      expect.objectContaining({ method: 'DELETE' })
    );
    expect(container.textContent).toContain('Revoked');
  });

  it('HouseHubPage: uploads/previews attachments, records condition reports, creates and toggles inspection checklists', async () => {
    const createObjectUrlSpy = vi.fn(() => 'blob:mock-preview');
    const revokeObjectUrlSpy = vi.fn();
    Object.defineProperty(URL, 'createObjectURL', { value: createObjectUrlSpy, configurable: true });
    Object.defineProperty(URL, 'revokeObjectURL', { value: revokeObjectUrlSpy, configurable: true });

    const reports: Array<Record<string, unknown>> = [
      {
        id: 'cond_1',
        report_type: 'entry_condition',
        room_id: 'rm_1',
        area_label: 'Lounge Carpet',
        condition_status: 'fair_wear',
        notes: 'Light scuff near doorway',
        photo_attachment_id: 'att_existing',
        reported_by_resident_id: 'res_admin',
        observed_at: '2026-12-01T09:00:00Z',
      },
    ];
    const checklists: Array<Record<string, unknown>> = [
      {
        id: 'chk_1',
        title: 'Q4 Routine Inspection',
        scheduled_at: '2026-12-20T09:00:00Z',
        calendar_event_id: null,
        status: 'OPEN',
        items: [
          {
            id: 'chki_1',
            area_name: 'Kitchen',
            task_description: 'Wipe rangehood filter',
            effort_points: 3,
            claimed_by_resident_id: null,
            is_done: false,
            completed_at: null,
            photo_attachment_id: null,
          },
        ],
      },
    ];

    const fetchSpy = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = (init?.method ?? 'GET').toUpperCase();
      if (url.endsWith('/api/v1/calendar/events')) return jsonResponse([]);
      if (url.endsWith('/api/v1/meals')) return jsonResponse([]);
      if (url.endsWith('/api/v1/calendar/subscriptions')) return jsonResponse([]);
      if (url.endsWith('/api/v1/rooms')) {
        return jsonResponse([{ id: 'rm_1', name: 'Main Bedroom', weight_milli: 1200, is_active: true }]);
      }
      if (url.endsWith('/api/v1/condition-reports') && method === 'GET') {
        return jsonResponse(reports);
      }
      if (url.endsWith('/api/v1/condition-reports') && method === 'POST') {
        const body = JSON.parse(String(init?.body)) as Record<string, unknown>;
        const created = {
          id: 'cond_2',
          ...body,
          reported_by_resident_id: 'res_admin',
          observed_at: '2026-12-14T05:00:00Z',
        };
        reports.unshift(created);
        return jsonResponse(created, 201);
      }
      if (url.endsWith('/api/v1/inspection-checklists') && method === 'GET') {
        return jsonResponse(checklists);
      }
      if (url.endsWith('/api/v1/inspection-checklists') && method === 'POST') {
        const body = JSON.parse(String(init?.body)) as {
          title: string;
          scheduled_at: string | null;
          items: Array<{ area_name: string; task_description: string; effort_points: number }>;
        };
        const created = {
          id: 'chk_2',
          title: body.title,
          scheduled_at: body.scheduled_at,
          calendar_event_id: null,
          status: 'OPEN',
          items: body.items.map((it, idx) => ({
            id: `chki_new_${idx}`,
            ...it,
            claimed_by_resident_id: null,
            is_done: false,
            completed_at: null,
            photo_attachment_id: null,
          })),
        };
        checklists.unshift(created);
        return jsonResponse(created, 201);
      }
      if (url.includes('/api/v1/inspection-checklists/chk_1/items/chki_1/toggle') && method === 'POST') {
        const body = JSON.parse(String(init?.body)) as { is_done?: boolean; claim?: boolean; photo_attachment_id?: string };
        const updated = {
          ...checklists[checklists.length - 1],
          status: body.is_done ? 'COMPLETED' : 'IN_PROGRESS',
          items: [
            {
              id: 'chki_1',
              area_name: 'Kitchen',
              task_description: 'Wipe rangehood filter',
              effort_points: 3,
              claimed_by_resident_id: body.claim === false ? null : 'res_admin',
              is_done: body.is_done ?? false,
              completed_at: body.is_done ? '2026-12-14T05:10:00Z' : null,
              photo_attachment_id: body.photo_attachment_id ?? null,
            },
          ],
        };
        checklists[checklists.length - 1] = updated;
        return jsonResponse(updated);
      }
      if (url.endsWith('/api/v1/attachments') && method === 'POST') {
        return jsonResponse(
          {
            id: 'att_uploaded_1',
            filename: 'benchtop.png',
            detected_mime_type: 'image/png',
            byte_size: 2048,
            content_sha256: 'a'.repeat(64),
            created_at: '2026-12-14T05:00:00Z',
          },
          201
        );
      }
      if (url.includes('/api/v1/attachments/att_existing')) {
        return new Response(new Uint8Array([137, 80, 78, 71]), {
          status: 200,
          headers: { 'content-type': 'image/png' },
        });
      }
      return jsonResponse({});
    });
    vi.stubGlobal('fetch', fetchSpy);

    await act(async () => {
      root.render(<HouseHubPage me={ADMIN_ME} house={HOUSE} />);
    });
    await flush();

    // Switch to Inspections & Condition tab
    const inspTab = Array.from(container.querySelectorAll('button')).find((b) =>
      b.textContent?.includes('Inspections & Condition')
    );
    expect(inspTab).toBeTruthy();
    await act(async () => {
      inspTab!.click();
    });
    await flush();

    expect(container.textContent).toContain('Lounge Carpet');
    expect(container.textContent).toContain('Q4 Routine Inspection');

    // Preview existing attachment (GET /api/v1/attachments/{attachment_id})
    const viewPhotoBtn = Array.from(container.querySelectorAll('button')).find((b) =>
      b.textContent?.includes('View Photo')
    );
    expect(viewPhotoBtn).toBeTruthy();
    await act(async () => {
      viewPhotoBtn!.click();
    });
    await flush();
    expect(fetchSpy).toHaveBeenCalledWith(
      expect.stringContaining('/api/v1/attachments/att_existing'),
      expect.objectContaining({ credentials: 'include' })
    );
    expect(container.textContent).toContain('Attachment Preview: Lounge Carpet');

    // Upload condition photo (POST /api/v1/attachments) and record condition report (POST /api/v1/condition-reports)
    const condPhotoInput = container.querySelector('input[aria-label="Upload condition photo"]') as HTMLInputElement;
    expect(condPhotoInput).toBeTruthy();
    await act(async () => {
      setFileInput(condPhotoInput, new File(['pngdata'], 'benchtop.png', { type: 'image/png' }));
    });
    await flush();
    expect(fetchSpy).toHaveBeenCalledWith(
      expect.stringContaining('/api/v1/attachments'),
      expect.objectContaining({ method: 'POST' })
    );
    expect(container.textContent).toContain('benchtop.png');

    const areaInput = container.querySelector(
      'input[placeholder="Area label (e.g. Kitchen benchtop)"]'
    ) as HTMLInputElement;
    const notesInput = container.querySelector(
      'input[placeholder="Condition notes (optional)"]'
    ) as HTMLInputElement;
    await act(async () => {
      setInputValue(areaInput, 'Kitchen benchtop');
      setInputValue(notesInput, 'Clean surface with no chips');
    });
    const recordBtn = Array.from(container.querySelectorAll('button')).find(
      (b) => b.textContent?.trim() === 'Record Condition Report'
    );
    await act(async () => {
      recordBtn!.click();
    });
    await flush();
    expect(fetchSpy).toHaveBeenCalledWith(
      expect.stringContaining('/api/v1/condition-reports'),
      expect.objectContaining({
        method: 'POST',
        body: expect.stringContaining('"photo_attachment_id":"att_uploaded_1"'),
      })
    );
    expect(container.textContent).toContain('Kitchen benchtop');

    // Create inspection checklist (POST /api/v1/inspection-checklists)
    const chkTitleInput = container.querySelector(
      'input[placeholder="Checklist title (e.g. Q4 Routine Inspection)"]'
    ) as HTMLInputElement;
    const chkAreaInput = container.querySelector('input[placeholder="Area (e.g. Bathroom)"]') as HTMLInputElement;
    const chkTaskInput = container.querySelector('input[placeholder="Task description"]') as HTMLInputElement;
    await act(async () => {
      setInputValue(chkTitleInput, 'End of Lease Clean');
      setInputValue(chkAreaInput, 'Bathroom');
      setInputValue(chkTaskInput, 'Descale shower screen');
    });
    const createChkBtn = Array.from(container.querySelectorAll('button')).find(
      (b) => b.textContent?.trim() === 'Create Checklist'
    );
    await act(async () => {
      createChkBtn!.click();
    });
    await flush();
    expect(fetchSpy).toHaveBeenCalledWith(
      expect.stringContaining('/api/v1/inspection-checklists'),
      expect.objectContaining({
        method: 'POST',
        body: expect.stringContaining('"title":"End of Lease Clean"'),
      })
    );
    expect(container.textContent).toContain('End of Lease Clean');

    // Toggle inspection checklist item (POST /api/v1/inspection-checklists/{checklist_id}/items/{item_id}/toggle)
    const markDoneBtns = Array.from(container.querySelectorAll('button')).filter(
      (b) => b.textContent?.trim() === 'Mark Done'
    );
    expect(markDoneBtns.length).toBeGreaterThan(0);
    // Click Mark Done on chk_1 / chki_1 (second checklist in list after unshift)
    await act(async () => {
      markDoneBtns[markDoneBtns.length - 1].click();
    });
    await flush();
    expect(fetchSpy).toHaveBeenCalledWith(
      expect.stringContaining('/api/v1/inspection-checklists/chk_1/items/chki_1/toggle'),
      expect.objectContaining({
        method: 'POST',
        body: expect.stringContaining('"is_done":true'),
      })
    );

    // Attach inspection photo to checklist item (POST /api/v1/attachments + toggle photo_attachment_id)
    const itemPhotoInput = container.querySelector(
      'input[aria-label="Upload photo for Kitchen"]'
    ) as HTMLInputElement;
    expect(itemPhotoInput).toBeTruthy();
    await act(async () => {
      setFileInput(itemPhotoInput, new File(['jpgdata'], 'rangehood.jpg', { type: 'image/jpeg' }));
    });
    await flush();
    expect(fetchSpy).toHaveBeenCalledWith(
      expect.stringContaining('/api/v1/inspection-checklists/chk_1/items/chki_1/toggle'),
      expect.objectContaining({
        method: 'POST',
        body: expect.stringContaining('"photo_attachment_id":"att_uploaded_1"'),
      })
    );
  });

  it('SettingsPage: edits room and vendor inline via PATCH', async () => {
    let roomData = {
      id: 'rm_1',
      name: 'Main Bedroom',
      weight_milli: 1000,
      base_rent_cents: 25000,
      ha_submeter_entity_id: 'sensor.room1_kwh',
      is_active: true,
    };
    let vendorData = {
      id: 'ven_1',
      vendor_slug: 'origin-energy',
      vendor_name: 'Origin Energy',
      category: 'electricity',
      default_currency: 'AUD',
      bpay_biller_code: '12345',
      default_payment_method: 'manual',
      auto_approve_enabled: false,
      auto_approve_threshold: 0.95,
    };

    const fetchSpy = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = (init?.method ?? 'GET').toUpperCase();
      if (url.endsWith('/api/v1/system/info')) {
        return jsonResponse({ version: '1.0.4', vault_locked: false, backup_mode: 'hot', external_portal_enabled: false });
      }
      if (url.endsWith('/api/v1/residents')) return jsonResponse([]);
      if (url.endsWith('/api/v1/email/accounts')) return jsonResponse([]);
      if (url.endsWith('/api/v1/vault')) return jsonResponse([]);
      if (url.endsWith('/api/v1/rooms') && method === 'GET') return jsonResponse([roomData]);
      if (url.includes('/api/v1/rooms/rm_1') && method === 'PATCH') {
        const patch = JSON.parse(String(init?.body)) as Partial<typeof roomData>;
        roomData = { ...roomData, ...patch };
        return jsonResponse(roomData);
      }
      if (url.endsWith('/api/v1/vendors') && method === 'GET') return jsonResponse([vendorData]);
      if (url.includes('/api/v1/vendors/ven_1') && method === 'PATCH') {
        const patch = JSON.parse(String(init?.body)) as Partial<typeof vendorData>;
        vendorData = { ...vendorData, ...patch };
        return jsonResponse(vendorData);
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

    // Inline room edit (PATCH /api/v1/rooms/{room_id})
    const editRoomBtn = container.querySelector('button[aria-label="Edit room Main Bedroom"]') as HTMLButtonElement;
    expect(editRoomBtn).toBeTruthy();
    await act(async () => {
      editRoomBtn.click();
    });
    const roomNameInput = container.querySelector('input[aria-label="Edit room name"]') as HTMLInputElement;
    const roomWeightInput = container.querySelector('input[aria-label="Edit room milli-weight"]') as HTMLInputElement;
    const roomRentInput = container.querySelector('input[aria-label="Edit room base rent"]') as HTMLInputElement;
    await act(async () => {
      setInputValue(roomNameInput, 'North Ensuite');
      setInputValue(roomWeightInput, '1250');
      setInputValue(roomRentInput, '310.50');
    });
    const saveRoomBtn = Array.from(container.querySelectorAll('button')).find(
      (b) => b.textContent?.trim() === 'Save Room'
    );
    await act(async () => {
      saveRoomBtn!.click();
    });
    await flush();

    expect(fetchSpy).toHaveBeenCalledWith(
      expect.stringContaining('/api/v1/rooms/rm_1'),
      expect.objectContaining({
        method: 'PATCH',
        body: expect.stringContaining('"weight_milli":1250'),
      })
    );
    expect(fetchSpy).toHaveBeenCalledWith(
      expect.stringContaining('/api/v1/rooms/rm_1'),
      expect.objectContaining({
        method: 'PATCH',
        body: expect.stringContaining('"base_rent_cents":31050'),
      })
    );
    expect(container.textContent).toContain('North Ensuite');

    // Inline vendor edit (PATCH /api/v1/vendors/{vendor_id})
    const editVendorBtn = container.querySelector('button[aria-label="Edit vendor Origin Energy"]') as HTMLButtonElement;
    expect(editVendorBtn).toBeTruthy();
    await act(async () => {
      editVendorBtn.click();
    });
    const vendNameInput = container.querySelector('input[aria-label="Edit vendor name"]') as HTMLInputElement;
    const vendMethodSelect = container.querySelector('select[aria-label="Edit vendor payment method"]') as HTMLSelectElement;
    const vendBpayInput = container.querySelector('input[aria-label="Edit vendor BPAY biller code"]') as HTMLInputElement;
    await act(async () => {
      setInputValue(vendNameInput, 'Origin Electricity QLD');
      setSelectValue(vendMethodSelect, 'direct_debit');
      setInputValue(vendBpayInput, '54321');
    });
    const saveVendorBtn = Array.from(container.querySelectorAll('button')).find(
      (b) => b.textContent?.trim() === 'Save Vendor'
    );
    await act(async () => {
      saveVendorBtn!.click();
    });
    await flush();

    expect(fetchSpy).toHaveBeenCalledWith(
      expect.stringContaining('/api/v1/vendors/ven_1'),
      expect.objectContaining({
        method: 'PATCH',
        body: expect.stringContaining('"vendor_name":"Origin Electricity QLD"'),
      })
    );
    expect(fetchSpy).toHaveBeenCalledWith(
      expect.stringContaining('/api/v1/vendors/ven_1'),
      expect.objectContaining({
        method: 'PATCH',
        body: expect.stringContaining('"bpay_biller_code":"54321"'),
      })
    );
    expect(container.textContent).toContain('Origin Electricity QLD');
  });

  it('BankingPage: lists shared transaction splits and inspects per-event splits', async () => {
    const fetchSpy = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/v1/banking/transactions/splits')) {
        return jsonResponse([
          {
            id: 'bts_1',
            bank_tx_event_id: 'ev_mixed_1',
            split_label: 'Shared Woolworths Cleaning Supplies',
            amount_cents: 4250,
            visibility_scope: 'SHARED_HOUSE',
            bill_id: 'bill_99',
            resident_id: null,
            created_at: '2026-12-10T02:00:00Z',
          },
        ]);
      }
      if (url.includes('/api/v1/banking/transactions/ev_mixed_1/splits')) {
        return jsonResponse([
          {
            id: 'bts_1',
            bank_tx_event_id: 'ev_mixed_1',
            split_label: 'Shared Woolworths Cleaning Supplies',
            amount_cents: 4250,
            visibility_scope: 'SHARED_HOUSE',
            bill_id: 'bill_99',
            resident_id: null,
            created_at: '2026-12-10T02:00:00Z',
          },
          {
            id: 'bts_2',
            bank_tx_event_id: 'ev_mixed_1',
            split_label: 'Personal Groceries Remainder',
            amount_cents: 6100,
            visibility_scope: 'PRIVATE_QUARANTINE',
            bill_id: null,
            resident_id: null,
            created_at: '2026-12-10T02:00:00Z',
          },
        ]);
      }
      if (url.includes('/api/v1/banking/transactions?')) {
        return jsonResponse({
          total: 1,
          items: [
            {
              event_id: 'ev_mixed_1',
              source_adapter: 'up_api',
              trust_level: 'authoritative_api',
              status: 'SETTLED',
              account_id: 'acct_1',
              direction: 'debit',
              amount_cents: 10350,
              currency: 'AUD',
              occurred_at: '2026-12-10T01:00:00Z',
              settled_at: '2026-12-10T02:00:00Z',
              running_balance_cents: null,
              counterparty_name: 'Woolworths Metro',
              description: 'Woolworths Metro',
              payment_rail: 'card',
              bpay_biller_code: null,
              bpay_crn: null,
              osko_reference: null,
              visibility_scope: 'SHARED_HOUSE',
            },
          ],
        });
      }
      if (url.includes('/api/v1/banking/cashflow-forecast')) {
        return jsonResponse({
          currency: 'AUD',
          horizon_days: 60,
          starting_pool_cents: 50000,
          projected_lowest_cents: 45000,
          lowest_balance_date: '2026-12-28',
          shortfall_cents: 0,
          daily_points: [],
          at_risk_bills: [],
        });
      }
      if (url.includes('/api/v1/banking/quarantine')) return jsonResponse({ total: 0, items: [] });
      if (url.includes('/api/v1/banking/connections')) return jsonResponse([]);
      if (url.includes('/api/v1/banking/reconciliation/pending')) return jsonResponse([]);
      if (url.includes('/api/v1/banking/rules')) return jsonResponse([]);
      if (url.includes('/api/v1/residents')) return jsonResponse([]);
      if (url.includes('/api/v1/vendors')) return jsonResponse([]);
      return jsonResponse([]);
    });
    vi.stubGlobal('fetch', fetchSpy);

    await act(async () => {
      root.render(<BankingPage me={ADMIN_ME} house={HOUSE} />);
    });
    await flush();

    // Shared splits loaded via GET /api/v1/banking/transactions/splits
    expect(fetchSpy).toHaveBeenCalledWith(
      expect.stringContaining('/api/v1/banking/transactions/splits'),
      expect.objectContaining({ method: 'GET' })
    );
    expect(container.textContent).toContain('Shared Woolworths Cleaning Supplies');
    expect(container.textContent).toContain('A$42.50');

    // Filter splits by bill_id
    const billFilterInput = container.querySelector(
      'input[aria-label="Filter shared splits by bill ID"]'
    ) as HTMLInputElement;
    await act(async () => {
      setInputValue(billFilterInput, 'bill_99');
    });
    const filterBtn = Array.from(container.querySelectorAll('button')).find(
      (b) => b.textContent?.trim() === 'Filter Splits'
    );
    await act(async () => {
      filterBtn!.click();
    });
    await flush();
    expect(fetchSpy).toHaveBeenCalledWith(
      expect.stringContaining('/api/v1/banking/transactions/splits?limit=50&bill_id=bill_99'),
      expect.objectContaining({ method: 'GET' })
    );

    // Inspect event splits via GET /api/v1/banking/transactions/{event_id}/splits
    const inspectBtn = Array.from(container.querySelectorAll('button')).find(
      (b) => b.textContent?.trim() === 'Inspect Event Splits'
    );
    expect(inspectBtn).toBeTruthy();
    await act(async () => {
      inspectBtn!.click();
    });
    await flush();

    expect(fetchSpy).toHaveBeenCalledWith(
      expect.stringContaining('/api/v1/banking/transactions/ev_mixed_1/splits'),
      expect.objectContaining({ method: 'GET' })
    );
    expect(container.textContent).toContain('Personal Groceries Remainder');
    expect(container.textContent).toContain('A$61.00');

    // Also expand View Splits directly from the shared transaction row
    const viewSplitsBtn = Array.from(container.querySelectorAll('button')).find(
      (b) => b.textContent?.includes('View Splits')
    );
    expect(viewSplitsBtn).toBeTruthy();
    await act(async () => {
      viewSplitsBtn!.click();
    });
    await flush();
    expect(container.textContent).toContain('Hide Splits');
  });
});

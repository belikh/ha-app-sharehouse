import { useCallback, useEffect, useState } from 'react';
import { Link } from 'react-router-dom';
import {
  Check,
  Copy,
  FileText,
  Inbox,
  Plus,
  Receipt,
  Sparkles,
  Wifi,
  Clock,
} from 'lucide-react';
import { apiFetch } from '../lib/ingress';
import {
  formatMinorUnits,
  formatMinorUnitsForInput,
  formatShortDate,
  parseMajorToMinorCents,
} from '../lib/format';
import type {
  AuthMeResponse,
  BillDetail,
  ChoreOccurrence,
  HouseSettings,
  LedgerBalancesResponse,
  PendingActionItem,
} from '../lib/types';
import { PendingActionsBanner } from '../components/PendingActionsBanner';
import { VaultBoyStatus } from '../components/VaultBoyStatus';
import { ErrorBanner } from '../components/ErrorBanner';

interface HomePageProps {
  me: AuthMeResponse;
  house: HouseSettings | null;
}

export function HomePage({ me, house }: HomePageProps) {
  const [balances, setBalances] = useState<LedgerBalancesResponse | null>(null);
  const [bills, setBills] = useState<BillDetail[]>([]);
  const [reviewCount, setReviewCount] = useState(0);
  const [chores, setChores] = useState<ChoreOccurrence[]>([]);
  const [pendingActions, setPendingActions] = useState<PendingActionItem[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [copiedMsg, setCopiedMsg] = useState<string | null>(null);
  const [markPaidOpen, setMarkPaidOpen] = useState(false);
  const [payAmount, setPayAmount] = useState('');
  const [payOsko, setPayOsko] = useState('SH-PAY-HOUSE');
  const [busy, setBusy] = useState(false);

  const currency = house?.default_currency ?? balances?.currency ?? 'AUD';

  const loadData = useCallback(async () => {
    setError(null);
    try {
      const pending = await apiFetch<PendingActionItem[]>('/api/v1/actions/pending?status=PENDING');
      setPendingActions(pending);

      if (me.role === 'guest') {
        const occ = await apiFetch<ChoreOccurrence[]>('/api/v1/chores/occurrences');
        setChores(occ.filter((c) => c.status !== 'COMPLETED' && c.status !== 'SKIPPED_AWAY').slice(0, 5));
        return;
      }

      if (me.role === 'former_tenant') {
        const bal = await apiFetch<LedgerBalancesResponse>('/api/v1/ledger/balances');
        setBalances(bal);
        return;
      }

      const [balRes, billsRes, choresRes] = await Promise.all([
        apiFetch<LedgerBalancesResponse>('/api/v1/ledger/balances'),
        apiFetch<{ total: number; items: BillDetail[] }>('/api/v1/bills?limit=10'),
        apiFetch<ChoreOccurrence[]>('/api/v1/chores/occurrences'),
      ]);
      setBalances(balRes);
      setBills(billsRes.items);
      setChores(
        choresRes.filter((c) => c.status !== 'COMPLETED' && c.status !== 'SKIPPED_AWAY').slice(0, 5)
      );

      if (me.role === 'admin') {
        const rq = await apiFetch<{ count: number }>('/api/v1/bills/review-queue');
        setReviewCount(rq.count);
      }
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to load dashboard.');
    }
  }, [me.role]);

  useEffect(() => {
    loadData();
  }, [loadData]);

  const myBalanceRow = balances?.residents.find((r) => r.resident_id === me.resident_id);
  const myOwedCents = myBalanceRow?.operational_receivable_cents ?? 0;

  const copyPayId = async () => {
    const payid = house?.house_payid_value || house?.house_bsb || 'Set PayID in Settings';
    const tag = `SH-${new Date().toISOString().slice(0, 7)}-HOUSE`;
    const text = `PayID: ${payid} | Ref: ${tag}`;
    try {
      await navigator.clipboard.writeText(text);
      setCopiedMsg(`Copied: ${text}`);
      setTimeout(() => setCopiedMsg(null), 3000);
    } catch {
      setCopiedMsg(text);
    }
  };

  const submitMarkPaid = async (e: React.FormEvent) => {
    e.preventDefault();
    const cents = parseMajorToMinorCents(payAmount, currency);
    if (!cents || cents <= 0) {
      setError('Enter a valid positive amount.');
      return;
    }
    setBusy(true);
    try {
      await apiFetch('/api/v1/payments', {
        method: 'POST',
        body: {
          payment_type: 'resident_inflow',
          amount_cents: cents,
          currency,
          resident_id: me.resident_id,
          osko_reference: payOsko || null,
          effective_date: new Date().toISOString().slice(0, 10),
        },
      });
      setMarkPaidOpen(false);
      setPayAmount('');
      await loadData();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to record payment.');
    } finally {
      setBusy(false);
    }
  };

  const completeChore = async (occurrenceId: string) => {
    setError(null);
    try {
      await apiFetch(`/api/v1/chores/occurrences/${encodeURIComponent(occurrenceId)}/complete`, {
        method: 'POST',
        body: { channel: me.auth_channel === 'external_portal' ? 'external_portal' : 'ingress_ui' },
        queueIfOffline: true,
        offlineLabel: 'Complete chore',
      });
      await loadData();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to complete chore.');
    }
  };

  if (me.role === 'guest') {
    return (
      <div className="space-y-4">
        <ErrorBanner message={error} />
        <PendingActionsBanner items={pendingActions} onResolved={loadData} />
        <div className="sh-card p-5 space-y-3">
          <div className="flex items-center justify-between">
            <h1 className="text-xl font-bold">Welcome to {house?.house_name || 'ShareHouse'}</h1>
            <VaultBoyStatus mood="privacy_lock" size={44} />
          </div>
          <p className="text-sm" style={{ color: 'var(--sh-text-muted)' }}>
            Guest access active until {me.expires_at ? formatShortDate(me.expires_at) : 'configured expiry'}.
          </p>
          <div className="rounded p-3 flex items-center gap-3" style={{ backgroundColor: 'var(--sh-surface-muted)' }}>
            <Wifi className="h-5 w-5" style={{ color: 'var(--sh-accent)' }} />
            <div className="text-sm">
              <div className="font-semibold">House Wi-Fi: {house?.wifi_ssid || 'Check House Info'}</div>
              <div className="text-xs" style={{ color: 'var(--sh-text-muted)' }}>
                View House Info, Calendar, and assigned chores in the navigation bar.
              </div>
            </div>
          </div>
        </div>

        <div className="sh-card p-4 space-y-2">
          <h2 className="text-sm font-semibold uppercase tracking-wide">Assigned Chores</h2>
          {chores.length === 0 ? (
            <p className="text-sm" style={{ color: 'var(--sh-text-muted)' }}>No guest chores assigned.</p>
          ) : (
            chores.map((c) => (
              <div key={c.id} className="flex items-center justify-between py-2 border-b last:border-b-0" style={{ borderColor: 'var(--sh-border)' }}>
                <div>
                  <div className="font-medium text-sm">{c.chore_name}</div>
                  <div className="text-xs" style={{ color: 'var(--sh-text-muted)' }}>Due {formatShortDate(c.due_at)}</div>
                </div>
                <button type="button" onClick={() => completeChore(c.id)} className="sh-btn-primary px-3 py-1 text-xs">
                  Mark Done
                </button>
              </div>
            ))
          )}
        </div>
      </div>
    );
  }

  if (me.role === 'former_tenant') {
    return (
      <div className="space-y-4">
        <ErrorBanner message={error} />
        <div className="sh-card p-5 space-y-3">
          <h1 className="text-xl font-bold">Former Tenant Settlement</h1>
          <p className="text-sm" style={{ color: 'var(--sh-text-muted)' }}>
            Read-only settlement access for your occupancy window. Account deactivates automatically once net balance reaches {formatMinorUnits(0, currency)}.
          </p>
          <div className="text-2xl font-bold font-mono">
            {formatMinorUnits(myOwedCents, currency)}
          </div>
          <div className="flex gap-2">
            <Link to="/settlements" className="sh-btn-primary px-4 py-2 text-sm">
              View Final Settlement & PDF
            </Link>
            <Link to="/bills" className="sh-btn-secondary px-4 py-2 text-sm">
              Historical Bills
            </Link>
          </div>
        </div>
      </div>
    );
  }

  return (
    <div className="space-y-5">
      <ErrorBanner message={error} />
      <PendingActionsBanner items={pendingActions} onResolved={loadData} />

      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-2xl font-bold sh-glow-text">
            {house?.house_name || 'ShareHouse'} Overview
          </h1>
          <p className="text-xs" style={{ color: 'var(--sh-text-muted)' }}>
            Integer minor-unit ledger ({currency}) · Calm peer household hub
          </p>
        </div>
        <VaultBoyStatus
          mood={reviewCount > 0 ? 'review' : myOwedCents > 0 ? 'alert' : 'settled'}
          size={48}
        />
      </div>

      {/* Primary Balance + Virtual House Pool */}
      <div className="grid grid-cols-1 lg:grid-cols-3 gap-4">
        <div className="sh-card p-4 lg:col-span-2 space-y-3">
          <div className="flex items-center justify-between text-xs font-semibold uppercase tracking-wide" style={{ color: 'var(--sh-text-muted)' }}>
            <span>Your Net Balance</span>
            <span>{currency} · Live</span>
          </div>
          <div className="text-3xl font-bold font-mono">
            {myOwedCents > 0
              ? `You owe ${formatMinorUnits(myOwedCents, currency)}`
              : myOwedCents < 0
                ? `Credit ${formatMinorUnits(-myOwedCents, currency)}`
                : `All settled (${formatMinorUnits(0, currency)})`}
          </div>
          <div className="flex flex-wrap gap-2">
            <button type="button" onClick={copyPayId} className="sh-btn-secondary px-3 py-1.5 text-xs inline-flex items-center gap-1.5">
              <Copy className="h-3.5 w-3.5" />
              Copy PayID & Osko Tag
            </button>
            <button
              type="button"
              onClick={() => {
                setPayAmount(myOwedCents > 0 ? formatMinorUnitsForInput(myOwedCents, currency) : '');
                setMarkPaidOpen((v) => !v);
              }}
              className="sh-btn-primary px-3 py-1.5 text-xs inline-flex items-center gap-1.5"
            >
              <Check className="h-3.5 w-3.5" />
              Mark Paid
            </button>
            <Link to="/settlements" className="sh-btn-secondary px-3 py-1.5 text-xs">
              Simplify Debts →
            </Link>
          </div>
          {copiedMsg && (
            <div className="text-xs font-mono" style={{ color: 'var(--sh-success)' }}>
              {copiedMsg}
            </div>
          )}

          {markPaidOpen && (
            <form onSubmit={submitMarkPaid} className="rounded p-3 space-y-2 border" style={{ borderColor: 'var(--sh-border)', backgroundColor: 'var(--sh-surface-muted)' }}>
              <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
                <div>
                  <label className="text-xs font-medium block mb-1">Amount ({currency})</label>
                  <input
                    className="sh-input font-mono"
                    value={payAmount}
                    onChange={(e) => setPayAmount(e.target.value)}
                    placeholder="70.46"
                    required
                  />
                </div>
                <div>
                  <label className="text-xs font-medium block mb-1">Osko Reference</label>
                  <input
                    className="sh-input font-mono"
                    value={payOsko}
                    onChange={(e) => setPayOsko(e.target.value)}
                  />
                </div>
              </div>
              <div className="flex gap-2">
                <button type="submit" disabled={busy} className="sh-btn-primary px-3 py-1.5 text-xs">
                  {busy ? 'Submitting...' : 'Submit Payment Claim'}
                </button>
                <button type="button" onClick={() => setMarkPaidOpen(false)} className="sh-btn-secondary px-3 py-1.5 text-xs">
                  Cancel
                </button>
              </div>
            </form>
          )}
        </div>

        <div className="sh-card p-4 space-y-2">
          <div className="text-xs font-semibold uppercase tracking-wide" style={{ color: 'var(--sh-text-muted)' }}>
            Household Pool & Kitty
          </div>
          <div className="flex justify-between text-sm">
            <span>Virtual House Pool</span>
            <span className="font-mono font-semibold">
              {formatMinorUnits(balances?.virtual_house_pool_cents, currency)}
            </span>
          </div>
          <div className="flex justify-between text-sm">
            <span>House Kitty</span>
            <span className="font-mono font-semibold">
              {formatMinorUnits(balances?.house_kitty_cents, currency)}
            </span>
          </div>
          <div className="flex justify-between text-sm">
            <span>Unpaid Utility Bills</span>
            <span className="font-mono font-semibold">
              {formatMinorUnits(balances?.total_unpaid_vendor_payables_cents, currency)}
            </span>
          </div>
          {balances?.kitty_low && (
            <div className="text-xs rounded px-2 py-1" style={{ backgroundColor: 'var(--sh-warn-soft)', color: 'var(--sh-warn)' }}>
              House Kitty is running low — consider topping up in Settlements.
            </div>
          )}
        </div>
      </div>

      {/* Admin HITL Review Queue Alert */}
      {me.role === 'admin' && reviewCount > 0 && (
        <div
          className="sh-card p-4 flex flex-wrap items-center justify-between gap-3 border-l-4"
          style={{ borderLeftColor: 'var(--sh-warn)' }}
        >
          <div className="flex items-center gap-3">
            <Inbox className="h-5 w-5" style={{ color: 'var(--sh-warn)' }} />
            <div>
              <div className="font-semibold text-sm">
                {reviewCount} {reviewCount === 1 ? 'Bill' : 'Bills'} Waiting for HITL Review
              </div>
              <div className="text-xs" style={{ color: 'var(--sh-text-muted)' }}>
                Verify arrears guard, occupancy proration, and Hamilton cent splits before notifying housemates.
              </div>
            </div>
          </div>
          <Link to="/bills" className="sh-btn-primary px-3 py-1.5 text-xs">
            Review & Split →
          </Link>
        </div>
      )}

      {/* Today's Chores & Upcoming Bills */}
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
        <div className="sh-card p-4 space-y-3">
          <div className="flex items-center justify-between">
            <h2 className="text-sm font-semibold uppercase tracking-wide">Today's Chores & Bins</h2>
            <Link to="/chores" className="text-xs font-medium" style={{ color: 'var(--sh-accent)' }}>
              See all →
            </Link>
          </div>
          {chores.length === 0 ? (
            <p className="text-sm" style={{ color: 'var(--sh-text-muted)' }}>
              All caught up — no pending chores right now.
            </p>
          ) : (
            <div className="space-y-2">
              {chores.map((chore) => (
                <div
                  key={chore.id}
                  className="rounded p-2.5 flex items-center justify-between gap-2"
                  style={{ backgroundColor: 'var(--sh-surface-muted)' }}
                >
                  <div>
                    <div className="text-sm font-medium">{chore.chore_name}</div>
                    <div className="text-xs flex items-center gap-2" style={{ color: 'var(--sh-text-muted)' }}>
                      <span>{chore.effort_points_snapshot} pt</span>
                      <span>·</span>
                      <span className="inline-flex items-center gap-1">
                        <Clock className="h-3 w-3" /> {formatShortDate(chore.due_at)}
                      </span>
                    </div>
                  </div>
                  <button
                    type="button"
                    onClick={() => completeChore(chore.id)}
                    className="sh-btn-primary px-2.5 py-1 text-xs inline-flex items-center gap-1"
                  >
                    <Check className="h-3.5 w-3.5" />
                    Done
                  </button>
                </div>
              ))}
            </div>
          )}
        </div>

        <div className="sh-card p-4 space-y-3">
          <div className="flex items-center justify-between">
            <h2 className="text-sm font-semibold uppercase tracking-wide">Recent & Upcoming Bills</h2>
            <Link to="/bills" className="text-xs font-medium" style={{ color: 'var(--sh-accent)' }}>
              See all →
            </Link>
          </div>
          {bills.length === 0 ? (
            <p className="text-sm" style={{ color: 'var(--sh-text-muted)' }}>
              No bills recorded yet. Upload a PDF or connect your house email in Settings.
            </p>
          ) : (
            <div className="space-y-2">
              {bills.slice(0, 5).map((b) => {
                const myShare = b.shares.find((s) => s.resident_id === me.resident_id);
                return (
                  <div
                    key={b.id}
                    className="rounded p-2.5 flex items-center justify-between gap-2"
                    style={{ backgroundColor: 'var(--sh-surface-muted)' }}
                  >
                    <div className="min-w-0">
                      <div className="text-sm font-medium truncate">
                        {b.extracted.vendor_name} · {b.extracted.category}
                      </div>
                      <div className="text-xs" style={{ color: 'var(--sh-text-muted)' }}>
                        Due {formatShortDate(b.extracted.due_date)} · Total{' '}
                        {formatMinorUnits(b.splittable_principal_cents, b.extracted.currency)}
                        {myShare && (
                          <> · Your share {formatMinorUnits(myShare.share_cents, b.extracted.currency)}</>
                        )}
                      </div>
                    </div>
                    <span
                      className="text-[11px] font-mono px-2 py-0.5 rounded shrink-0"
                      style={{ backgroundColor: 'var(--sh-bg-elevated)' }}
                    >
                      {b.status}
                    </span>
                  </div>
                );
              })}
            </div>
          )}
        </div>
      </div>

      {/* Quick Actions */}
      <div className="flex flex-wrap gap-2">
        <Link to="/bills" className="sh-btn-secondary px-3 py-2 text-xs inline-flex items-center gap-1.5">
          <Receipt className="h-3.5 w-3.5" />
          Upload / Log Bill
        </Link>
        <Link to="/supplies" className="sh-btn-secondary px-3 py-2 text-xs inline-flex items-center gap-1.5">
          <Plus className="h-3.5 w-3.5" />
          Add Supply
        </Link>
        <Link to="/chores" className="sh-btn-secondary px-3 py-2 text-xs inline-flex items-center gap-1.5">
          <Sparkles className="h-3.5 w-3.5" />
          Chores & Fairness
        </Link>
        {me.role === 'admin' && (
          <Link to="/onboarding" className="sh-btn-secondary px-3 py-2 text-xs inline-flex items-center gap-1.5">
            <FileText className="h-3.5 w-3.5" />
            Setup Wizard
          </Link>
        )}
      </div>
    </div>
  );
}

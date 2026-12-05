import { useCallback, useEffect, useState } from 'react';
import { Calendar, Check, Lock, Plus, ShoppingCart, Trash2 } from 'lucide-react';
import { apiFetch } from '../lib/ingress';
import { formatMinorUnits, formatShortDate } from '../lib/format';
import type { KioskSummaryResponse } from '../lib/types';
import { VaultBoyStatus } from '../components/VaultBoyStatus';
import { ErrorBanner } from '../components/ErrorBanner';

export function KioskPage() {
  const [summary, setSummary] = useState<KioskSummaryResponse | null>(null);
  const [newSupply, setNewSupply] = useState('');
  const [kioskTokenInput, setKioskTokenInput] = useState(() =>
    typeof window !== 'undefined' ? window.localStorage.getItem('sh_kiosk_token') ?? '' : ''
  );
  const [activeKioskToken, setActiveKioskToken] = useState(() =>
    typeof window !== 'undefined' ? window.localStorage.getItem('sh_kiosk_token') ?? '' : ''
  );
  const [error, setError] = useState<string | null>(null);

  const authHeaders = useCallback((): Record<string, string> => {
    return activeKioskToken ? { Authorization: `Bearer ${activeKioskToken}` } : {};
  }, [activeKioskToken]);

  const loadKiosk = useCallback(async () => {
    setError(null);
    try {
      const res = await apiFetch<KioskSummaryResponse>('/api/v1/kiosk/summary', {
        headers: authHeaders(),
      });
      setSummary(res);
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Unable to load Kiosk summary.');
    }
  }, [authHeaders]);

  useEffect(() => {
    loadKiosk();
    const timer = setInterval(loadKiosk, 30000);
    return () => clearInterval(timer);
  }, [loadKiosk]);

  const connectKioskToken = (e: React.FormEvent) => {
    e.preventDefault();
    const trimmed = kioskTokenInput.trim();
    window.localStorage.setItem('sh_kiosk_token', trimmed);
    setActiveKioskToken(trimmed);
  };

  const completeChore = async (occurrenceId: string) => {
    setError(null);
    try {
      await apiFetch(`/api/v1/chores/occurrences/${encodeURIComponent(occurrenceId)}/complete`, {
        method: 'POST',
        headers: authHeaders(),
        body: { channel: 'kiosk' },
      });
      await loadKiosk();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to complete chore.');
    }
  };

  const addSupply = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!newSupply.trim()) return;
    setError(null);
    try {
      await apiFetch('/api/v1/consumables', {
        method: 'POST',
        headers: authHeaders(),
        body: { name: newSupply.trim(), cost_mode: 'bought_it_auto_split' },
      });
      setNewSupply('');
      await loadKiosk();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to add supply.');
    }
  };

  const markConsumed = async (itemId: string) => {
    setError(null);
    try {
      await apiFetch(`/api/v1/consumables/${encodeURIComponent(itemId)}/consume`, {
        method: 'POST',
        headers: authHeaders(),
        body: { delta_qty: 1 },
      });
      await loadKiosk();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to update consumable.');
    }
  };

  return (
    <div className="min-h-screen p-6 space-y-5 sh-crt-flicker" style={{ backgroundColor: 'var(--sh-bg)' }}>
      <div className="sh-crt-scanlines" aria-hidden="true" />
      <ErrorBanner message={error} />

      {/* Header with Visible Privacy Lock Indicator */}
      <header className="sh-card p-4 flex flex-wrap items-center justify-between gap-4">
        <div className="flex items-center gap-3">
          <h1 className="text-2xl font-bold sh-glow-text">
            {summary?.house_name ?? 'ShareHouse'} · Kitchen Wall Kiosk
          </h1>
          <span
            className="inline-flex items-center gap-1.5 rounded-full px-3 py-1 text-xs font-semibold"
            style={{ backgroundColor: 'var(--sh-success-soft)', color: 'var(--sh-success)' }}
          >
            <Lock className="h-4 w-4" />
            Financial Privacy: ON (Zero Individual Balances)
          </span>
        </div>
        <div className="flex items-center gap-3">
          <VaultBoyStatus mood="privacy_lock" size={44} />
          {!summary && (
            <form onSubmit={connectKioskToken} className="flex items-center gap-2">
              <input
                type="password"
                className="sh-input min-h-12 text-xs w-48"
                placeholder="Kiosk Bearer Token"
                value={kioskTokenInput}
                onChange={(e) => setKioskTokenInput(e.target.value)}
              />
              <button type="submit" className="sh-btn-primary min-h-12 px-4 text-xs">
                Connect
              </button>
            </form>
          )}
        </div>
      </header>

      {summary && (
        <div className="grid grid-cols-1 lg:grid-cols-2 gap-5">
          {/* Today's Bins & Chores (>=48x48px touch targets; Done only, no Swap/Skip) */}
          <div className="space-y-4">
            {summary.tonights_bins && summary.tonights_bins.length > 0 && (
              <div className="sh-card p-4 space-y-2 border-l-4" style={{ borderLeftColor: 'var(--sh-warn)' }}>
                <div className="text-sm font-bold flex items-center gap-2">
                  <Trash2 className="h-5 w-5" /> Tonight's Bins
                </div>
                <div className="text-lg font-semibold">{summary.tonights_bins.join(' + ')}</div>
              </div>
            )}

            <div className="sh-card p-4 space-y-3">
              <h2 className="text-base font-bold">Today's Chores</h2>
              {summary.todays_chores.length === 0 ? (
                <p className="text-sm" style={{ color: 'var(--sh-text-muted)' }}>All chores done for today.</p>
              ) : (
                summary.todays_chores.map((c) => (
                  <div key={c.id} className="p-3 rounded flex items-center justify-between gap-3" style={{ backgroundColor: 'var(--sh-surface-muted)' }}>
                    <div>
                      <div className="font-semibold text-base">{c.chore_name}</div>
                      <div className="text-xs" style={{ color: 'var(--sh-text-muted)' }}>
                        Due {formatShortDate(c.due_at)} · {c.status}
                      </div>
                    </div>
                    <button
                      type="button"
                      onClick={() => completeChore(c.id)}
                      className="sh-btn-primary min-h-12 min-w-28 px-4 py-2 text-sm inline-flex items-center justify-center gap-1.5"
                    >
                      <Check className="h-5 w-5" /> Done
                    </button>
                  </div>
                ))
              )}
            </div>
          </div>

          {/* Aggregate Bill Countdown + Shared Supplies */}
          <div className="space-y-4">
            <div className="sh-card p-4 space-y-1">
              <div className="text-xs font-semibold uppercase tracking-wide" style={{ color: 'var(--sh-text-muted)' }}>
                House Bills Summary (Aggregate Only)
              </div>
              {summary.next_bill_aggregate ? (
                <div className="text-lg font-bold">
                  {summary.next_bill_aggregate.category.toUpperCase()} due in{' '}
                  {summary.next_bill_aggregate.days_until_due}d · Total{' '}
                  {formatMinorUnits(summary.next_bill_aggregate.total_amount_cents, summary.next_bill_aggregate.currency)}
                </div>
              ) : (
                <div className="text-sm" style={{ color: 'var(--sh-text-muted)' }}>No upcoming bills due soon.</div>
              )}
              <div className="text-xs" style={{ color: 'var(--sh-text-muted)' }}>
                Individual shares are hidden on the wall tablet — check your phone or email digest.
              </div>
            </div>

            <div className="sh-card p-4 space-y-3">
              <h2 className="text-base font-bold flex items-center gap-2">
                <ShoppingCart className="h-5 w-5" /> Shared Supplies
              </h2>
              <form onSubmit={addSupply} className="flex gap-2">
                <input
                  className="sh-input min-h-12 text-base flex-1"
                  placeholder="Tap to add needed item..."
                  value={newSupply}
                  onChange={(e) => setNewSupply(e.target.value)}
                />
                <button type="submit" className="sh-btn-primary min-h-12 min-w-12 px-4 inline-flex items-center justify-center">
                  <Plus className="h-5 w-5" />
                </button>
              </form>
              <div className="space-y-2">
                {summary.needed_consumables.map((item) => (
                  <div key={item.id} className="p-2.5 rounded flex items-center justify-between gap-2" style={{ backgroundColor: 'var(--sh-surface-muted)' }}>
                    <span className="font-medium text-base">{item.name}</span>
                    <button
                      type="button"
                      onClick={() => markConsumed(item.id)}
                      className="sh-btn-secondary min-h-12 min-w-24 px-3 text-xs"
                    >
                      Use 1
                    </button>
                  </div>
                ))}
              </div>
            </div>
          </div>

          {/* Noticeboard & 7-Day Calendar */}
          <div className="sh-card p-4 lg:col-span-2 space-y-2">
            <h2 className="text-base font-bold flex items-center gap-2">
              <Calendar className="h-5 w-5" /> House Noticeboard & Next 7 Days
            </h2>
            <div className="grid grid-cols-1 md:grid-cols-2 gap-3 text-sm">
              {summary.announcements.map((a) => (
                <div key={a.id} className="p-3 rounded" style={{ backgroundColor: 'var(--sh-surface-muted)' }}>
                  <div className="font-semibold">[Notice] {a.title}</div>
                  <div className="text-xs">{a.body_markdown}</div>
                </div>
              ))}
              {summary.upcoming_calendar_7d.map((ev) => (
                <div key={ev.id} className="p-3 rounded" style={{ backgroundColor: 'var(--sh-surface-muted)' }}>
                  <div className="font-semibold">[Calendar] {ev.title}</div>
                  <div className="text-xs" style={{ color: 'var(--sh-text-muted)' }}>
                    {formatShortDate(ev.starts_at)} · {ev.event_type}
                  </div>
                </div>
              ))}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}

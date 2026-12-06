import { useCallback, useEffect, useState } from 'react';
import { Check, Copy, Download, FileCheck2, Scale, X } from 'lucide-react';
import { apiFetch, apiFetchBlob } from '../lib/ingress';
import { formatMinorUnits, formatShortDate, parseMajorToMinorCents } from '../lib/format';
import type {
  AuthMeResponse,
  DebtSimplificationResponse,
  HouseSettings,
  KittySummaryResponse,
  LedgerBalancesResponse,
  MoveOutSettlement,
  PaymentRecordResponse,
  Resident,
} from '../lib/types';
import { ErrorBanner } from '../components/ErrorBanner';

interface SettlementsPageProps {
  me: AuthMeResponse;
  house: HouseSettings | null;
}

export function SettlementsPage({ me, house }: SettlementsPageProps) {
  const isAdmin = me.role === 'admin';
  const isFormer = me.role === 'former_tenant';
  const currency = house?.default_currency ?? 'AUD';

  const [balances, setBalances] = useState<LedgerBalancesResponse | null>(null);
  const [debts, setDebts] = useState<DebtSimplificationResponse | null>(null);
  const [kitty, setKitty] = useState<KittySummaryResponse | null>(null);
  const [payments, setPayments] = useState<PaymentRecordResponse[]>([]);
  const [residents, setResidents] = useState<Resident[]>([]);
  const [settleResidentId, setSettleResidentId] = useState(me.resident_id);
  const [moveOutDate, setMoveOutDate] = useState(new Date().toISOString().slice(0, 10));
  const [utilityMode, setUtilityMode] = useState<'final_clean_break' | 'holdback_and_trueup'>('final_clean_break');
  const [preview, setPreview] = useState<MoveOutSettlement | null>(null);
  const [manualSettlementId, setManualSettlementId] = useState('');
  const [kittySpendDesc, setKittySpendDesc] = useState('');
  const [kittySpendAmt, setKittySpendAmt] = useState('');
  const [kittyContribAmt, setKittyContribAmt] = useState('');
  const [kittyContribMemo, setKittyContribMemo] = useState('');
  const [journalEntries, setJournalEntries] = useState<Array<{
    id: string;
    entry_number: number;
    entry_type: string;
    effective_date: string;
    memo: string;
    total_debit_cents?: number;
    reversed_entry_id?: string | null;
  }>>([]);
  const [reverseMemo, setReverseMemo] = useState('');
  const [reversingId, setReversingId] = useState<string | null>(null);
  const [checklist, setChecklist] = useState({
    pdf_generated: false,
    net_cleared: false,
    ha_removed: false,
    lock_revoked: false,
    bindings_removed: false,
    former_tenant_set: false,
  });
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const loadData = useCallback(async () => {
    setError(null);
    try {
      const [balRes, payRes] = await Promise.all([
        apiFetch<LedgerBalancesResponse>('/api/v1/ledger/balances'),
        apiFetch<{ total: number; items: PaymentRecordResponse[] }>('/api/v1/payments?limit=30'),
      ]);
      setBalances(balRes);
      setPayments(payRes.items);

      if (!isFormer) {
        const [debtSettled, kittySettled, resSettled, jeSettled] = await Promise.allSettled([
          apiFetch<DebtSimplificationResponse>('/api/v1/ledger/simplify-debts'),
          apiFetch<KittySummaryResponse>('/api/v1/kitty'),
          apiFetch<Resident[]>('/api/v1/residents'),
          apiFetch<{ total: number; items: typeof journalEntries }>('/api/v1/ledger/entries?limit=25'),
        ]);
        if (debtSettled.status === 'fulfilled') setDebts(debtSettled.value);
        if (kittySettled.status === 'fulfilled') setKitty(kittySettled.value);
        if (resSettled.status === 'fulfilled') setResidents(resSettled.value);
        if (jeSettled.status === 'fulfilled') setJournalEntries(jeSettled.value.items);
      }
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to load settlements.');
    }
  }, [isFormer]);

  useEffect(() => {
    loadData();
  }, [loadData]);

  const residentName = (id: string | null | undefined) =>
    residents.find((r) => r.id === id)?.display_name ?? id ?? 'Resident';

  const runSettlementPreview = async () => {
    setBusy(true);
    setError(null);
    try {
      const res = await apiFetch<MoveOutSettlement>(
        `/api/v1/settlements/${encodeURIComponent(settleResidentId)}/preview`,
        {
          method: 'POST',
          body: { move_out_date: moveOutDate, utility_mode: utilityMode },
        }
      );
      setPreview(res);
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Preview failed.');
    } finally {
      setBusy(false);
    }
  };

  const finalizeSettlement = async () => {
    setBusy(true);
    setError(null);
    try {
      const res = await apiFetch<MoveOutSettlement>(
        `/api/v1/settlements/${encodeURIComponent(settleResidentId)}/finalize`,
        {
          method: 'POST',
          body: { move_out_date: moveOutDate, utility_mode: utilityMode },
        }
      );
      setPreview(res);
      setChecklist((c) => ({ ...c, pdf_generated: true, former_tenant_set: true }));
      await loadData();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Finalize failed.');
    } finally {
      setBusy(false);
    }
  };

  const downloadSettlementPdf = async (settlementId: string) => {
    setError(null);
    try {
      const { blob } = await apiFetchBlob(`/api/v1/settlements/${encodeURIComponent(settlementId)}/pdf`);
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = `settlement-${settlementId}.pdf`;
      a.click();
      URL.revokeObjectURL(url);
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Settlement PDF not available.');
    }
  };

  const postKittySpend = async (e: React.FormEvent) => {
    e.preventDefault();
    const cents = parseMajorToMinorCents(kittySpendAmt, currency);
    if (!cents || cents <= 0 || !kittySpendDesc.trim()) return;
    setBusy(true);
    try {
      await apiFetch('/api/v1/kitty/spend', {
        method: 'POST',
        body: {
          amount_cents: cents,
          description: kittySpendDesc.trim(),
          funded_from: 'kitty_cash',
        },
      });
      setKittySpendDesc('');
      setKittySpendAmt('');
      await loadData();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Kitty spend failed.');
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="space-y-5">
      <ErrorBanner message={error} />

      <div>
        <h1 className="text-2xl font-bold">Balances, Debt Simplification & Move-Out Settlements</h1>
        <p className="text-xs" style={{ color: 'var(--sh-text-muted)' }}>
          Ring-fenced statutory bonds · Immutable double-entry ledger · 5-part Move-Out Settlement PDF
        </p>
      </div>

      {/* Resident Balances & Minimal Transfers */}
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
        <div className="sh-card p-4 space-y-2">
          <h2 className="text-sm font-semibold flex items-center gap-2">
            <Scale className="h-4 w-4" />
            Resident Ledger Balances
          </h2>
          {balances?.residents.map((r) => (
            <div key={r.resident_id} className="flex items-center justify-between p-2 rounded text-xs" style={{ backgroundColor: 'var(--sh-surface-muted)' }}>
              <div>
                <div className="font-semibold">{r.display_name}</div>
                <div style={{ color: 'var(--sh-text-muted)' }}>
                  Bond held: {formatMinorUnits(r.bond_held_cents, currency)} · Prepaid: {formatMinorUnits(r.prepaid_rent_cents, currency)}
                </div>
              </div>
              <div className="font-mono font-bold">
                {formatMinorUnits(r.operational_receivable_cents, currency)}
              </div>
            </div>
          ))}
        </div>

        <div className="sh-card p-4 space-y-2">
          <div className="flex items-center justify-between">
            <h2 className="text-sm font-semibold">Simplified Transfers ({debts?.mode ?? 'house_pool'})</h2>
          </div>
          {!debts || debts.transfers.length === 0 ? (
            <p className="text-xs" style={{ color: 'var(--sh-text-muted)' }}>Zero settlement transfers needed right now.</p>
          ) : (
            debts.transfers.map((t, idx) => (
              <div key={`${t.from_resident_id}-${t.to_target_id}-${idx}`} className="p-2.5 rounded space-y-1 text-xs" style={{ backgroundColor: 'var(--sh-surface-muted)' }}>
                <div className="flex items-center justify-between font-semibold">
                  <span>
                    {residentName(t.from_resident_id)} → {t.to_target_type === 'HOUSE_POOL' ? 'House Pool' : residentName(t.to_target_id)}
                  </span>
                  <span className="font-mono">{formatMinorUnits(t.amount_cents, debts.currency)}</span>
                </div>
                <div className="flex items-center justify-between text-[11px]" style={{ color: 'var(--sh-text-muted)' }}>
                  <span className="font-mono">Memo: {t.recommended_osko_memo}</span>
                  <button
                    type="button"
                    onClick={() => navigator.clipboard?.writeText(t.recommended_osko_memo)}
                    className="inline-flex items-center gap-1 underline"
                  >
                    <Copy className="h-3 w-3" /> Copy Memo
                  </button>
                </div>
              </div>
            ))
          )}
        </div>
      </div>

      {/* Payment Claims */}
      <div className="sh-card p-4 space-y-2">
        <h2 className="text-sm font-semibold">Payment Claims ({payments.length})</h2>
        {payments.length === 0 ? (
          <p className="text-xs" style={{ color: 'var(--sh-text-muted)' }}>No payment claims recorded.</p>
        ) : (
          <div className="space-y-1.5">
            {payments.map((p) => (
              <div key={p.payment_id} className="flex flex-wrap items-center justify-between gap-2 p-2 rounded text-xs" style={{ backgroundColor: 'var(--sh-surface-muted)' }}>
                <div>
                  <span className="font-semibold">{residentName(p.resident_id)}</span>
                  <span className="ml-2 font-mono">{formatMinorUnits(p.amount_cents, p.currency)}</span>
                  <span className="ml-2" style={{ color: 'var(--sh-text-muted)' }}>
                    {formatShortDate(p.effective_date)} · {p.osko_reference || p.payment_type}
                  </span>
                </div>
                <div className="flex items-center gap-1.5">
                  <span className="font-mono px-2 py-0.5 rounded" style={{ backgroundColor: 'var(--sh-bg-elevated)' }}>
                    {p.status}
                  </span>
                  {isAdmin && p.status === 'PENDING_CONFIRMATION' && (
                    <>
                      <button
                        type="button"
                        onClick={async () => {
                          setError(null);
                          try {
                            await apiFetch(`/api/v1/payments/${encodeURIComponent(p.payment_id)}/confirm`, { method: 'POST' });
                            await loadData();
                          } catch (err: unknown) {
                            setError(err instanceof Error ? err.message : 'Confirm payment failed.');
                          }
                        }}
                        className="sh-btn-primary px-2 py-1 text-xs inline-flex items-center gap-1"
                      >
                        <Check className="h-3 w-3" /> Confirm
                      </button>
                      <button
                        type="button"
                        onClick={async () => {
                          setError(null);
                          try {
                            await apiFetch(`/api/v1/payments/${encodeURIComponent(p.payment_id)}/reject`, {
                              method: 'POST',
                              body: { rejection_reason: 'Not received in house bank account' },
                            });
                            await loadData();
                          } catch (err: unknown) {
                            setError(err instanceof Error ? err.message : 'Reject payment failed.');
                          }
                        }}
                        className="sh-btn-secondary px-2 py-1 text-xs inline-flex items-center gap-1"
                      >
                        <X className="h-3 w-3" /> Reject
                      </button>
                    </>
                  )}
                </div>
              </div>
            ))}
          </div>
        )}
      </div>

      {/* House Kitty */}
      {kitty && me.role !== 'former_tenant' && (
        <div className="sh-card p-4 space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h2 className="text-sm font-semibold">House Kitty ({formatMinorUnits(kitty.cash_balance_cents, kitty.currency)})</h2>
            <span className="text-xs" style={{ color: 'var(--sh-text-muted)' }}>Move-out policy: {kitty.move_out_policy}</span>
          </div>
          <form onSubmit={postKittySpend} className="grid grid-cols-1 sm:grid-cols-3 gap-2">
            <input className="sh-input text-xs" placeholder="Shared kitty expense (e.g. Bin bags)" value={kittySpendDesc} onChange={(e) => setKittySpendDesc(e.target.value)} />
            <input className="sh-input text-xs font-mono" placeholder={`Amount (${currency})`} value={kittySpendAmt} onChange={(e) => setKittySpendAmt(e.target.value)} />
            <button type="submit" disabled={busy} className="sh-btn-secondary px-3 py-1.5 text-xs">Record Kitty Spend</button>
          </form>
          {isAdmin && residents.length > 0 && (
            <form
              onSubmit={async (e) => {
                e.preventDefault();
                const cents = parseMajorToMinorCents(kittyContribAmt, currency);
                if (!cents || cents <= 0) return;
                setBusy(true);
                setError(null);
                try {
                  await apiFetch('/api/v1/kitty/contributions', {
                    method: 'POST',
                    body: {
                      per_resident_cents: cents,
                      resident_ids: residents.filter((r) => r.role === 'admin' || r.role === 'member').map((r) => r.id),
                      effective_date: new Date().toISOString().slice(0, 10),
                      memo: kittyContribMemo.trim() || 'Kitty top-up',
                    },
                  });
                  setKittyContribAmt('');
                  setKittyContribMemo('');
                  await loadData();
                } catch (err: unknown) {
                  setError(err instanceof Error ? err.message : 'Failed to record kitty contribution.');
                } finally {
                  setBusy(false);
                }
              }}
              className="grid grid-cols-1 sm:grid-cols-3 gap-2 pt-2 border-t"
              style={{ borderColor: 'var(--sh-border)' }}
            >
              <input className="sh-input text-xs font-mono" placeholder={`Per-resident top-up (${currency})`} value={kittyContribAmt} onChange={(e) => setKittyContribAmt(e.target.value)} />
              <input className="sh-input text-xs" placeholder="Contribution memo" value={kittyContribMemo} onChange={(e) => setKittyContribMemo(e.target.value)} />
              <button type="submit" disabled={busy} className="sh-btn-secondary px-3 py-1.5 text-xs">Record Contribution</button>
            </form>
          )}
        </div>
      )}

      {/* Move-Out Final Settlement Preview + Finalize + 6-Step Offboarding */}
      <div className="sh-card p-4 space-y-4">
        <h2 className="text-sm font-semibold flex items-center gap-2">
          <FileCheck2 className="h-4 w-4" />
          Move-Out Final Settlement Generator (5-Part Statutory Bond Formula)
        </h2>
        <div className="grid grid-cols-1 sm:grid-cols-4 gap-3">
          {isAdmin && (
            <select className="sh-input text-xs" value={settleResidentId} onChange={(e) => setSettleResidentId(e.target.value)}>
              {residents.map((r) => (
                <option key={r.id} value={r.id}>{r.display_name}</option>
              ))}
            </select>
          )}
          <input type="date" className="sh-input text-xs font-mono" value={moveOutDate} onChange={(e) => setMoveOutDate(e.target.value)} />
          <select className="sh-input text-xs" value={utilityMode} onChange={(e) => setUtilityMode(e.target.value as 'final_clean_break' | 'holdback_and_trueup')}>
            <option value="final_clean_break">Final Clean Break</option>
            <option value="holdback_and_trueup">Holdback & True-Up (2400)</option>
          </select>
          <div className="flex gap-2">
            <button type="button" disabled={busy} onClick={runSettlementPreview} className="sh-btn-secondary px-3 py-1.5 text-xs flex-1">
              Preview
            </button>
            {isAdmin && (
              <button type="button" disabled={busy} onClick={finalizeSettlement} className="sh-btn-primary px-3 py-1.5 text-xs flex-1">
                Finalize
              </button>
            )}
          </div>
        </div>

        {isFormer && (
          <div className="flex flex-wrap items-center gap-2 text-xs">
            <input
              className="sh-input text-xs font-mono w-56"
              placeholder="Settlement ID (e.g. stl_...)"
              value={manualSettlementId}
              onChange={(e) => setManualSettlementId(e.target.value)}
            />
            <button
              type="button"
              disabled={!manualSettlementId.trim()}
              onClick={() => downloadSettlementPdf(manualSettlementId.trim())}
              className="sh-btn-secondary px-3 py-1.5 text-xs inline-flex items-center gap-1"
            >
              <Download className="h-3.5 w-3.5" /> Download Finalized PDF
            </button>
          </div>
        )}

        {preview && (
          <div className="space-y-3 rounded p-3 border" style={{ borderColor: 'var(--sh-border)', backgroundColor: 'var(--sh-surface-muted)' }}>
            <div className="flex items-center justify-between">
              <span className="font-semibold text-sm">
                Settlement for {residentName(preview.resident_id)} ({preview.status})
              </span>
              {preview.status !== 'DRAFT' && (
                <button
                  type="button"
                  onClick={() => downloadSettlementPdf(preview.id)}
                  className="sh-btn-secondary px-2.5 py-1 text-xs inline-flex items-center gap-1"
                >
                  <Download className="h-3.5 w-3.5" /> Download PDF
                </button>
              )}
            </div>
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-1.5 text-xs font-mono">
              <div>Open Receivable: {formatMinorUnits(preview.open_receivable_cents, preview.currency)}</div>
              <div>Prorated Final Rent: {formatMinorUnits(preview.prorated_final_rent_cents, preview.currency)}</div>
              <div>Accrued Utilities: {formatMinorUnits(preview.accrued_utility_cents, preview.currency)}</div>
              <div>Kitty Refund: {formatMinorUnits(preview.kitty_refund_cents, preview.currency)}</div>
              <div>Cash Bond Refund ({preview.bond_custodian}): {formatMinorUnits(preview.cash_bond_refund_cents, preview.currency)}</div>
              <div className="font-bold">Net Cash to Resident: {formatMinorUnits(preview.net_cash_to_resident_cents, preview.currency)}</div>
            </div>
          </div>
        )}

        {isAdmin && (
          <div className="border-t pt-3 space-y-1.5 text-xs" style={{ borderColor: 'var(--sh-border)' }}>
            <div className="font-semibold">6-Step Offboarding & Security Revocation Checklist</div>
            {[
              ['pdf_generated', '1. Final settlement PDF generated & attached to immutable Audit Log'],
              ['net_cleared', '2. Confirm net transfer cleared (net_balance_cents == 0)'],
              ['ha_removed', '3. Revoke departing Home Assistant User Account'],
              ['lock_revoked', '4. Revoke Smart-Lock PIN (Lock Code Manager / Matter Lock)'],
              ['bindings_removed', '5. Remove person.* / sub-meter bindings & email forwarding rules'],
              ['former_tenant_set', '6. Transition resident to former_tenant (read-only until settled)'],
            ].map(([k, label]) => (
              <label key={k} className="flex items-center gap-2">
                <input
                  type="checkbox"
                  checked={checklist[k as keyof typeof checklist]}
                  onChange={(e) => setChecklist((c) => ({ ...c, [k]: e.target.checked }))}
                />
                <span>{label}</span>
              </label>
            ))}
          </div>
        )}
      </div>

      {/* Exports & Double-Entry Ledger Journal */}
      <div className="sh-card p-4 space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h2 className="text-sm font-semibold">Exports & Accounting Packets</h2>
          <div className="flex flex-wrap gap-1.5">
            {(['csv', 'json', 'pdf'] as const).map((fmt) => (
              <button
                key={fmt}
                type="button"
                onClick={async () => {
                  try {
                    const { blob } = await apiFetchBlob(`/api/v1/exports/ledger?format=${fmt}`);
                    const url = URL.createObjectURL(blob);
                    const a = document.createElement('a');
                    a.href = url;
                    a.download = `sharehouse-ledger.${fmt}`;
                    a.click();
                    URL.revokeObjectURL(url);
                  } catch (err: unknown) {
                    setError(err instanceof Error ? err.message : 'Export failed.');
                  }
                }}
                className="sh-btn-secondary px-2.5 py-1 text-xs inline-flex items-center gap-1"
              >
                <Download className="h-3 w-3" /> Ledger {fmt.toUpperCase()}
              </button>
            ))}
            <button
              type="button"
              onClick={async () => {
                try {
                  const { blob } = await apiFetchBlob('/api/v1/exports/personal-budget?target=actual_budget');
                  const url = URL.createObjectURL(blob);
                  const a = document.createElement('a');
                  a.href = url;
                  a.download = 'personal-actual-budget.csv';
                  a.click();
                  URL.revokeObjectURL(url);
                } catch (err: unknown) {
                  setError(err instanceof Error ? err.message : 'Export failed.');
                }
              }}
              className="sh-btn-secondary px-2.5 py-1 text-xs inline-flex items-center gap-1"
            >
              <Download className="h-3 w-3" /> Actual Budget CSV
            </button>
            {isAdmin && (
              <button
                type="button"
                onClick={async () => {
                  try {
                    const { blob } = await apiFetchBlob('/api/v1/exports/rent-receipts-packet');
                    const url = URL.createObjectURL(blob);
                    const a = document.createElement('a');
                    a.href = url;
                    a.download = 'rent-receipts-packet.pdf';
                    a.click();
                    URL.revokeObjectURL(url);
                  } catch (err: unknown) {
                    setError(err instanceof Error ? err.message : 'Export failed.');
                  }
                }}
                className="sh-btn-secondary px-2.5 py-1 text-xs inline-flex items-center gap-1"
              >
                <Download className="h-3 w-3" /> Rent Receipts PDF
              </button>
            )}
          </div>
        </div>

        {journalEntries.length > 0 && (
          <div className="space-y-1.5 pt-2 border-t" style={{ borderColor: 'var(--sh-border)' }}>
            <div className="text-xs font-semibold">Recent Journal Entries ({journalEntries.length})</div>
            {journalEntries.slice(0, 10).map((je) => (
              <div key={je.id} className="flex flex-wrap items-center justify-between gap-2 p-2 rounded text-xs" style={{ backgroundColor: 'var(--sh-surface-muted)' }}>
                <div>
                  <span className="font-mono font-semibold">#{je.entry_number}</span>
                  <span className="ml-2 font-mono text-[11px]">{je.entry_type}</span>
                  <span className="ml-2" style={{ color: 'var(--sh-text-muted)' }}>
                    {formatShortDate(je.effective_date)} · {je.memo}
                  </span>
                </div>
                {isAdmin && !je.reversed_entry_id && (
                  reversingId === je.id ? (
                    <div className="flex items-center gap-1.5">
                      <input
                        className="sh-input text-xs w-40"
                        placeholder="Reversal memo..."
                        value={reverseMemo}
                        onChange={(e) => setReverseMemo(e.target.value)}
                      />
                      <button
                        type="button"
                        disabled={busy || !reverseMemo.trim()}
                        onClick={async () => {
                          setBusy(true);
                          try {
                            await apiFetch(`/api/v1/ledger/entries/${encodeURIComponent(je.id)}/reverse`, {
                              method: 'POST',
                              body: { memo: reverseMemo.trim() },
                            });
                            setReversingId(null);
                            setReverseMemo('');
                            await loadData();
                          } catch (err: unknown) {
                            setError(err instanceof Error ? err.message : 'Reversal failed.');
                          } finally {
                            setBusy(false);
                          }
                        }}
                        className="sh-btn-primary px-2 py-1 text-[11px]"
                      >
                        Confirm
                      </button>
                      <button
                        type="button"
                        onClick={() => { setReversingId(null); setReverseMemo(''); }}
                        className="sh-btn-secondary px-2 py-1 text-[11px]"
                      >
                        Cancel
                      </button>
                    </div>
                  ) : (
                    <button
                      type="button"
                      onClick={() => setReversingId(je.id)}
                      className="sh-btn-secondary px-2 py-1 text-[11px]"
                    >
                      Reverse
                    </button>
                  )
                )}
              </div>
            ))}
          </div>
        )}
      </div>
    </div>
  );
}

import { useCallback, useEffect, useState } from 'react';
import {
  AlertTriangle,
  Check,
  MessageSquare,
  Plus,
  Repeat,
  Split,
  Upload,
  XCircle,
  Zap,
} from 'lucide-react';
import { apiFetch } from '../lib/ingress';
import { formatMinorUnits, formatShortDate, parseMajorToMinorCents } from '../lib/format';
import type {
  AuthMeResponse,
  BillCategory,
  BillDetail,
  HouseSettings,
  MeterKind,
  RecurringSchedule,
  Resident,
  SplitPreviewResponse,
  SplitStrategy,
  VacancyPolicy,
} from '../lib/types';
import { BillPreviewer } from '../components/BillPreviewer';
import { ValidationBadge } from '../components/TrustBadge';
import { ErrorBanner } from '../components/ErrorBanner';

const METER_KIND_SHORT: Record<MeterKind, string> = {
  energy_kwh: 'Energy',
  power_w: 'Power',
};

const TELEMETRY_SOURCE_LABELS: Record<string, string> = {
  resident_power_meter: 'Personal device',
  room_submeter: 'Room sub-meter',
  privacy_submeter: 'Opt-in sensor',
};

function formatBpsPercent(bps: number): string {
  const whole = Math.floor(bps / 100);
  const rem = bps % 100;
  if (rem === 0) return `${whole}%`;
  return `${whole}.${String(rem).padStart(2, '0').replace(/0+$/, '')}%`;
}

function formatWhAsKwh(wh: number): string {
  const intWh = Math.trunc(wh);
  const sign = intWh < 0 ? '-' : '';
  const abs = Math.abs(intWh);
  if (abs > 0 && abs < 10) {
    return `${sign}0.${String(abs).padStart(3, '0')} kWh`;
  }
  const roundedHundredths = Math.round(abs / 10);
  const whole = Math.floor(roundedHundredths / 100);
  const frac = String(roundedHundredths % 100).padStart(2, '0');
  return `${sign}${whole}.${frac} kWh`;
}

function splitFlagPresentation(flag: string): {
  bg: string;
  fg: string;
  description: string;
} {
  if (flag === 'SUBMETER_EXCEEDS_BILL') {
    return {
      bg: 'var(--sh-danger-soft)',
      fg: 'var(--sh-danger)',
      description:
        'Measured device telemetry exceeds total bill usage; check shared percentages or overlapping circuits.',
    };
  }
  if (flag === 'SUBMETER_INCOMPLETE_DATA') {
    return {
      bg: 'var(--sh-warn-soft)',
      fg: 'var(--sh-warn)',
      description:
        'Recorder telemetry coverage is below 95% or has a gap longer than 24 hours; verify readings before approving.',
    };
  }
  return {
    bg: 'var(--sh-warn-soft)',
    fg: 'var(--sh-warn)',
    description: 'Review guardrail notice before approving this split.',
  };
}

interface BillsPageProps {
  me: AuthMeResponse;
  house: HouseSettings | null;
}

export function BillsPage({ me, house }: BillsPageProps) {
  const [tab, setTab] = useState<'all' | 'review' | 'schedules'>('all');
  const [bills, setBills] = useState<BillDetail[]>([]);
  const [reviewQueue, setReviewQueue] = useState<BillDetail[]>([]);
  const [schedules, setSchedules] = useState<RecurringSchedule[]>([]);
  const [residents, setResidents] = useState<Resident[]>([]);
  const [selectedBill, setSelectedBill] = useState<BillDetail | null>(null);
  const [splitPreview, setSplitPreview] = useState<SplitPreviewResponse | null>(null);
  const [splitStrategy, setSplitStrategy] = useState<SplitStrategy>(
    house?.default_split_strategy ?? 'equal'
  );
  const [vacancyPolicy, setVacancyPolicy] = useState<VacancyPolicy>(
    house?.vacancy_policy ?? 'absorb_by_active'
  );
  const [useSubmeterKwh, setUseSubmeterKwh] = useState(false);
  const [commentBody, setCommentBody] = useState('');
  const [disputeReason, setDisputeReason] = useState('');
  const [disputeResolution, setDisputeResolution] = useState<'dismiss' | 'amend_and_repost'>('dismiss');
  const [disputeResolveMemo, setDisputeResolveMemo] = useState('');
  const [amendNewCharges, setAmendNewCharges] = useState('');
  const [amendAdjustments, setAmendAdjustments] = useState('');
  const [showManualForm, setShowManualForm] = useState(false);
  const [manualVendor, setManualVendor] = useState('');
  const [manualCategory, setManualCategory] = useState<BillCategory>('electricity');
  const [manualAmount, setManualAmount] = useState('');
  const [manualDueDate, setManualDueDate] = useState('');
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const isAdmin = me.role === 'admin';
  const defaultCurrency = house?.default_currency ?? 'AUD';

  const loadBills = useCallback(async () => {
    setError(null);
    try {
      const listRes = await apiFetch<{ total: number; items: BillDetail[] }>('/api/v1/bills?limit=50');
      setBills(listRes.items);

      if (me.role !== 'former_tenant' && me.role !== 'guest') {
        const [resSettled, rqSettled, schedSettled] = await Promise.allSettled([
          apiFetch<Resident[]>('/api/v1/residents'),
          apiFetch<{ count: number; items: BillDetail[] }>('/api/v1/bills/review-queue'),
          apiFetch<RecurringSchedule[]>('/api/v1/recurring-schedules'),
        ]);
        if (resSettled.status === 'fulfilled') setResidents(resSettled.value);
        if (rqSettled.status === 'fulfilled') {
          setReviewQueue(rqSettled.value.items);
          setSelectedBill((prev) => prev ?? rqSettled.value.items[0] ?? null);
        }
        if (schedSettled.status === 'fulfilled') setSchedules(schedSettled.value);
      } else {
        setSelectedBill((prev) => prev ?? listRes.items[0] ?? null);
      }
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to load bills.');
    }
  }, [me.role]);

  useEffect(() => {
    loadBills();
  }, [loadBills]);

  const residentName = (id: string | null) =>
    residents.find((r) => r.id === id)?.display_name ?? id ?? 'House';

  const handleUpload = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    if (!file) return;
    setBusy(true);
    setError(null);
    try {
      const fd = new FormData();
      fd.append('file', file);
      const created = await apiFetch<BillDetail>('/api/v1/bills/upload', {
        method: 'POST',
        body: fd,
      });
      setSelectedBill(created);
      setTab('review');
      await loadBills();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Bill upload failed.');
    } finally {
      setBusy(false);
      e.target.value = '';
    }
  };

  const handleManualCreate = async (e: React.FormEvent) => {
    e.preventDefault();
    const cents = parseMajorToMinorCents(manualAmount, defaultCurrency);
    if (!cents || !manualVendor.trim()) {
      setError('Enter vendor name and valid amount.');
      return;
    }
    setBusy(true);
    setError(null);
    try {
      const created = await apiFetch<BillDetail>('/api/v1/bills', {
        method: 'POST',
        body: {
          vendor_name: manualVendor.trim(),
          category: manualCategory,
          currency: defaultCurrency,
          issue_date: new Date().toISOString().slice(0, 10),
          due_date: manualDueDate || null,
          new_charges_cents: cents,
          split_strategy: splitStrategy,
          vacancy_policy: vacancyPolicy,
        },
        queueIfOffline: true,
        offlineLabel: `Manual bill: ${manualVendor}`,
      });
      setShowManualForm(false);
      setManualVendor('');
      setManualAmount('');
      if (created?.id) setSelectedBill(created);
      await loadBills();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to create manual bill.');
    } finally {
      setBusy(false);
    }
  };

  const buildSplitRequestBody = () => {
    const body: Record<string, unknown> = {
      split_strategy: splitStrategy,
      vacancy_policy: vacancyPolicy,
    };
    if (splitStrategy === 'hybrid_supply_plus_usage') {
      body.use_submeter_kwh = useSubmeterKwh;
    }
    return body;
  };

  const runSplitPreview = async (billId: string) => {
    setBusy(true);
    setError(null);
    try {
      const preview = await apiFetch<SplitPreviewResponse>(
        `/api/v1/bills/${encodeURIComponent(billId)}/split-preview`,
        {
          method: 'POST',
          body: buildSplitRequestBody(),
        }
      );
      setSplitPreview(preview);
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to preview split.');
    } finally {
      setBusy(false);
    }
  };

  const approveBill = async (billId: string) => {
    setBusy(true);
    setError(null);
    try {
      const updated = await apiFetch<BillDetail>(
        `/api/v1/bills/${encodeURIComponent(billId)}/approve`,
        {
          method: 'POST',
          body: buildSplitRequestBody(),
        }
      );
      setSelectedBill(updated);
      setSplitPreview(null);
      await loadBills();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Approval failed.');
    } finally {
      setBusy(false);
    }
  };

  const rejectBill = async (billId: string) => {
    setBusy(true);
    try {
      await apiFetch(`/api/v1/bills/${encodeURIComponent(billId)}/reject`, {
        method: 'POST',
        body: { reason: 'Dismissed in HITL review' },
      });
      setSelectedBill(null);
      await loadBills();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Reject failed.');
    } finally {
      setBusy(false);
    }
  };

  const submitComment = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!selectedBill || !commentBody.trim()) return;
    setBusy(true);
    setError(null);
    try {
      await apiFetch(`/api/v1/bills/${encodeURIComponent(selectedBill.id)}/comments`, {
        method: 'POST',
        body: { body: commentBody.trim() },
      });
      setCommentBody('');
      const refreshed = await apiFetch<BillDetail>(`/api/v1/bills/${encodeURIComponent(selectedBill.id)}`);
      setSelectedBill(refreshed);
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to post comment.');
    } finally {
      setBusy(false);
    }
  };

  const submitDispute = async () => {
    if (!selectedBill || !disputeReason.trim()) return;
    setBusy(true);
    try {
      const updated = await apiFetch<BillDetail>(
        `/api/v1/bills/${encodeURIComponent(selectedBill.id)}/dispute`,
        { method: 'POST', body: { reason: disputeReason.trim() } }
      );
      setSelectedBill(updated);
      setDisputeReason('');
      await loadBills();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to open dispute.');
    } finally {
      setBusy(false);
    }
  };

  const resolveDispute = async () => {
    if (!selectedBill || !disputeResolveMemo.trim()) return;
    setBusy(true);
    setError(null);
    try {
      const currency = selectedBill.extracted.currency;
      const body: Record<string, unknown> = {
        resolution: disputeResolution,
        memo: disputeResolveMemo.trim(),
      };
      if (disputeResolution === 'amend_and_repost') {
        if (amendNewCharges.trim()) {
          const nc = parseMajorToMinorCents(amendNewCharges, currency);
          if (nc === null) {
            setError('Invalid replacement new charges amount.');
            setBusy(false);
            return;
          }
          body.replacement_new_charges_cents = nc;
        }
        if (amendAdjustments.trim()) {
          const adj = parseMajorToMinorCents(amendAdjustments, currency);
          if (adj === null) {
            setError('Invalid replacement adjustments amount.');
            setBusy(false);
            return;
          }
          body.replacement_adjustments_credits_cents = adj;
        }
      }
      const updated = await apiFetch<BillDetail>(
        `/api/v1/bills/${encodeURIComponent(selectedBill.id)}/dispute/resolve`,
        { method: 'POST', body }
      );
      setSelectedBill(updated);
      setDisputeResolveMemo('');
      setAmendNewCharges('');
      setAmendAdjustments('');
      await loadBills();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to resolve dispute.');
    } finally {
      setBusy(false);
    }
  };

  const ocrRemainingPages = async (billId: string) => {
    setBusy(true);
    setError(null);
    try {
      const updated = await apiFetch<BillDetail>(
        `/api/v1/bills/${encodeURIComponent(billId)}/ocr-remaining-pages`,
        { method: 'POST' }
      );
      setSelectedBill(updated);
      await loadBills();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to OCR remaining pages.');
    } finally {
      setBusy(false);
    }
  };

  const displayedList = tab === 'review' ? reviewQueue : bills;

  return (
    <div className="space-y-4">
      <ErrorBanner message={error} />

      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h1 className="text-2xl font-bold">Bills & HITL Review</h1>
          <p className="text-xs" style={{ color: 'var(--sh-text-muted)' }}>
            Arrears-protected splitting · Integer minor units · Side-by-side PDF verification
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <label className="sh-btn-primary px-3 py-1.5 text-xs inline-flex items-center gap-1.5 cursor-pointer">
            <Upload className="h-3.5 w-3.5" />
            <span>Upload PDF / EML</span>
            <input type="file" accept=".pdf,.eml,.png,.jpg,.jpeg" className="hidden" onChange={handleUpload} />
          </label>
          <button
            type="button"
            onClick={() => setShowManualForm((v) => !v)}
            className="sh-btn-secondary px-3 py-1.5 text-xs inline-flex items-center gap-1.5"
          >
            <Plus className="h-3.5 w-3.5" />
            Log Ad-Hoc Bill
          </button>
        </div>
      </div>

      {showManualForm && (
        <form onSubmit={handleManualCreate} className="sh-card p-4 space-y-3">
          <h2 className="text-sm font-semibold">Manual Ad-Hoc Shared Expense</h2>
          <div className="grid grid-cols-1 sm:grid-cols-4 gap-3">
            <input
              className="sh-input"
              placeholder="Vendor / Description"
              value={manualVendor}
              onChange={(e) => setManualVendor(e.target.value)}
              required
            />
            <select
              className="sh-input"
              value={manualCategory}
              onChange={(e) => setManualCategory(e.target.value as BillCategory)}
            >
              <option value="electricity">Electricity</option>
              <option value="gas">Gas</option>
              <option value="water">Water</option>
              <option value="internet">Internet</option>
              <option value="rent">Rent</option>
              <option value="consumables">Consumables</option>
              <option value="other">Other</option>
            </select>
            <input
              className="sh-input font-mono"
              placeholder={`Amount (${defaultCurrency})`}
              value={manualAmount}
              onChange={(e) => setManualAmount(e.target.value)}
              required
            />
            <input
              type="date"
              className="sh-input font-mono"
              value={manualDueDate}
              onChange={(e) => setManualDueDate(e.target.value)}
            />
          </div>
          <div className="flex gap-2">
            <button type="submit" disabled={busy} className="sh-btn-primary px-3 py-1.5 text-xs">
              Create Draft Bill
            </button>
            <button type="button" onClick={() => setShowManualForm(false)} className="sh-btn-secondary px-3 py-1.5 text-xs">
              Cancel
            </button>
          </div>
        </form>
      )}

      {/* Tabs */}
      <div className="flex gap-2 border-b pb-2" style={{ borderColor: 'var(--sh-border)' }}>
        <button
          type="button"
          onClick={() => setTab('all')}
          className={tab === 'all' ? 'sh-btn-primary px-3 py-1.5 text-xs' : 'sh-btn-secondary px-3 py-1.5 text-xs'}
        >
          All Bills ({bills.length})
        </button>
        {me.role !== 'former_tenant' && (
          <>
            <button
              type="button"
              onClick={() => setTab('review')}
              className={tab === 'review' ? 'sh-btn-primary px-3 py-1.5 text-xs' : 'sh-btn-secondary px-3 py-1.5 text-xs'}
            >
              HITL Review Queue ({reviewQueue.length})
            </button>
            <button
              type="button"
              onClick={() => setTab('schedules')}
              className={tab === 'schedules' ? 'sh-btn-primary px-3 py-1.5 text-xs' : 'sh-btn-secondary px-3 py-1.5 text-xs'}
            >
              Recurring ({schedules.length})
            </button>
          </>
        )}
      </div>

      {tab === 'schedules' ? (
        <div className="sh-card p-4 space-y-2">
          <h2 className="text-sm font-semibold flex items-center gap-2">
            <Repeat className="h-4 w-4" />
            Recurring Rent & Fixed Schedules
          </h2>
          {schedules.length === 0 ? (
            <p className="text-sm" style={{ color: 'var(--sh-text-muted)' }}>No recurring schedules configured.</p>
          ) : (
            schedules.map((s) => (
              <div key={s.id} className="flex flex-wrap items-center justify-between gap-2 p-2.5 rounded" style={{ backgroundColor: 'var(--sh-surface-muted)' }}>
                <div>
                  <div className="font-medium text-sm">{s.title} ({s.cadence})</div>
                  <div className="text-xs font-mono" style={{ color: 'var(--sh-text-muted)' }}>
                    {formatMinorUnits(s.amount_cents, s.currency)} · Next: {s.next_run_date} · {s.split_strategy}
                  </div>
                </div>
                {isAdmin && (
                  <button
                    type="button"
                    onClick={async () => {
                      setError(null);
                      try {
                        await apiFetch(`/api/v1/recurring-schedules/${encodeURIComponent(s.id)}/run-now`, { method: 'POST' });
                        await loadBills();
                      } catch (err: unknown) {
                        setError(err instanceof Error ? err.message : 'Failed to run schedule.');
                      }
                    }}
                    className="sh-btn-secondary px-2.5 py-1 text-xs"
                  >
                    Run Now
                  </button>
                )}
              </div>
            ))
          )}
        </div>
      ) : (
        <div className="grid grid-cols-1 lg:grid-cols-12 gap-4">
          {/* Left Bill List */}
          <div className="lg:col-span-4 space-y-2">
            {displayedList.length === 0 ? (
              <div className="sh-card p-4 text-sm" style={{ color: 'var(--sh-text-muted)' }}>
                No bills in this view.
              </div>
            ) : (
              displayedList.map((b) => {
                const active = selectedBill?.id === b.id;
                return (
                  <button
                    key={b.id}
                    type="button"
                    onClick={() => {
                      setSelectedBill(b);
                      setSplitPreview(null);
                    }}
                    className="w-full text-left sh-card p-3 space-y-1 transition-colors"
                    style={{
                      borderColor: active ? 'var(--sh-accent)' : 'var(--sh-border)',
                      backgroundColor: active ? 'var(--sh-accent-soft)' : 'var(--sh-surface)',
                    }}
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span className="font-semibold text-sm truncate">{b.extracted.vendor_name}</span>
                      <ValidationBadge status={b.extracted.validation_status} />
                    </div>
                    <div className="flex items-center justify-between text-xs font-mono">
                      <span>{formatMinorUnits(b.splittable_principal_cents, b.extracted.currency)}</span>
                      <span>{b.status}</span>
                    </div>
                    <div className="text-[11px]" style={{ color: 'var(--sh-text-muted)' }}>
                      Due {formatShortDate(b.extracted.due_date)} · {b.extracted.extraction_tier}
                    </div>
                  </button>
                );
              })
            )}
          </div>

          {/* Right Side-by-Side Review & Split Workspace */}
          <div className="lg:col-span-8 space-y-4">
            {!selectedBill ? (
              <div className="sh-card p-6 text-sm" style={{ color: 'var(--sh-text-muted)' }}>
                Select a bill from the list to inspect its source PDF, arrears guard breakdown, and Hamilton rounding splits.
              </div>
            ) : (
              <>
                <div className="grid grid-cols-1 xl:grid-cols-2 gap-4">
                  <BillPreviewer
                    billId={selectedBill.id}
                    pdfPasswordRequired={selectedBill.pdf_password_required}
                    isAdmin={isAdmin}
                    onUnlocked={loadBills}
                  />

                  <div className="sh-card p-4 space-y-3">
                    <div className="flex items-center justify-between gap-2">
                      <div>
                        <h2 className="font-bold text-base">{selectedBill.extracted.vendor_name}</h2>
                        <div className="text-xs" style={{ color: 'var(--sh-text-muted)' }}>
                          Tier: {selectedBill.extracted.extraction_tier} · Confidence:{' '}
                          {Math.round(selectedBill.extracted.confidence_score * 100)}%
                        </div>
                      </div>
                      <ValidationBadge status={selectedBill.extracted.validation_status} />
                    </div>

                    {/* Arrears Anti-Double-Counting Breakdown */}
                    {selectedBill.overdue_carryover_cents > 0 && (
                      <div
                        className="rounded p-2.5 text-xs flex items-start gap-2"
                        style={{ backgroundColor: 'var(--sh-warn-soft)', color: 'var(--sh-warn)' }}
                      >
                        <AlertTriangle className="h-4 w-4 shrink-0 mt-0.5" />
                        <div>
                          <div className="font-semibold">ARREARS GUARD ACTIVE (Anti-Double-Counting)</div>
                          <div>
                            {formatMinorUnits(selectedBill.overdue_carryover_cents, selectedBill.extracted.currency)}{' '}
                            unpaid carried-over balance is excluded from splitting.
                          </div>
                        </div>
                      </div>
                    )}

                    <div className="rounded p-3 space-y-1 text-xs font-mono" style={{ backgroundColor: 'var(--sh-surface-muted)' }}>
                      <div className="flex justify-between">
                        <span>Previous Balance:</span>
                        <span>{formatMinorUnits(selectedBill.extracted.previous_balance_cents, selectedBill.extracted.currency)}</span>
                      </div>
                      <div className="flex justify-between">
                        <span>Payments Received:</span>
                        <span>-{formatMinorUnits(selectedBill.extracted.payments_received_cents, selectedBill.extracted.currency)}</span>
                      </div>
                      <div className="flex justify-between">
                        <span>New Charges:</span>
                        <span>{formatMinorUnits(selectedBill.extracted.new_charges_cents, selectedBill.extracted.currency)}</span>
                      </div>
                      <div className="flex justify-between">
                        <span>Adjustments / Credits:</span>
                        <span>{formatMinorUnits(selectedBill.extracted.adjustments_credits_cents, selectedBill.extracted.currency)}</span>
                      </div>
                      <div className="flex justify-between border-t pt-1 font-bold" style={{ borderColor: 'var(--sh-border)' }}>
                        <span>SPLITTING PRINCIPAL:</span>
                        <span>{formatMinorUnits(selectedBill.splittable_principal_cents, selectedBill.extracted.currency)}</span>
                      </div>
                    </div>

                    {/* Split Controls & Preview */}
                    {(selectedBill.status === 'DRAFT' || selectedBill.status === 'NEEDS_REVIEW') && (
                      <div className="space-y-2 border-t pt-3" style={{ borderColor: 'var(--sh-border)' }}>
                        <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
                          <div>
                            <label className="text-xs font-medium block mb-1">Split Strategy</label>
                            <select
                              className="sh-input text-xs"
                              aria-label="Split Strategy"
                              value={splitStrategy}
                              onChange={(e) => setSplitStrategy(e.target.value as SplitStrategy)}
                            >
                              <option value="equal">Equal</option>
                              <option value="room_weight">Room Weight</option>
                              <option value="fixed_plus_remainder">Fixed + Remainder</option>
                              <option value="percentage_bps">Percentage (bps)</option>
                              <option value="hybrid_supply_plus_usage">Hybrid Supply + Usage</option>
                              <option value="ha_submeter_kwh">HA Sub-meter kWh</option>
                              <option value="itemized_lines">Itemised Lines</option>
                            </select>
                          </div>
                          <div>
                            <label className="text-xs font-medium block mb-1">Vacancy Policy</label>
                            <select
                              className="sh-input text-xs"
                              aria-label="Vacancy Policy"
                              value={vacancyPolicy}
                              onChange={(e) => setVacancyPolicy(e.target.value as VacancyPolicy)}
                            >
                              <option value="absorb_by_active">Absorb by Active</option>
                              <option value="charge_house_fund">Charge House Fund</option>
                              <option value="charge_landlord">Charge Landlord</option>
                            </select>
                          </div>
                        </div>
                        {splitStrategy === 'hybrid_supply_plus_usage' && (
                          <label
                            className="flex items-center gap-2 text-xs p-2 rounded border cursor-pointer"
                            style={{
                              borderColor: 'var(--sh-border)',
                              backgroundColor: 'var(--sh-surface-muted)',
                            }}
                          >
                            <input
                              type="checkbox"
                              checked={useSubmeterKwh}
                              onChange={(e) => setUseSubmeterKwh(e.target.checked)}
                              aria-label="Use attributed HA power/energy meters for usage split"
                            />
                            <span>Use attributed HA power/energy meters for usage split</span>
                          </label>
                        )}
                        {splitStrategy === 'ha_submeter_kwh' && (
                          <p className="text-xs" style={{ color: 'var(--sh-text-muted)' }}>
                            Uses active resident power meters, opted-in sensors, and room sub-meter fallbacks from Home Assistant Recorder.
                          </p>
                        )}
                        <div className="flex flex-wrap gap-2">
                          <button
                            type="button"
                            disabled={busy}
                            onClick={() => runSplitPreview(selectedBill.id)}
                            className="sh-btn-secondary px-3 py-1.5 text-xs inline-flex items-center gap-1"
                          >
                            <Split className="h-3.5 w-3.5" />
                            Preview Hamilton Split
                          </button>
                          {isAdmin && (
                            <>
                              <button
                                type="button"
                                disabled={busy}
                                onClick={() => approveBill(selectedBill.id)}
                                className="sh-btn-primary px-3 py-1.5 text-xs inline-flex items-center gap-1"
                              >
                                <Check className="h-3.5 w-3.5" />
                                Approve & Post Ledger
                              </button>
                              <button
                                type="button"
                                disabled={busy}
                                onClick={() => rejectBill(selectedBill.id)}
                                className="sh-btn-secondary px-2.5 py-1.5 text-xs inline-flex items-center gap-1"
                              >
                                <XCircle className="h-3.5 w-3.5" />
                                Dismiss
                              </button>
                              <button
                                type="button"
                                disabled={busy}
                                onClick={() => ocrRemainingPages(selectedBill.id)}
                                className="sh-btn-secondary px-2.5 py-1.5 text-xs inline-flex items-center gap-1"
                              >
                                OCR Remaining Pages
                              </button>
                            </>
                          )}
                        </div>
                      </div>
                    )}

                    {/* Shares Table (Preview or Posted) */}
                    <div className="space-y-1.5">
                      <div className="text-xs font-semibold uppercase tracking-wide">
                        {splitPreview ? 'Hamilton Split Preview' : 'Bill Shares'}
                      </div>
                      <div className="space-y-1">
                        {(splitPreview?.shares ?? selectedBill.shares).map((s) => (
                          <div
                            key={s.id || `${s.target_type}-${s.resident_id}`}
                            className="flex items-center justify-between text-xs p-2 rounded"
                            style={{ backgroundColor: 'var(--sh-surface-muted)' }}
                          >
                            <div>
                              <span className="font-medium">
                                {s.target_type === 'RESIDENT' ? residentName(s.resident_id) : s.target_type}
                              </span>
                              {s.occupied_days !== undefined && s.total_period_days ? (
                                <span className="ml-2 text-xs" style={{ color: 'var(--sh-text-muted)' }}>
                                  ({s.occupied_days}/{s.total_period_days}d)
                                </span>
                              ) : null}
                            </div>
                            <span className="font-mono font-semibold">
                              {formatMinorUnits(s.share_cents, selectedBill.extracted.currency)}
                            </span>
                          </div>
                        ))}
                      </div>
                    </div>

                    {/* Attributed Power Meter Telemetry & Guardrail Flags */}
                    {splitPreview &&
                      ((splitPreview.flags && splitPreview.flags.length > 0) ||
                        (splitPreview.submeter_breakdown &&
                          splitPreview.submeter_breakdown.length > 0)) && (
                        <div
                          className="space-y-2 border-t pt-3"
                          style={{ borderColor: 'var(--sh-border)' }}
                        >
                          <div className="text-xs font-semibold flex items-center gap-1.5">
                            <Zap className="h-3.5 w-3.5" style={{ color: 'var(--sh-accent)' }} />
                            Attributed Power Meter Telemetry
                          </div>

                          {splitPreview.flags && splitPreview.flags.length > 0 && (
                            <div className="space-y-1.5">
                              {splitPreview.flags.map((flag) => {
                                const info = splitFlagPresentation(flag);
                                return (
                                  <div
                                    key={flag}
                                    className="rounded p-2 text-xs flex items-start gap-2"
                                    style={{ backgroundColor: info.bg, color: info.fg }}
                                  >
                                    <AlertTriangle className="h-3.5 w-3.5 shrink-0 mt-0.5" />
                                    <div>
                                      <span className="font-mono font-semibold">{flag}</span>
                                      <span className="ml-1.5">{info.description}</span>
                                    </div>
                                  </div>
                                );
                              })}
                            </div>
                          )}

                          {splitPreview.submeter_breakdown &&
                            splitPreview.submeter_breakdown.length > 0 && (
                              <div className="overflow-x-auto">
                                <table className="w-full text-xs border-collapse">
                                  <thead>
                                    <tr
                                      className="border-b text-left"
                                      style={{
                                        borderColor: 'var(--sh-border)',
                                        color: 'var(--sh-text-muted)',
                                      }}
                                    >
                                      <th className="py-1.5 pr-2 font-medium">Device</th>
                                      <th className="py-1.5 px-2 font-medium">Resident</th>
                                      <th className="py-1.5 px-2 font-medium text-right">Share</th>
                                      <th className="py-1.5 px-2 font-medium text-right">
                                        Measured kWh
                                      </th>
                                      <th className="py-1.5 pl-2 font-medium">Source</th>
                                    </tr>
                                  </thead>
                                  <tbody>
                                    {splitPreview.submeter_breakdown.map((row, idx) => (
                                      <tr
                                        key={`${row.entity_id}-${row.resident_id}-${idx}`}
                                        className="border-b"
                                        style={{ borderColor: 'var(--sh-border)' }}
                                      >
                                        <td className="py-1.5 pr-2 align-top">
                                          <div className="font-medium">{row.device_label}</div>
                                          <div
                                            className="font-mono"
                                            style={{ color: 'var(--sh-text-muted)' }}
                                          >
                                            {row.entity_id} · {METER_KIND_SHORT[row.meter_kind]}
                                          </div>
                                        </td>
                                        <td className="py-1.5 px-2 align-top">
                                          {row.resident_name}
                                        </td>
                                        <td className="py-1.5 px-2 align-top font-mono text-right">
                                          {formatBpsPercent(row.attribution_pct_bps)}
                                        </td>
                                        <td className="py-1.5 px-2 align-top font-mono text-right font-semibold">
                                          {formatWhAsKwh(row.wh)}
                                        </td>
                                        <td className="py-1.5 pl-2 align-top">
                                          <div>
                                            {TELEMETRY_SOURCE_LABELS[row.source] ?? row.source}
                                          </div>
                                          {(row.coverage_pct !== null ||
                                            (row.max_gap_hours !== null &&
                                              row.max_gap_hours > 0)) && (
                                            <div
                                              className="font-mono"
                                              style={{ color: 'var(--sh-text-muted)' }}
                                            >
                                              {row.coverage_pct !== null
                                                ? `${Math.round(row.coverage_pct)}% cov`
                                                : ''}
                                              {row.coverage_pct !== null &&
                                              row.max_gap_hours !== null &&
                                              row.max_gap_hours > 0
                                                ? ' · '
                                                : ''}
                                              {row.max_gap_hours !== null && row.max_gap_hours > 0
                                                ? `gap ${row.max_gap_hours}h`
                                                : ''}
                                            </div>
                                          )}
                                        </td>
                                      </tr>
                                    ))}
                                  </tbody>
                                  <tfoot>
                                    <tr className="font-semibold">
                                      <td colSpan={3} className="pt-1.5 pr-2 text-right">
                                        Total measured
                                      </td>
                                      <td className="pt-1.5 px-2 font-mono text-right">
                                        {formatWhAsKwh(
                                          splitPreview.submeter_breakdown.reduce(
                                            (sum, row) => sum + row.wh,
                                            0
                                          )
                                        )}
                                      </td>
                                      <td />
                                    </tr>
                                  </tfoot>
                                </table>
                              </div>
                            )}
                        </div>
                      )}
                  </div>
                </div>

                {/* Shared Discussion & Dispute Thread */}
                <div className="sh-card p-4 space-y-3">
                  <div className="flex items-center justify-between">
                    <h3 className="text-sm font-semibold flex items-center gap-1.5">
                      <MessageSquare className="h-4 w-4" />
                      Audit & Dispute Thread
                    </h3>
                    {selectedBill.status === 'APPROVED' && (
                      <div className="flex items-center gap-2">
                        <input
                          className="sh-input text-xs w-48"
                          placeholder="Reason to dispute..."
                          value={disputeReason}
                          onChange={(e) => setDisputeReason(e.target.value)}
                        />
                        <button
                          type="button"
                          onClick={submitDispute}
                          className="sh-btn-secondary px-2.5 py-1.5 text-xs"
                        >
                          Flag Dispute
                        </button>
                      </div>
                    )}
                  </div>
                  <div className="space-y-2">
                    {selectedBill.status === 'DISPUTED' && isAdmin && (
                      <div className="p-3 rounded border space-y-2" style={{ borderColor: 'var(--sh-warn)', backgroundColor: 'var(--sh-warn-soft)' }}>
                        <div className="text-xs font-semibold">Resolve Open Dispute</div>
                        <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
                          <select
                            className="sh-input text-xs"
                            value={disputeResolution}
                            onChange={(e) => setDisputeResolution(e.target.value as 'dismiss' | 'amend_and_repost')}
                            aria-label="Dispute Resolution"
                          >
                            <option value="dismiss">Dismiss Dispute (Keep Bill)</option>
                            <option value="amend_and_repost">Amend & Repost Replacement Bill</option>
                          </select>
                          <input
                            className="sh-input text-xs"
                            placeholder="Resolution memo..."
                            value={disputeResolveMemo}
                            onChange={(e) => setDisputeResolveMemo(e.target.value)}
                          />
                        </div>
                        {disputeResolution === 'amend_and_repost' && (
                          <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
                            <input
                              className="sh-input text-xs"
                              placeholder="Replacement New Charges (optional)"
                              value={amendNewCharges}
                              onChange={(e) => setAmendNewCharges(e.target.value)}
                            />
                            <input
                              className="sh-input text-xs"
                              placeholder="Replacement Adjustments/Credits (optional)"
                              value={amendAdjustments}
                              onChange={(e) => setAmendAdjustments(e.target.value)}
                            />
                          </div>
                        )}
                        <button
                          type="button"
                          disabled={busy || !disputeResolveMemo.trim()}
                          onClick={resolveDispute}
                          className="sh-btn-primary px-3 py-1.5 text-xs"
                        >
                          Resolve Dispute
                        </button>
                      </div>
                    )}
                    {(selectedBill.comments ?? []).map((c) => (
                      <div key={c.id} className="text-xs p-2 rounded" style={{ backgroundColor: 'var(--sh-surface-muted)' }}>
                        <span className="font-semibold">{residentName(c.author_resident_id)}: </span>
                        <span>{c.body}</span>
                      </div>
                    ))}
                  </div>
                  <form onSubmit={submitComment} className="flex gap-2">
                    <input
                      className="sh-input text-xs"
                      placeholder="Add note for housemates..."
                      value={commentBody}
                      onChange={(e) => setCommentBody(e.target.value)}
                    />
                    <button type="submit" disabled={busy} className="sh-btn-secondary px-3 py-1.5 text-xs">
                      Post
                    </button>
                  </form>
                </div>
              </>
            )}
          </div>
        </div>
      )}
    </div>
  );
}

import { useCallback, useEffect, useState } from 'react';
import {
  AlertTriangle,
  ArrowUpRight,
  Check,
  EyeOff,
  GitBranch,
  Landmark,
  RefreshCw,
  Shield,
  TrendingDown,
  Upload,
} from 'lucide-react';
import { apiFetch } from '../lib/ingress';
import { formatMinorUnits, formatShortDate } from '../lib/format';
import type {
  AuthMeResponse,
  BankConnection,
  BankTransactionEvent,
  BankTransactionRule,
  BankTransactionSplit,
  CashflowForecastResponse,
  HouseSettings,
  ReconciliationCandidate,
  Resident,
  VendorProfile,
} from '../lib/types';
import { TrustBadge } from '../components/TrustBadge';
import { ErrorBanner } from '../components/ErrorBanner';

interface BankingPageProps {
  me: AuthMeResponse;
  house: HouseSettings | null;
}

export function BankingPage({ me, house }: BankingPageProps) {
  const isAdmin = me.role === 'admin';
  const defaultCurrency = house?.default_currency ?? 'AUD';

  const [connections, setConnections] = useState<BankConnection[]>([]);
  const [quarantine, setQuarantine] = useState<BankTransactionEvent[]>([]);
  const [sharedTxs, setSharedTxs] = useState<BankTransactionEvent[]>([]);
  const [sharedSplits, setSharedSplits] = useState<BankTransactionSplit[]>([]);
  const [splitBillFilter, setSplitBillFilter] = useState('');
  const [selectedSplitKey, setSelectedSplitKey] = useState<string | null>(null);
  const [eventSplitsMap, setEventSplitsMap] = useState<Record<string, BankTransactionSplit[]>>({});
  const [loadingSplitsEventId, setLoadingSplitsEventId] = useState<string | null>(null);
  const [candidates, setCandidates] = useState<ReconciliationCandidate[]>([]);
  const [forecast, setForecast] = useState<CashflowForecastResponse | null>(null);
  const [rules, setRules] = useState<BankTransactionRule[]>([]);
  const [residents, setResidents] = useState<Resident[]>([]);
  const [vendors, setVendors] = useState<VendorProfile[]>([]);
  const [importAccountId, setImportAccountId] = useState('');
  const [importDryRun, setImportDryRun] = useState(false);
  const [importResultMsg, setImportResultMsg] = useState<string | null>(null);
  const [ruleStatusMsg, setRuleStatusMsg] = useState<string | null>(null);
  const [webhookMsg, setWebhookMsg] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [isVaultLocked, setIsVaultLocked] = useState(false);
  const [busy, setBusy] = useState(false);

  // Rule creation form
  const [ruleName, setRuleName] = useState('');
  const [ruleRegex, setRuleRegex] = useState('');
  const [ruleAction, setRuleAction] = useState<BankTransactionRule['action_type']>('auto_promote_shared');
  const [targetVendorId, setTargetVendorId] = useState('');
  const [targetResidentId, setTargetResidentId] = useState('');

  const allAccounts = connections.flatMap((c) => c.accounts);

  const loadSharedSplits = useCallback(async (billId?: string) => {
    const query = billId?.trim()
      ? `/api/v1/banking/transactions/splits?limit=50&bill_id=${encodeURIComponent(billId.trim())}`
      : '/api/v1/banking/transactions/splits?limit=50';
    const res = await apiFetch<BankTransactionSplit[]>(query);
    setSharedSplits(Array.isArray(res) ? res : []);
  }, []);

  const loadBanking = useCallback(async () => {
    setError(null);
    setIsVaultLocked(false);
    try {
      const [txRes, fcRes, splitsRes] = await Promise.all([
        apiFetch<{ total: number; items: BankTransactionEvent[] }>('/api/v1/banking/transactions?limit=50'),
        apiFetch<CashflowForecastResponse>('/api/v1/banking/cashflow-forecast?horizon_days=60'),
        apiFetch<BankTransactionSplit[]>('/api/v1/banking/transactions/splits?limit=50'),
      ]);
      setSharedTxs(Array.isArray(txRes?.items) ? txRes.items : []);
      setForecast(fcRes);
      setSharedSplits(Array.isArray(splitsRes) ? splitsRes : []);

      if (isAdmin) {
        const [connRes, qRes, recRes, ruleRes, resRes, vendRes] = await Promise.all([
          apiFetch<BankConnection[]>('/api/v1/banking/connections'),
          apiFetch<{ total: number; items: BankTransactionEvent[] }>('/api/v1/banking/quarantine'),
          apiFetch<ReconciliationCandidate[]>('/api/v1/banking/reconciliation/pending'),
          apiFetch<BankTransactionRule[]>('/api/v1/banking/rules'),
          apiFetch<Resident[]>('/api/v1/residents'),
          apiFetch<VendorProfile[]>('/api/v1/vendors'),
        ]);
        const safeConns = Array.isArray(connRes) ? connRes : [];
        setConnections(safeConns);
        setQuarantine(Array.isArray(qRes?.items) ? qRes.items : []);
        setCandidates(Array.isArray(recRes) ? recRes : []);
        setRules(Array.isArray(ruleRes) ? ruleRes : []);
        setResidents(Array.isArray(resRes) ? resRes : []);
        setVendors(Array.isArray(vendRes) ? vendRes : []);
        const firstAcctId = safeConns.flatMap((c) => c.accounts)[0]?.id ?? '';
        setImportAccountId((prev) => prev || firstAcctId);
      }
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : 'Failed to load banking.';
      if (msg.toLowerCase().includes('locked')) setIsVaultLocked(true);
      setError(msg);
    }
  }, [isAdmin]);

  const inspectEventSplits = async (eventId: string, panelKey: string) => {
    if (selectedSplitKey === panelKey) {
      setSelectedSplitKey(null);
      return;
    }
    setSelectedSplitKey(panelKey);
    setLoadingSplitsEventId(eventId);
    setError(null);
    try {
      const res = await apiFetch<BankTransactionSplit[]>(
        `/api/v1/banking/transactions/${encodeURIComponent(eventId)}/splits`
      );
      setEventSplitsMap((prev) => ({
        ...prev,
        [eventId]: Array.isArray(res) ? res : [],
      }));
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to load transaction splits.');
    } finally {
      setLoadingSplitsEventId(null);
    }
  };

  const applySplitFilter = async (e: React.FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      await loadSharedSplits(splitBillFilter);
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to filter transaction splits.');
    } finally {
      setBusy(false);
    }
  };

  useEffect(() => {
    loadBanking();
  }, [loadBanking]);

  const promoteTx = async (eventId: string, residentId?: string | null, memo?: string | null) => {
    setBusy(true);
    setError(null);
    try {
      await apiFetch(`/api/v1/banking/quarantine/${encodeURIComponent(eventId)}/promote`, {
        method: 'POST',
        body: {
          reconcile_bill_ids: [],
          resident_id: residentId ?? null,
          memo: memo ?? null,
          splits: null,
        },
      });
      await loadBanking();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Promote failed.');
    } finally {
      setBusy(false);
    }
  };

  const dismissTx = async (eventId: string) => {
    setBusy(true);
    setError(null);
    try {
      await apiFetch(`/api/v1/banking/quarantine/${encodeURIComponent(eventId)}/dismiss`, {
        method: 'POST',
      });
      await loadBanking();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Dismiss failed.');
    } finally {
      setBusy(false);
    }
  };

  const toggleAccountMode = async (accountId: string, currentMode: 'MIXED_PERSONAL' | 'DEDICATED_HOUSE') => {
    setError(null);
    try {
      const nextMode = currentMode === 'MIXED_PERSONAL' ? 'DEDICATED_HOUSE' : 'MIXED_PERSONAL';
      await apiFetch(`/api/v1/banking/accounts/${encodeURIComponent(accountId)}`, {
        method: 'PATCH',
        body: { account_mode: nextMode },
      });
      await loadBanking();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to update account mode.');
    }
  };

  const syncConnection = async (connectionId: string) => {
    setError(null);
    try {
      await apiFetch(`/api/v1/banking/connections/${encodeURIComponent(connectionId)}/sync`, {
        method: 'POST',
      });
      await loadBanking();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Sync failed.');
    }
  };

  const testWebhook = async (connectionId: string) => {
    setBusy(true);
    setError(null);
    setWebhookMsg(null);
    try {
      const res = await apiFetch<{ ok: boolean; latency_ms?: number }>(
        `/api/v1/banking/connections/${encodeURIComponent(connectionId)}/test-webhook`,
        { method: 'POST' }
      );
      setWebhookMsg(res.ok ? `Webhook ping OK (${res.latency_ms ?? 0} ms).` : 'Webhook ping returned not OK.');
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Webhook test failed.');
    } finally {
      setBusy(false);
    }
  };

  const refreshConnectionAccounts = async (connectionId: string) => {
    setBusy(true);
    setError(null);
    try {
      const accts = await apiFetch<BankConnection['accounts']>(
        `/api/v1/banking/connections/${encodeURIComponent(connectionId)}/accounts`
      );
      setConnections((prev) =>
        prev.map((c) => (c.id === connectionId ? { ...c, accounts: accts } : c))
      );
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to refresh accounts.');
    } finally {
      setBusy(false);
    }
  };

  const dryRunRule = async (ruleId: string) => {
    setBusy(true);
    setError(null);
    setRuleStatusMsg(null);
    try {
      const res = await apiFetch<{ rule_id: string; matched_count: number }>(
        `/api/v1/banking/rules/${encodeURIComponent(ruleId)}/dry-run`,
        { method: 'POST' }
      );
      setRuleStatusMsg(`Dry run matched ${res.matched_count} quarantined transaction(s).`);
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Dry run failed.');
    } finally {
      setBusy(false);
    }
  };

  const toggleRuleActive = async (rule: BankTransactionRule) => {
    setBusy(true);
    setError(null);
    try {
      await apiFetch(`/api/v1/banking/rules/${encodeURIComponent(rule.id)}`, {
        method: 'PATCH',
        body: { is_active: !rule.is_active },
      });
      await loadBanking();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to update rule.');
    } finally {
      setBusy(false);
    }
  };

  const deleteRule = async (ruleId: string) => {
    setBusy(true);
    setError(null);
    try {
      await apiFetch(`/api/v1/banking/rules/${encodeURIComponent(ruleId)}`, {
        method: 'DELETE',
      });
      await loadBanking();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to delete rule.');
    } finally {
      setBusy(false);
    }
  };

  const applyAllRules = async () => {
    setBusy(true);
    setError(null);
    setRuleStatusMsg(null);
    try {
      const res = await apiFetch<{ evaluated_count?: number; promoted_count?: number; matched_count?: number }>(
        '/api/v1/banking/rules/apply',
        { method: 'POST', body: {} }
      );
      setRuleStatusMsg(
        `Applied rules: ${res.promoted_count ?? 0} promoted, ${res.matched_count ?? 0} matched.`
      );
      await loadBanking();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Apply rules failed.');
    } finally {
      setBusy(false);
    }
  };

  const handleStatementImport = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    if (!file) return;
    if (!importAccountId) {
      setError('Select a target bank account before importing a statement.');
      e.target.value = '';
      return;
    }
    setBusy(true);
    setError(null);
    setImportResultMsg(null);
    try {
      const fd = new FormData();
      fd.append('file', file);
      fd.append('account_id', importAccountId);
      fd.append('dry_run', importDryRun ? 'true' : 'false');
      const res = await apiFetch<{
        dry_run: boolean;
        total_rows: number;
        imported_count: number;
        duplicate_count: number;
        quarantined_count: number;
      }>('/api/v1/banking/imports', { method: 'POST', body: fd });
      setImportResultMsg(
        `${res.dry_run ? 'Dry-run' : 'Imported'}: ${res.imported_count}/${res.total_rows} rows (${res.duplicate_count} duplicates, ${res.quarantined_count} quarantined)`
      );
      await loadBanking();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Statement import failed.');
    } finally {
      setBusy(false);
      e.target.value = '';
    }
  };

  const confirmMatch = async (cand: ReconciliationCandidate) => {
    setBusy(true);
    setError(null);
    try {
      await apiFetch('/api/v1/banking/reconciliation/match', {
        method: 'POST',
        body: {
          transaction_event_id: cand.transaction.event_id,
          link_type: cand.candidate_resident_id ? 'RESIDENT_INFLOW' : 'BILL_SETTLEMENT',
          bill_ids: cand.candidate_bill_ids,
          resident_id: cand.candidate_resident_id ?? null,
        },
      });
      await loadBanking();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Match confirmation failed.');
    } finally {
      setBusy(false);
    }
  };

  const createRule = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!ruleName.trim() || !ruleRegex.trim()) return;
    if (ruleAction === 'tag_vendor' && !targetVendorId) {
      setError('Select a target vendor for tag_vendor rules.');
      return;
    }
    if (ruleAction === 'tag_resident' && !targetResidentId) {
      setError('Select a target resident for tag_resident rules.');
      return;
    }
    setBusy(true);
    setError(null);
    try {
      await apiFetch('/api/v1/banking/rules', {
        method: 'POST',
        body: {
          name: ruleName.trim(),
          match_regex: ruleRegex.trim(),
          action_type: ruleAction,
          target_vendor_id: ruleAction === 'tag_vendor' ? targetVendorId || null : null,
          target_resident_id: ruleAction === 'tag_resident' ? targetResidentId || null : null,
        },
      });
      setRuleName('');
      setRuleRegex('');
      setTargetVendorId('');
      setTargetResidentId('');
      await loadBanking();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to save rule.');
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="space-y-5">
      <ErrorBanner message={error} isVaultLocked={isVaultLocked} />
      {importResultMsg && (
        <div className="sh-card p-3 text-xs font-mono" style={{ backgroundColor: 'var(--sh-success-soft)', color: 'var(--sh-success)' }}>
          {importResultMsg}
        </div>
      )}

      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h1 className="text-2xl font-bold">Australian Banking & Privacy Quarantine</h1>
          <p className="text-xs" style={{ color: 'var(--sh-text-muted)' }}>
            Fail-closed <code className="font-mono">PRIVATE_QUARANTINE</code> isolation · {defaultCurrency} · ASIC ePayments Clause 12.2 compliant (zero screen scraping)
          </p>
        </div>
        {isAdmin && (
          <div className="flex flex-wrap items-center gap-2">
            <select
              className="sh-input text-xs w-44"
              value={importAccountId}
              onChange={(e) => setImportAccountId(e.target.value)}
              aria-label="Import target account"
            >
              {allAccounts.length === 0 ? (
                <option value="">No bank accounts yet</option>
              ) : (
                allAccounts.map((a) => (
                  <option key={a.id} value={a.id}>
                    {a.display_name} ({a.account_mode})
                  </option>
                ))
              )}
            </select>
            <label className="text-xs inline-flex items-center gap-1">
              <input
                type="checkbox"
                checked={importDryRun}
                onChange={(e) => setImportDryRun(e.target.checked)}
              />
              Dry-run
            </label>
            <label className="sh-btn-primary px-3 py-1.5 text-xs inline-flex items-center gap-1.5 cursor-pointer">
              <Upload className="h-3.5 w-3.5" />
              <span>Import OFX / CSV / PDF</span>
              <input type="file" accept=".ofx,.qfx,.csv,.qif,.pdf" className="hidden" onChange={handleStatementImport} />
            </label>
          </div>
        )}
      </div>

      {/* Cashflow Runway Forecast */}
      {forecast && (
        <div className="sh-card p-4 space-y-2">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h2 className="text-sm font-semibold flex items-center gap-2">
              <TrendingDown className="h-4 w-4" style={{ color: 'var(--sh-accent)' }} />
              {forecast.horizon_days}-Day Virtual House Pool Runway
            </h2>
            <span className="text-xs font-mono">
              Starting Pool: {formatMinorUnits(forecast.starting_pool_cents, forecast.currency)} · Lowest:{' '}
              {formatMinorUnits(forecast.projected_lowest_cents, forecast.currency)} ({formatShortDate(forecast.lowest_balance_date)})
            </span>
          </div>
          {forecast.shortfall_cents > 0 && (
            <div className="text-xs rounded p-2 flex items-center gap-2" style={{ backgroundColor: 'var(--sh-warn-soft)', color: 'var(--sh-warn)' }}>
              <AlertTriangle className="h-4 w-4 shrink-0" />
              Projected shortfall of {formatMinorUnits(forecast.shortfall_cents, forecast.currency)} across {forecast.at_risk_bills.length} upcoming bills.
            </div>
          )}
        </div>
      )}

      {/* Admin-Only Connections & PRIVATE_QUARANTINE */}
      {isAdmin && (
        <>
          <div className="sh-card p-4 space-y-3">
            <h2 className="text-sm font-semibold flex items-center gap-2">
              <Landmark className="h-4 w-4" />
              Connected Sources & Account Privacy Modes
            </h2>
            {connections.length === 0 ? (
              <p className="text-xs" style={{ color: 'var(--sh-text-muted)' }}>
                No automated bank connections yet. Add Up Bank PAT or CDR bridge in Settings or upload OFX/CSV statements above.
              </p>
            ) : (
              <div className="space-y-3">
                {connections.map((conn) => (
                  <div key={conn.id} className="rounded p-3 border space-y-2" style={{ borderColor: 'var(--sh-border)' }}>
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div>
                        <div className="font-semibold text-sm">{conn.institution_name} — {conn.label}</div>
                        <div className="text-xs font-mono" style={{ color: 'var(--sh-text-muted)' }}>
                          Adapter: {conn.source_adapter} · Status: {conn.status}
                          {conn.cdr_consent_expires_at && ` · CDR Consent Expires: ${formatShortDate(conn.cdr_consent_expires_at)}`}
                        </div>
                      </div>
                      <div className="flex flex-wrap items-center gap-1.5">
                        <button
                          type="button"
                          onClick={() => syncConnection(conn.id)}
                          className="sh-btn-secondary px-2.5 py-1 text-xs inline-flex items-center gap-1"
                        >
                          <RefreshCw className="h-3.5 w-3.5" />
                          Sync Now
                        </button>
                        <button
                          type="button"
                          onClick={() => refreshConnectionAccounts(conn.id)}
                          className="sh-btn-secondary px-2.5 py-1 text-xs"
                        >
                          Accounts
                        </button>
                        <button
                          type="button"
                          onClick={() => testWebhook(conn.id)}
                          className="sh-btn-secondary px-2.5 py-1 text-xs"
                        >
                          Test Webhook
                        </button>
                      </div>
                    </div>
                    {webhookMsg && (
                      <div className="text-xs font-mono px-2 py-1 rounded" style={{ backgroundColor: 'var(--sh-surface-muted)' }}>
                        {webhookMsg}
                      </div>
                    )}
                    {conn.accounts.map((acct) => (
                      <div key={acct.id} className="flex flex-wrap items-center justify-between gap-2 p-2 rounded text-xs" style={{ backgroundColor: 'var(--sh-surface-muted)' }}>
                        <div>
                          <span className="font-medium">{acct.display_name}</span>
                          <span className="ml-2 font-mono">
                            {acct.balance_cents !== null && acct.balance_cents !== undefined
                              ? formatMinorUnits(acct.balance_cents, acct.currency)
                              : 'Balance hidden'}
                          </span>
                        </div>
                        <button
                          type="button"
                          onClick={() => toggleAccountMode(acct.id, acct.account_mode)}
                          className="sh-btn-secondary px-2 py-1 text-[11px] font-mono"
                        >
                          Mode: {acct.account_mode}
                        </button>
                      </div>
                    ))}
                  </div>
                ))}
              </div>
            )}
          </div>

          {/* Owner-Only Fail-Closed PRIVATE_QUARANTINE */}
          <div className="sh-card p-4 space-y-3 border-l-4" style={{ borderLeftColor: 'var(--sh-accent)' }}>
            <div className="flex items-center justify-between">
              <h2 className="text-sm font-semibold flex items-center gap-2">
                <Shield className="h-4 w-4" style={{ color: 'var(--sh-accent)' }} />
                Owner-Only PRIVATE_QUARANTINE Triage ({quarantine.length})
              </h2>
              <span className="text-[11px]" style={{ color: 'var(--sh-text-muted)' }}>
                Strictly hidden from other housemates until explicitly promoted
              </span>
            </div>
            {quarantine.length === 0 ? (
              <p className="text-xs" style={{ color: 'var(--sh-text-muted)' }}>Quarantine inbox is clear.</p>
            ) : (
              <div className="space-y-2">
                {quarantine.map((tx) => {
                  const panelKey = `quarantine:${tx.event_id}`;
                  const isExpanded = selectedSplitKey === panelKey;
                  const splitsForTx = eventSplitsMap[tx.event_id] ?? [];
                  return (
                    <div key={tx.event_id} className="rounded p-3 space-y-2" style={{ backgroundColor: 'var(--sh-surface-muted)' }}>
                      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-2">
                        <div className="space-y-1">
                          <div className="flex flex-wrap items-center gap-2">
                            <span className="font-semibold text-sm">{tx.counterparty_name || tx.description}</span>
                            <TrustBadge trust={tx.trust_level} />
                          </div>
                          <div className="text-xs font-mono" style={{ color: 'var(--sh-text-muted)' }}>
                            {tx.direction.toUpperCase()} {formatMinorUnits(tx.amount_cents, tx.currency)} · {formatShortDate(tx.occurred_at)} · {tx.osko_reference || tx.description}
                          </div>
                        </div>
                        <div className="flex flex-wrap gap-1.5 shrink-0">
                          <button
                            type="button"
                            disabled={busy}
                            onClick={() => inspectEventSplits(tx.event_id, panelKey)}
                            className="sh-btn-secondary px-2.5 py-1 text-xs inline-flex items-center gap-1"
                          >
                            <GitBranch className="h-3.5 w-3.5" />
                            {isExpanded ? 'Hide Splits' : 'View Splits'}
                          </button>
                          <button
                            type="button"
                            disabled={busy}
                            onClick={() => promoteTx(tx.event_id, null, tx.osko_reference || tx.description)}
                            className="sh-btn-primary px-2.5 py-1 text-xs inline-flex items-center gap-1"
                          >
                            <ArrowUpRight className="h-3.5 w-3.5" />
                            Promote to Shared
                          </button>
                          <button
                            type="button"
                            disabled={busy}
                            onClick={() => dismissTx(tx.event_id)}
                            className="sh-btn-secondary px-2.5 py-1 text-xs inline-flex items-center gap-1"
                          >
                            <EyeOff className="h-3.5 w-3.5" />
                            Keep Private
                          </button>
                        </div>
                      </div>
                      {isExpanded && (
                        <div className="pt-2 border-t space-y-1.5" style={{ borderColor: 'var(--sh-border)' }}>
                          {loadingSplitsEventId === tx.event_id ? (
                            <p className="text-xs" style={{ color: 'var(--sh-text-muted)' }}>Loading child splits...</p>
                          ) : splitsForTx.length === 0 ? (
                            <p className="text-xs" style={{ color: 'var(--sh-text-muted)' }}>
                              No child splits recorded for this transaction.
                            </p>
                          ) : (
                            splitsForTx.map((sp) => (
                              <div key={sp.id} className="flex flex-wrap items-center justify-between gap-2 text-xs p-2 rounded border" style={{ borderColor: 'var(--sh-border)' }}>
                                <div>
                                  <span className="font-medium">{sp.split_label}</span>
                                  <span
                                    className="ml-2 font-mono px-1.5 py-0.5 rounded"
                                    style={
                                      sp.visibility_scope === 'SHARED_HOUSE'
                                        ? { backgroundColor: 'var(--sh-success-soft)', color: 'var(--sh-success)' }
                                        : { backgroundColor: 'var(--sh-warn-soft)', color: 'var(--sh-warn)' }
                                    }
                                  >
                                    {sp.visibility_scope}
                                  </span>
                                  {sp.bill_id && (
                                    <span className="ml-2 font-mono" style={{ color: 'var(--sh-text-muted)' }}>
                                      Bill {sp.bill_id}
                                    </span>
                                  )}
                                </div>
                                <div className="font-mono font-semibold text-right">
                                  {formatMinorUnits(sp.amount_cents, tx.currency)}
                                </div>
                              </div>
                            ))
                          )}
                        </div>
                      )}
                    </div>
                  );
                })}
              </div>
            )}
          </div>

          {/* Pending Reconciliation Matches */}
          {candidates.length > 0 && (
            <div className="sh-card p-4 space-y-2">
              <h2 className="text-sm font-semibold">Reconciliation Candidates ({candidates.length})</h2>
              {candidates.map((cand) => (
                <div key={cand.transaction.event_id} className="rounded p-2.5 flex items-center justify-between gap-2" style={{ backgroundColor: 'var(--sh-surface-muted)' }}>
                  <div className="text-xs">
                    <div className="font-semibold">
                      {formatMinorUnits(cand.transaction.amount_cents, cand.transaction.currency)} · {cand.transaction.description}
                    </div>
                    <div style={{ color: 'var(--sh-text-muted)' }}>
                      {cand.reason} ({Math.round(cand.match_confidence * 100)}% match)
                    </div>
                  </div>
                  <button type="button" disabled={busy} onClick={() => confirmMatch(cand)} className="sh-btn-primary px-2.5 py-1 text-xs inline-flex items-center gap-1">
                    <Check className="h-3.5 w-3.5" /> Confirm Match
                  </button>
                </div>
              ))}
            </div>
          )}

          {/* Regex Rules */}
          <div className="sh-card p-4 space-y-3">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <h2 className="text-sm font-semibold">Auto-Triage Rules ({rules.length})</h2>
              <button
                type="button"
                disabled={busy || rules.length === 0}
                onClick={applyAllRules}
                className="sh-btn-secondary px-2.5 py-1 text-xs"
              >
                Apply Rules Now
              </button>
            </div>
            {ruleStatusMsg && (
              <div className="text-xs font-mono px-2.5 py-1.5 rounded" style={{ backgroundColor: 'var(--sh-surface-muted)' }}>
                {ruleStatusMsg}
              </div>
            )}
            <form onSubmit={createRule} className="grid grid-cols-1 sm:grid-cols-5 gap-2">
              <input className="sh-input text-xs" placeholder="Rule Name" value={ruleName} onChange={(e) => setRuleName(e.target.value)} />
              <input className="sh-input text-xs font-mono" placeholder="Regex e.g. SH-2026-" value={ruleRegex} onChange={(e) => setRuleRegex(e.target.value)} />
              <select className="sh-input text-xs" value={ruleAction} onChange={(e) => setRuleAction(e.target.value as BankTransactionRule['action_type'])}>
                <option value="auto_promote_shared">Auto-Promote Shared</option>
                <option value="auto_dismiss_private">Auto-Keep Private</option>
                <option value="tag_vendor">Tag Vendor</option>
                <option value="tag_resident">Tag Resident</option>
              </select>
              {ruleAction === 'tag_vendor' ? (
                <select className="sh-input text-xs" value={targetVendorId} onChange={(e) => setTargetVendorId(e.target.value)}>
                  <option value="">Select vendor...</option>
                  {vendors.map((v) => (
                    <option key={v.id} value={v.id}>{v.vendor_name}</option>
                  ))}
                </select>
              ) : ruleAction === 'tag_resident' ? (
                <select className="sh-input text-xs" value={targetResidentId} onChange={(e) => setTargetResidentId(e.target.value)}>
                  <option value="">Select resident...</option>
                  {residents.map((r) => (
                    <option key={r.id} value={r.id}>{r.display_name}</option>
                  ))}
                </select>
              ) : (
                <div className="text-xs flex items-center px-2" style={{ color: 'var(--sh-text-muted)' }}>
                  No target needed
                </div>
              )}
              <button type="submit" disabled={busy} className="sh-btn-secondary px-3 py-1.5 text-xs">Add Rule</button>
            </form>
            {rules.length > 0 && (
              <div className="space-y-1.5 pt-2 border-t" style={{ borderColor: 'var(--sh-border)' }}>
                {rules.map((r) => (
                  <div
                    key={r.id}
                    className="flex flex-wrap items-center justify-between gap-2 p-2 rounded text-xs"
                    style={{ backgroundColor: 'var(--sh-surface-muted)' }}
                  >
                    <div>
                      <span className="font-semibold">{r.name}</span>
                      <span className="ml-2 font-mono text-[11px]" style={{ color: 'var(--sh-text-muted)' }}>
                        /{r.match_regex}/ → {r.action_type}
                      </span>
                    </div>
                    <div className="flex flex-wrap items-center gap-1.5">
                      <button
                        type="button"
                        disabled={busy}
                        onClick={() => dryRunRule(r.id)}
                        className="sh-btn-secondary px-2 py-1 text-[11px]"
                      >
                        Dry Run
                      </button>
                      <button
                        type="button"
                        disabled={busy}
                        onClick={() => toggleRuleActive(r)}
                        className="sh-btn-secondary px-2 py-1 text-[11px]"
                      >
                        {r.is_active ? 'Active' : 'Paused'}
                      </button>
                      <button
                        type="button"
                        disabled={busy}
                        onClick={() => deleteRule(r.id)}
                        className="sh-btn-secondary px-2 py-1 text-[11px]"
                      >
                        Delete
                      </button>
                    </div>
                  </div>
                ))}
              </div>
            )}
          </div>
        </>
      )}

      {/* Shared House Promoted Transactions */}
      <div className="sh-card p-4 space-y-2">
        <h2 className="text-sm font-semibold">Promoted Shared House Transactions ({sharedTxs.length})</h2>
        {sharedTxs.length === 0 ? (
          <p className="text-xs" style={{ color: 'var(--sh-text-muted)' }}>
            No shared bank transactions promoted yet.
          </p>
        ) : (
          <div className="space-y-1.5">
            {sharedTxs.map((tx) => {
              const panelKey = `shared:${tx.event_id}`;
              const isExpanded = selectedSplitKey === panelKey;
              const splitsForTx = eventSplitsMap[tx.event_id] ?? [];
              return (
                <div key={tx.event_id} className="p-2 rounded text-xs space-y-2" style={{ backgroundColor: 'var(--sh-surface-muted)' }}>
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div>
                      <span className="font-medium">{tx.counterparty_name || tx.description}</span>
                      <span className="ml-2"><TrustBadge trust={tx.trust_level} /></span>
                    </div>
                    <div className="flex items-center gap-2">
                      <button
                        type="button"
                        onClick={() => inspectEventSplits(tx.event_id, panelKey)}
                        className="sh-btn-secondary px-2 py-1 text-xs inline-flex items-center gap-1"
                      >
                        <GitBranch className="h-3 w-3" />
                        {isExpanded ? 'Hide Splits' : 'View Splits'}
                      </button>
                      <div className="font-mono font-semibold text-right">
                        {tx.direction === 'debit' ? '-' : '+'}
                        {formatMinorUnits(tx.amount_cents, tx.currency)}
                      </div>
                    </div>
                  </div>
                  {isExpanded && (
                    <div className="pt-2 border-t space-y-1.5" style={{ borderColor: 'var(--sh-border)' }}>
                      {loadingSplitsEventId === tx.event_id ? (
                        <p className="text-xs" style={{ color: 'var(--sh-text-muted)' }}>Loading child splits...</p>
                      ) : splitsForTx.length === 0 ? (
                        <p className="text-xs" style={{ color: 'var(--sh-text-muted)' }}>
                          No child splits recorded for this transaction.
                        </p>
                      ) : (
                        splitsForTx.map((sp) => (
                          <div key={sp.id} className="flex flex-wrap items-center justify-between gap-2 text-xs p-2 rounded border" style={{ borderColor: 'var(--sh-border)' }}>
                            <div>
                              <span className="font-medium">{sp.split_label}</span>
                              <span
                                className="ml-2 font-mono px-1.5 py-0.5 rounded"
                                style={
                                  sp.visibility_scope === 'SHARED_HOUSE'
                                    ? { backgroundColor: 'var(--sh-success-soft)', color: 'var(--sh-success)' }
                                    : { backgroundColor: 'var(--sh-warn-soft)', color: 'var(--sh-warn)' }
                                }
                              >
                                {sp.visibility_scope}
                              </span>
                              {sp.bill_id && (
                                <span className="ml-2 font-mono" style={{ color: 'var(--sh-text-muted)' }}>
                                  Bill {sp.bill_id}
                                </span>
                              )}
                            </div>
                            <div className="font-mono font-semibold text-right">
                              {formatMinorUnits(sp.amount_cents, tx.currency)}
                            </div>
                          </div>
                        ))
                      )}
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        )}
      </div>

      {/* Promoted Shared Transaction Splits (Parent MIXED_PERSONAL Totals Stay Isolated) */}
      <div className="sh-card p-4 space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <h2 className="text-sm font-semibold flex items-center gap-1.5">
              <GitBranch className="h-4 w-4" />
              Promoted Shared Transaction Splits ({sharedSplits.length})
            </h2>
            <p className="text-xs" style={{ color: 'var(--sh-text-muted)' }}>
              Partial splits promoted from mixed personal accounts. Parent personal totals remain isolated in <code className="font-mono">PRIVATE_QUARANTINE</code>.
            </p>
          </div>
          <form onSubmit={applySplitFilter} className="flex flex-wrap items-center gap-1.5">
            <input
              className="sh-input text-xs font-mono w-40"
              placeholder="Filter by bill ID..."
              aria-label="Filter shared splits by bill ID"
              value={splitBillFilter}
              onChange={(e) => setSplitBillFilter(e.target.value)}
            />
            <button type="submit" disabled={busy} className="sh-btn-secondary px-2.5 py-1.5 text-xs">
              Filter Splits
            </button>
            {splitBillFilter && (
              <button
                type="button"
                disabled={busy}
                onClick={async () => {
                  setSplitBillFilter('');
                  setBusy(true);
                  setError(null);
                  try {
                    await loadSharedSplits();
                  } catch (err: unknown) {
                    setError(err instanceof Error ? err.message : 'Failed to reload splits.');
                  } finally {
                    setBusy(false);
                  }
                }}
                className="sh-btn-secondary px-2.5 py-1.5 text-xs"
              >
                Clear
              </button>
            )}
          </form>
        </div>

        {sharedSplits.length === 0 ? (
          <p className="text-xs" style={{ color: 'var(--sh-text-muted)' }}>
            No shared transaction splits recorded yet.
          </p>
        ) : (
          <div className="space-y-1.5">
            {sharedSplits.map((sp) => {
              const panelKey = `split:${sp.id}`;
              const isEventExpanded = selectedSplitKey === panelKey;
              const eventSplits = eventSplitsMap[sp.bank_tx_event_id] ?? [];
              return (
                <div key={sp.id} className="p-2.5 rounded text-xs space-y-2" style={{ backgroundColor: 'var(--sh-surface-muted)' }}>
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div>
                      <span className="font-semibold">{sp.split_label}</span>
                      <span
                        className="ml-2 font-mono px-1.5 py-0.5 rounded"
                        style={{ backgroundColor: 'var(--sh-success-soft)', color: 'var(--sh-success)' }}
                      >
                        {sp.visibility_scope}
                      </span>
                      <span className="ml-2 font-mono" style={{ color: 'var(--sh-text-muted)' }}>
                        {formatShortDate(sp.created_at)}
                        {sp.bill_id ? ` · Bill ${sp.bill_id}` : ''}
                      </span>
                    </div>
                    <div className="flex items-center gap-2">
                      <button
                        type="button"
                        onClick={() => inspectEventSplits(sp.bank_tx_event_id, panelKey)}
                        className="sh-btn-secondary px-2 py-1 text-xs"
                      >
                        {isEventExpanded ? 'Hide Event Splits' : 'Inspect Event Splits'}
                      </button>
                      <div className="font-mono font-semibold text-right">
                        {formatMinorUnits(sp.amount_cents, defaultCurrency)}
                      </div>
                    </div>
                  </div>
                  {isEventExpanded && (
                    <div className="pt-2 border-t space-y-1" style={{ borderColor: 'var(--sh-border)' }}>
                      <div className="font-mono text-xs" style={{ color: 'var(--sh-text-muted)' }}>
                        Event {sp.bank_tx_event_id} splits ({eventSplits.length})
                      </div>
                      {loadingSplitsEventId === sp.bank_tx_event_id ? (
                        <p className="text-xs" style={{ color: 'var(--sh-text-muted)' }}>Loading event splits...</p>
                      ) : eventSplits.length === 0 ? (
                        <p className="text-xs" style={{ color: 'var(--sh-text-muted)' }}>
                          No visible child splits for this event.
                        </p>
                      ) : (
                        eventSplits.map((child) => (
                          <div key={child.id} className="flex flex-wrap items-center justify-between gap-2 p-1.5 rounded border" style={{ borderColor: 'var(--sh-border)' }}>
                            <div>
                              <span className="font-medium">{child.split_label}</span>
                              <span
                                className="ml-2 font-mono px-1.5 py-0.5 rounded"
                                style={
                                  child.visibility_scope === 'SHARED_HOUSE'
                                    ? { backgroundColor: 'var(--sh-success-soft)', color: 'var(--sh-success)' }
                                    : { backgroundColor: 'var(--sh-warn-soft)', color: 'var(--sh-warn)' }
                                }
                              >
                                {child.visibility_scope}
                              </span>
                            </div>
                            <div className="font-mono font-semibold text-right">
                              {formatMinorUnits(child.amount_cents, defaultCurrency)}
                            </div>
                          </div>
                        ))
                      )}
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        )}
      </div>
    </div>
  );
}

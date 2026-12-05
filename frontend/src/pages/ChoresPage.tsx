import { useCallback, useEffect, useState } from 'react';
import { ArrowLeftRight, Check, Clock, Heart, Plane, Plus, X } from 'lucide-react';
import { apiFetch } from '../lib/ingress';
import { formatShortDate } from '../lib/format';
import type { AuthMeResponse, ChoreDefinition, ChoreOccurrence, Resident } from '../lib/types';
import { ErrorBanner } from '../components/ErrorBanner';

interface ChoresPageProps {
  me: AuthMeResponse;
}

interface FairnessRow {
  resident_id: string;
  display_name: string;
  completed_points: number;
  active_days: number;
  share_pct: number;
}

export function ChoresPage({ me }: ChoresPageProps) {
  const isGuest = me.role === 'guest';
  const [occurrences, setOccurrences] = useState<ChoreOccurrence[]>([]);
  const [definitions, setDefinitions] = useState<ChoreDefinition[]>([]);
  const [fairness, setFairness] = useState<FairnessRow[]>([]);
  const [residents, setResidents] = useState<Resident[]>([]);
  const [awayActive, setAwayActive] = useState(false);
  const [awayUntil, setAwayUntil] = useState('');
  const [showAdd, setShowAdd] = useState(false);
  const [newName, setNewName] = useState('');
  const [newPoints, setNewPoints] = useState(2);
  const [newMode, setNewMode] = useState<ChoreDefinition['assignment_mode']>('round_robin');
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const loadChores = useCallback(async () => {
    setError(null);
    try {
      const occRes = await apiFetch<ChoreOccurrence[]>('/api/v1/chores/occurrences');
      setOccurrences(occRes);

      if (!isGuest) {
        const [defSettled, resSettled, fairSettled] = await Promise.allSettled([
          apiFetch<ChoreDefinition[]>('/api/v1/chores'),
          apiFetch<Resident[]>('/api/v1/residents'),
          apiFetch<{ residents?: FairnessRow[] }>('/api/v1/chores/fairness'),
        ]);
        if (defSettled.status === 'fulfilled') setDefinitions(defSettled.value);
        if (resSettled.status === 'fulfilled') setResidents(resSettled.value);
        if (fairSettled.status === 'fulfilled') {
          const f = fairSettled.value;
          setFairness(f.residents ?? (Array.isArray(f) ? (f as unknown as FairnessRow[]) : []));
        }
      }
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to load chores.');
    }
  }, [isGuest]);

  useEffect(() => {
    loadChores();
  }, [loadChores]);

  const residentName = (id: string | null | undefined) => {
    if (!id) return 'Anyone (Claimable)';
    if (id === me.resident_id) return me.display_name;
    return residents.find((r) => r.id === id)?.display_name ?? id;
  };

  const completeOccurrence = async (id: string) => {
    setBusy(true);
    setError(null);
    try {
      await apiFetch(`/api/v1/chores/occurrences/${encodeURIComponent(id)}/complete`, {
        method: 'POST',
        body: { channel: me.auth_channel === 'external_portal' ? 'external_portal' : 'ingress_ui' },
        queueIfOffline: true,
        offlineLabel: 'Complete chore',
      });
      await loadChores();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to complete chore.');
    } finally {
      setBusy(false);
    }
  };

  const skipOccurrence = async (id: string, mode: 'snooze_4h' | 'snooze_1d' | 'away_skip') => {
    setBusy(true);
    setError(null);
    try {
      await apiFetch(`/api/v1/chores/occurrences/${encodeURIComponent(id)}/skip`, {
        method: 'POST',
        body: { mode, reason: mode === 'away_skip' ? 'Away mode skip' : 'Snoozed cleanly' },
      });
      await loadChores();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to snooze/skip chore.');
    } finally {
      setBusy(false);
    }
  };

  const swapOccurrence = async (id: string, action: 'request' | 'accept' | 'decline') => {
    setBusy(true);
    setError(null);
    try {
      await apiFetch(`/api/v1/chores/occurrences/${encodeURIComponent(id)}/swap`, {
        method: 'POST',
        body: {
          action,
          note:
            action === 'request'
              ? 'Anyone free to swap this turn?'
              : action === 'accept'
                ? 'Happy to swap!'
                : 'Not available this turn',
        },
      });
      await loadChores();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to process chore swap.');
    } finally {
      setBusy(false);
    }
  };

  const sendThanks = async (id: string) => {
    setError(null);
    try {
      await apiFetch(`/api/v1/chores/occurrences/${encodeURIComponent(id)}/thank`, {
        method: 'POST',
        body: { emoji: '🙌', note: 'Thanks for knocking that out!' },
      });
      await loadChores();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to send thanks.');
    }
  };

  const createChore = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!newName.trim()) return;
    setBusy(true);
    setError(null);
    try {
      await apiFetch('/api/v1/chores', {
        method: 'POST',
        body: {
          name: newName.trim(),
          effort_points: newPoints,
          assignment_mode: newMode,
          recurrence_rrule: 'FREQ=WEEKLY;BYDAY=SU',
        },
      });
      setNewName('');
      setShowAdd(false);
      await loadChores();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to create chore.');
    } finally {
      setBusy(false);
    }
  };

  const toggleAway = async () => {
    setError(null);
    try {
      const next = !awayActive;
      await apiFetch(`/api/v1/residents/${encodeURIComponent(me.resident_id)}`, {
        method: 'PATCH',
        body: {
          away_mode_active: next,
          away_from: next ? new Date().toISOString().slice(0, 10) : null,
          away_until: next && awayUntil ? awayUntil : null,
        },
      });
      setAwayActive(next);
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to update away mode.');
    }
  };

  return (
    <div className="space-y-5">
      <ErrorBanner message={error} />

      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h1 className="text-2xl font-bold sh-glow-text">Peer Chores & Fairness Rotation</h1>
          <p className="text-xs" style={{ color: 'var(--sh-text-muted)' }}>
            Non-punitive adult peer turns · Zero fines or shame badges · Fair swap compensation
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          {!isGuest && (
            <div className="flex items-center gap-1.5">
              <input
                type="date"
                className="sh-input text-xs w-36"
                value={awayUntil}
                onChange={(e) => setAwayUntil(e.target.value)}
                aria-label="Away until date"
              />
              <button type="button" onClick={toggleAway} className={awayActive ? 'sh-btn-primary px-3 py-1.5 text-xs inline-flex items-center gap-1' : 'sh-btn-secondary px-3 py-1.5 text-xs inline-flex items-center gap-1'}>
                <Plane className="h-3.5 w-3.5" />
                {awayActive ? 'Away Mode ON' : 'Set Away'}
              </button>
            </div>
          )}
          {(me.role === 'admin' || me.role === 'member') && (
            <button type="button" onClick={() => setShowAdd((v) => !v)} className="sh-btn-primary px-3 py-1.5 text-xs inline-flex items-center gap-1">
              <Plus className="h-3.5 w-3.5" /> Add Chore
            </button>
          )}
        </div>
      </div>

      {showAdd && (
        <form onSubmit={createChore} className="sh-card p-4 grid grid-cols-1 sm:grid-cols-4 gap-3">
          <input className="sh-input text-xs" placeholder="Chore name (e.g. Vacuum hallway)" value={newName} onChange={(e) => setNewName(e.target.value)} required />
          <select className="sh-input text-xs" value={newPoints} onChange={(e) => setNewPoints(Number(e.target.value))}>
            <option value={1}>1 pt (Quick)</option>
            <option value={2}>2 pts (Standard)</option>
            <option value={3}>3 pts (Moderate)</option>
            <option value={4}>4 pts (Deep Clean)</option>
            <option value={5}>5 pts (Heavy)</option>
          </select>
          <select className="sh-input text-xs" value={newMode} onChange={(e) => setNewMode(e.target.value as ChoreDefinition['assignment_mode'])}>
            <option value="round_robin">Strict Round-Robin</option>
            <option value="effort_normalized_least_done">Effort-Normalized Least Done</option>
            <option value="claimable_pool">Claimable Pool</option>
          </select>
          <button type="submit" disabled={busy} className="sh-btn-primary px-3 py-1.5 text-xs">Save Chore</button>
        </form>
      )}

      {/* Occurrences */}
      <div className="sh-card p-4 space-y-2.5">
        <h2 className="text-sm font-semibold">Active & Recent Turns ({occurrences.length})</h2>
        {occurrences.length === 0 ? (
          <p className="text-xs" style={{ color: 'var(--sh-text-muted)' }}>No chore occurrences assigned.</p>
        ) : (
          occurrences.map((occ) => (
            <div key={occ.id} className="rounded p-3 flex flex-col sm:flex-row sm:items-center justify-between gap-2" style={{ backgroundColor: 'var(--sh-surface-muted)' }}>
              <div>
                <div className="font-semibold text-sm">{occ.chore_name}</div>
                <div className="text-xs" style={{ color: 'var(--sh-text-muted)' }}>
                  Assigned: {residentName(occ.assigned_resident_id)} · {occ.effort_points_snapshot} pt · Due {formatShortDate(occ.due_at)} · {occ.status}
                </div>
              </div>
              <div className="flex flex-wrap items-center gap-1.5">
                {occ.status !== 'COMPLETED' && occ.status !== 'SKIPPED_AWAY' ? (
                  <>
                    <button type="button" disabled={busy} onClick={() => completeOccurrence(occ.id)} className="sh-btn-primary px-2.5 py-1 text-xs inline-flex items-center gap-1">
                      <Check className="h-3.5 w-3.5" /> Done
                    </button>
                    {!isGuest && occ.status === 'SWAP_REQUESTED' ? (
                      <>
                        <button type="button" disabled={busy} onClick={() => swapOccurrence(occ.id, 'accept')} className="sh-btn-primary px-2.5 py-1 text-xs inline-flex items-center gap-1">
                          <ArrowLeftRight className="h-3.5 w-3.5" /> Accept Swap
                        </button>
                        <button type="button" disabled={busy} onClick={() => swapOccurrence(occ.id, 'decline')} className="sh-btn-secondary px-2.5 py-1 text-xs inline-flex items-center gap-1">
                          <X className="h-3.5 w-3.5" /> Decline Swap
                        </button>
                      </>
                    ) : !isGuest ? (
                      <>
                        <button type="button" disabled={busy} onClick={() => swapOccurrence(occ.id, 'request')} className="sh-btn-secondary px-2.5 py-1 text-xs inline-flex items-center gap-1">
                          <ArrowLeftRight className="h-3.5 w-3.5" /> Swap
                        </button>
                        <button type="button" disabled={busy} onClick={() => skipOccurrence(occ.id, 'snooze_1d')} className="sh-btn-secondary px-2.5 py-1 text-xs inline-flex items-center gap-1">
                          <Clock className="h-3.5 w-3.5" /> Snooze 1d
                        </button>
                      </>
                    ) : null}
                  </>
                ) : !isGuest ? (
                  <button type="button" onClick={() => sendThanks(occ.id)} className="sh-btn-secondary px-2.5 py-1 text-xs inline-flex items-center gap-1">
                    <Heart className="h-3.5 w-3.5" /> Thanks ({occ.acknowledgements?.length ?? 0})
                  </button>
                ) : null}
              </div>
            </div>
          ))
        )}
      </div>

      {/* Quarterly Fairness Balance (Neutral horizontal bars — zero ranks/penalties) */}
      {fairness.length > 0 && (
        <div className="sh-card p-4 space-y-3">
          <div>
            <h2 className="text-sm font-semibold">Quarterly Fairness Balance (Effort-Normalized)</h2>
            <p className="text-xs" style={{ color: 'var(--sh-text-muted)' }}>
              Adjusted for active non-away days so holidays never create catch-up debt.
            </p>
          </div>
          <div className="space-y-2">
            {fairness.map((row) => (
              <div key={row.resident_id} className="space-y-1">
                <div className="flex justify-between text-xs">
                  <span className="font-medium">{row.display_name}</span>
                  <span className="font-mono">{row.share_pct}% ({row.completed_points} pts / {row.active_days}d)</span>
                </div>
                <div className="h-2 rounded-full overflow-hidden" style={{ backgroundColor: 'var(--sh-surface-muted)' }}>
                  <div className="h-full rounded-full" style={{ width: `${Math.min(100, row.share_pct)}%`, backgroundColor: 'var(--sh-accent)' }} />
                </div>
              </div>
            ))}
          </div>
        </div>
      )}

      {/* Chore Definitions */}
      {!isGuest && (
        <div className="sh-card p-4 space-y-2">
          <h2 className="text-sm font-semibold">Configured Household Chores ({definitions.length})</h2>
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
            {definitions.map((d) => (
              <div key={d.id} className="p-2.5 rounded text-xs flex justify-between" style={{ backgroundColor: 'var(--sh-surface-muted)' }}>
                <div>
                  <div className="font-semibold">{d.name}</div>
                  <div style={{ color: 'var(--sh-text-muted)' }}>{d.assignment_mode} · {d.effort_points} pts</div>
                </div>
                {d.nfc_tag_id && <span className="font-mono text-[11px]">NFC: {d.nfc_tag_id}</span>}
              </div>
            ))}
          </div>
        </div>
      )}
    </div>
  );
}

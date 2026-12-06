import { useCallback, useEffect, useState } from 'react';
import {
  Calendar,
  Download,
  Eye,
  FileCheck,
  History,
  MessageSquare,
  Plus,
  ShieldCheck,
  Utensils,
  Wrench,
} from 'lucide-react';
import { apiFetch, apiFetchBlob } from '../lib/ingress';
import { formatShortDate } from '../lib/format';
import type {
  Announcement,
  AuditEvent,
  AuditVerifyResponse,
  AuthMeResponse,
  CalendarEvent,
  HouseRulesDocument,
  HouseSettings,
  HouseholdAsset,
  MaintenanceTicket,
  MealPlan,
  Poll,
  ResidentPrivacySettings,
  SensorTransparencyResponse,
} from '../lib/types';
import { ErrorBanner } from '../components/ErrorBanner';

interface HouseHubPageProps {
  me: AuthMeResponse;
  house: HouseSettings | null;
}

type HubTab = 'calendar' | 'polls' | 'maintenance' | 'info' | 'privacy' | 'audit';

export function HouseHubPage({ me, house }: HouseHubPageProps) {
  const isGuest = me.role === 'guest';
  const [tab, setTab] = useState<HubTab>('calendar');
  const [events, setEvents] = useState<CalendarEvent[]>([]);
  const [meals, setMeals] = useState<MealPlan[]>([]);
  const [icsFeedUrl, setIcsFeedUrl] = useState<string | null>(null);
  const [announcements, setAnnouncements] = useState<Announcement[]>([]);
  const [polls, setPolls] = useState<Poll[]>([]);
  const [tickets, setTickets] = useState<MaintenanceTicket[]>([]);
  const [assets, setAssets] = useState<HouseholdAsset[]>([]);
  const [rules, setRules] = useState<HouseRulesDocument | null>(null);
  const [rulesHistory, setRulesHistory] = useState<Array<{ version: number; title: string; published_at?: string }>>([]);
  const [showRulesHistory, setShowRulesHistory] = useState(false);
  const [ticketNotes, setTicketNotes] = useState<Record<string, string>>({});
  const [assetServiceNote, setAssetServiceNote] = useState<Record<string, string>>({});
  const [sensors, setSensors] = useState<SensorTransparencyResponse | null>(null);
  const [myPrivacy, setMyPrivacy] = useState<ResidentPrivacySettings | null>(null);
  const [auditEvents, setAuditEvents] = useState<AuditEvent[]>([]);
  const [auditVerify, setAuditVerify] = useState<AuditVerifyResponse | null>(null);
  const [error, setError] = useState<string | null>(null);

  // Quick creation forms
  const [evTitle, setEvTitle] = useState('');
  const [evDate, setEvDate] = useState(new Date().toISOString().slice(0, 10));
  const [ticketTitle, setTicketTitle] = useState('');
  const [ticketLoc, setTicketLoc] = useState('');
  const [noticeTitle, setNoticeTitle] = useState('');
  const [noticeBody, setNoticeBody] = useState('');

  const loadTab = useCallback(async () => {
    setError(null);
    try {
      if (tab === 'calendar') {
        const cal = await apiFetch<CalendarEvent[]>('/api/v1/calendar/events');
        setEvents(cal);
        if (!isGuest) {
          const m = await apiFetch<MealPlan[]>('/api/v1/meals');
          setMeals(m);
        }
      } else if (tab === 'polls') {
        const ann = await apiFetch<Announcement[]>('/api/v1/announcements');
        setAnnouncements(ann);
        if (!isGuest) {
          const p = await apiFetch<Poll[]>('/api/v1/polls');
          setPolls(p);
        }
      } else if (tab === 'maintenance' && !isGuest) {
        const t = await apiFetch<MaintenanceTicket[]>('/api/v1/maintenance');
        setTickets(t);
      } else if (tab === 'info') {
        const r = await apiFetch<HouseRulesDocument>('/api/v1/house-rules');
        setRules(r);
        if (!isGuest) {
          const a = await apiFetch<HouseholdAsset[]>('/api/v1/assets');
          setAssets(a);
        }
      } else if (tab === 'privacy' && !isGuest) {
        const [s, p] = await Promise.all([
          apiFetch<SensorTransparencyResponse>('/api/v1/privacy/sensors'),
          apiFetch<ResidentPrivacySettings>('/api/v1/privacy/me'),
        ]);
        setSensors(s);
        setMyPrivacy(p);
      } else if (tab === 'audit' && !isGuest) {
        const [ev, ver] = await Promise.all([
          apiFetch<{ total: number; items: AuditEvent[] }>('/api/v1/audit/events?limit=50'),
          apiFetch<AuditVerifyResponse>('/api/v1/audit/verify'),
        ]);
        setAuditEvents(ev.items);
        setAuditVerify(ver);
      }
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to load House Hub data.');
    }
  }, [tab, isGuest]);

  useEffect(() => {
    loadTab();
  }, [loadTab]);

  const createCalendarEvent = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!evTitle.trim()) return;
    setError(null);
    try {
      await apiFetch('/api/v1/calendar/events', {
        method: 'POST',
        body: {
          title: evTitle.trim(),
          event_type: 'gathering',
          starts_at: `${evDate}T18:00:00Z`,
          ends_at: `${evDate}T21:00:00Z`,
        },
      });
      setEvTitle('');
      await loadTab();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to create calendar event.');
    }
  };

  const mintIcsSubscription = async () => {
    setError(null);
    try {
      const res = await apiFetch<{ feed_url: string }>('/api/v1/calendar/subscriptions', {
        method: 'POST',
        body: { include_bills: true, include_chores: true, include_meals: true },
      });
      setIcsFeedUrl(res.feed_url);
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to generate .ics feed.');
    }
  };

  const createTicket = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!ticketTitle.trim() || !ticketLoc.trim()) return;
    setError(null);
    try {
      await apiFetch('/api/v1/maintenance', {
        method: 'POST',
        body: {
          title: ticketTitle.trim(),
          description: ticketTitle.trim(),
          category: 'other',
          location: ticketLoc.trim(),
          severity: 'normal',
        },
      });
      setTicketTitle('');
      setTicketLoc('');
      await loadTab();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to report maintenance ticket.');
    }
  };

  const downloadLandlordPacket = async (ticketId: string) => {
    setError(null);
    try {
      const { blob } = await apiFetchBlob(`/api/v1/maintenance/${encodeURIComponent(ticketId)}/landlord-packet`);
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = `landlord-packet-${ticketId}.pdf`;
      a.click();
      URL.revokeObjectURL(url);
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to download landlord packet.');
    }
  };

  const toggleMyPresenceOptIn = async () => {
    if (!myPrivacy) return;
    setError(null);
    try {
      const updated = await apiFetch<ResidentPrivacySettings>('/api/v1/privacy/me', {
        method: 'PATCH',
        body: { presence_away_opt_in: !myPrivacy.presence_away_opt_in },
      });
      setMyPrivacy(updated);
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to update presence opt-in.');
    }
  };

  const toggleMySubmeterOptIn = async () => {
    if (!myPrivacy) return;
    setError(null);
    try {
      const updated = await apiFetch<ResidentPrivacySettings>('/api/v1/privacy/me', {
        method: 'PATCH',
        body: { submeter_attribution_opt_in: !myPrivacy.submeter_attribution_opt_in },
      });
      setMyPrivacy(updated);
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to update sub-meter opt-in.');
    }
  };

  const tabs: Array<{ id: HubTab; label: string; icon: typeof Calendar; show: boolean }> = [
    { id: 'calendar', label: 'Calendar & Meals', icon: Calendar, show: true },
    { id: 'polls', label: 'Notices & Polls', icon: MessageSquare, show: true },
    { id: 'maintenance', label: 'Maintenance', icon: Wrench, show: !isGuest },
    { id: 'info', label: 'Info, Assets & Rules', icon: FileCheck, show: true },
    { id: 'privacy', label: 'Privacy & Sensors', icon: Eye, show: !isGuest },
    { id: 'audit', label: 'Audit Log', icon: History, show: !isGuest },
  ];

  return (
    <div className="space-y-4">
      <ErrorBanner message={error} />

      <div>
        <h1 className="text-2xl font-bold">House Hub & Governance</h1>
        <p className="text-xs" style={{ color: 'var(--sh-text-muted)' }}>
          Shared calendar · Anonymous/named polls · Maintenance packets · Symmetric sensor & audit transparency
        </p>
      </div>

      <div className="flex flex-wrap gap-2 border-b pb-2" style={{ borderColor: 'var(--sh-border)' }}>
        {tabs
          .filter((t) => t.show)
          .map((t) => {
            const Icon = t.icon;
            return (
              <button
                key={t.id}
                type="button"
                onClick={() => setTab(t.id)}
                className={`${tab === t.id ? 'sh-btn-primary' : 'sh-btn-secondary'} px-3 py-1.5 text-xs inline-flex items-center gap-1.5`}
              >
                <Icon className="h-3.5 w-3.5" />
                {t.label}
              </button>
            );
          })}
      </div>

      {tab === 'calendar' && (
        <div className="space-y-4">
          {!isGuest && (
            <div className="sh-card p-4 space-y-3">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <h2 className="text-sm font-semibold">Shared Calendar & Tokenized .ics Feed</h2>
                <button type="button" onClick={mintIcsSubscription} className="sh-btn-secondary px-3 py-1 text-xs">
                  Generate .ics Calendar Feed URL
                </button>
              </div>
              {icsFeedUrl && (
                <div className="text-xs font-mono p-2 rounded break-all" style={{ backgroundColor: 'var(--sh-surface-muted)' }}>
                  {icsFeedUrl}
                </div>
              )}
              <form onSubmit={createCalendarEvent} className="flex flex-wrap gap-2">
                <input className="sh-input text-xs flex-1" placeholder="Event title (e.g. Friends over for dinner)" value={evTitle} onChange={(e) => setEvTitle(e.target.value)} />
                <input type="date" className="sh-input text-xs w-36 font-mono" value={evDate} onChange={(e) => setEvDate(e.target.value)} />
                <button type="submit" className="sh-btn-primary px-3 py-1.5 text-xs inline-flex items-center gap-1">
                  <Plus className="h-3.5 w-3.5" /> Add Event
                </button>
              </form>
            </div>
          )}

          <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
            <div className="sh-card p-4 space-y-2">
              <h3 className="text-sm font-semibold">Upcoming Events ({events.length})</h3>
              {events.map((ev) => (
                <div key={ev.id} className="p-2 rounded text-xs flex items-center justify-between gap-2" style={{ backgroundColor: 'var(--sh-surface-muted)' }}>
                  <div>
                    <div className="font-semibold">{ev.title}</div>
                    <div style={{ color: 'var(--sh-text-muted)' }}>
                      {formatShortDate(ev.starts_at)} · {ev.event_type}
                    </div>
                  </div>
                  {!isGuest && (
                    <button
                      type="button"
                      onClick={async () => {
                        setError(null);
                        try {
                          await apiFetch(`/api/v1/calendar/events/${encodeURIComponent(ev.id)}`, { method: 'DELETE' });
                          await loadTab();
                        } catch (err: unknown) {
                          setError(err instanceof Error ? err.message : 'Failed to delete event.');
                        }
                      }}
                      className="sh-btn-secondary px-2 py-1 text-[11px]"
                    >
                      Delete
                    </button>
                  )}
                </div>
              ))}
            </div>

            {!isGuest && (
              <div className="sh-card p-4 space-y-2">
                <h3 className="text-sm font-semibold flex items-center gap-1.5">
                  <Utensils className="h-4 w-4" /> Opt-In Meal Plans ({meals.length})
                </h3>
                {meals.map((m) => (
                  <div key={m.id} className="p-2 rounded flex items-center justify-between gap-2 text-xs" style={{ backgroundColor: 'var(--sh-surface-muted)' }}>
                    <div>
                      <div className="font-semibold">{m.title} ({m.meal_slot})</div>
                      <div style={{ color: 'var(--sh-text-muted)' }}>{formatShortDate(m.meal_date)} · {m.ingredients.length} ingredients</div>
                    </div>
                    <button
                      type="button"
                      onClick={async () => {
                        setError(null);
                        try {
                          await apiFetch(`/api/v1/meals/${encodeURIComponent(m.id)}/push-ingredients`, { method: 'POST' });
                        } catch (err: unknown) {
                          setError(err instanceof Error ? err.message : 'Failed to push meal ingredients.');
                        }
                      }}
                      className="sh-btn-secondary px-2 py-1 text-xs"
                    >
                      + Supplies
                    </button>
                  </div>
                ))}
              </div>
            )}
          </div>
        </div>
      )}

      {tab === 'polls' && (
        <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
          <div className="sh-card p-4 space-y-3">
            <h2 className="text-sm font-semibold">Noticeboard ({announcements.length})</h2>
            {!isGuest && (
              <form
                onSubmit={async (e) => {
                  e.preventDefault();
                  if (!noticeTitle.trim()) return;
                  setError(null);
                  try {
                    await apiFetch('/api/v1/announcements', {
                      method: 'POST',
                      body: { title: noticeTitle.trim(), body_markdown: noticeBody.trim() || noticeTitle.trim(), is_pinned: true, show_on_kiosk: true },
                    });
                    setNoticeTitle('');
                    setNoticeBody('');
                    await loadTab();
                  } catch (err: unknown) {
                    setError(err instanceof Error ? err.message : 'Failed to post announcement.');
                  }
                }}
                className="space-y-2"
              >
                <input className="sh-input text-xs" placeholder="Notice headline (also shown on Kiosk)" value={noticeTitle} onChange={(e) => setNoticeTitle(e.target.value)} />
                <div className="flex gap-2">
                  <input className="sh-input text-xs flex-1" placeholder="Details..." value={noticeBody} onChange={(e) => setNoticeBody(e.target.value)} />
                  <button type="submit" className="sh-btn-primary px-3 py-1.5 text-xs">Post Notice</button>
                </div>
              </form>
            )}
            {announcements.map((a) => (
              <div key={a.id} className="p-2.5 rounded text-xs flex items-start justify-between gap-2" style={{ backgroundColor: 'var(--sh-surface-muted)' }}>
                <div>
                  <div className="font-semibold">{a.title}</div>
                  <div className="mt-0.5">{a.body_markdown}</div>
                </div>
                {me.role === 'admin' && (
                  <button
                    type="button"
                    onClick={async () => {
                      setError(null);
                      try {
                        await apiFetch(`/api/v1/announcements/${encodeURIComponent(a.id)}`, { method: 'DELETE' });
                        await loadTab();
                      } catch (err: unknown) {
                        setError(err instanceof Error ? err.message : 'Failed to delete notice.');
                      }
                    }}
                    className="sh-btn-secondary px-2 py-1 text-[11px] shrink-0"
                  >
                    Delete
                  </button>
                )}
              </div>
            ))}
          </div>

          {!isGuest && (
            <div className="sh-card p-4 space-y-3">
              <h2 className="text-sm font-semibold">Household Polls ({polls.length})</h2>
              {polls.map((poll) => (
                <div key={poll.id} className="p-3 rounded space-y-2 border" style={{ borderColor: 'var(--sh-border)' }}>
                  <div className="flex justify-between items-center text-sm font-semibold gap-2">
                    <span>{poll.title}</span>
                    <div className="flex items-center gap-2">
                      <span className="text-[11px] font-mono">{poll.ballot_type} · {poll.status}</span>
                      {me.role === 'admin' && poll.status === 'OPEN' && (
                        <button
                          type="button"
                          onClick={async () => {
                            setError(null);
                            try {
                              await apiFetch(`/api/v1/polls/${encodeURIComponent(poll.id)}/close`, { method: 'POST' });
                              await loadTab();
                            } catch (err: unknown) {
                              setError(err instanceof Error ? err.message : 'Failed to close poll.');
                            }
                          }}
                          className="sh-btn-secondary px-2 py-0.5 text-[11px]"
                        >
                          Close Poll
                        </button>
                      )}
                    </div>
                  </div>
                  <div className="space-y-1">
                    {poll.options.map((opt) => (
                      <button
                        key={opt.option_id}
                        type="button"
                        disabled={poll.status !== 'OPEN'}
                        onClick={async () => {
                          setError(null);
                          try {
                            await apiFetch(`/api/v1/polls/${encodeURIComponent(poll.id)}/vote`, {
                              method: 'POST',
                              body: { option_id: opt.option_id },
                            });
                            await loadTab();
                          } catch (err: unknown) {
                            setError(err instanceof Error ? err.message : 'Failed to submit vote.');
                          }
                        }}
                        className="w-full text-left p-2 rounded text-xs flex justify-between"
                        style={{ backgroundColor: 'var(--sh-surface-muted)' }}
                      >
                        <span>{opt.label}</span>
                        <span className="font-mono">{opt.vote_count} votes</span>
                      </button>
                    ))}
                  </div>
                </div>
              ))}
            </div>
          )}
        </div>
      )}

      {tab === 'maintenance' && !isGuest && (
        <div className="sh-card p-4 space-y-3">
          <h2 className="text-sm font-semibold">Maintenance Tracker & Zero-Login Landlord Packets</h2>
          <form onSubmit={createTicket} className="grid grid-cols-1 sm:grid-cols-3 gap-2">
            <input className="sh-input text-xs" placeholder="Issue summary (e.g. Leaking kitchen tap)" value={ticketTitle} onChange={(e) => setTicketTitle(e.target.value)} required />
            <input className="sh-input text-xs" placeholder="Location (e.g. Kitchen)" value={ticketLoc} onChange={(e) => setTicketLoc(e.target.value)} required />
            <button type="submit" className="sh-btn-primary px-3 py-1.5 text-xs">Report Issue</button>
          </form>
          <div className="space-y-2">
            {tickets.map((t) => (
              <div key={t.id} className="p-3 rounded space-y-2 text-xs" style={{ backgroundColor: 'var(--sh-surface-muted)' }}>
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div>
                    <div className="font-semibold text-sm">{t.title}</div>
                    <div style={{ color: 'var(--sh-text-muted)' }}>
                      {t.location} · {t.severity} · {t.status}
                    </div>
                  </div>
                  {me.role === 'admin' && (
                    <button
                      type="button"
                      onClick={() => downloadLandlordPacket(t.id)}
                      className="sh-btn-secondary px-2.5 py-1 text-xs inline-flex items-center gap-1"
                    >
                      <Download className="h-3.5 w-3.5" /> Landlord Escalation PDF
                    </button>
                  )}
                </div>
                <div className="flex gap-2">
                  <input
                    className="sh-input text-xs flex-1"
                    placeholder="Add timeline note..."
                    value={ticketNotes[t.id] ?? ''}
                    onChange={(e) => setTicketNotes((prev) => ({ ...prev, [t.id]: e.target.value }))}
                  />
                  <button
                    type="button"
                    onClick={async () => {
                      const note = (ticketNotes[t.id] ?? '').trim();
                      if (!note) return;
                      setError(null);
                      try {
                        await apiFetch(`/api/v1/maintenance/${encodeURIComponent(t.id)}/entries`, {
                          method: 'POST',
                          body: { body: note, entry_type: 'note' },
                        });
                        setTicketNotes((prev) => ({ ...prev, [t.id]: '' }));
                        await loadTab();
                      } catch (err: unknown) {
                        setError(err instanceof Error ? err.message : 'Failed to add maintenance note.');
                      }
                    }}
                    className="sh-btn-secondary px-2.5 py-1 text-xs"
                  >
                    Add Note
                  </button>
                </div>
              </div>
            ))}
          </div>
        </div>
      )}

      {tab === 'info' && (
        <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
          <div className="sh-card p-4 space-y-3">
            <h2 className="text-sm font-semibold">House Info & Living Rules</h2>
            <div className="text-xs p-2.5 rounded" style={{ backgroundColor: 'var(--sh-surface-muted)' }}>
              <div><strong>Wi-Fi SSID:</strong> {house?.wifi_ssid || 'Not configured'}</div>
              <div><strong>PayID:</strong> {house?.house_payid_value || 'Not configured'}</div>
            </div>
            {rules && (
              <div className="space-y-2">
                <div className="text-xs font-semibold">{rules.title} (v{rules.version})</div>
                <pre className="text-xs whitespace-pre-wrap p-2.5 rounded" style={{ backgroundColor: 'var(--sh-surface-muted)' }}>
                  {rules.body_markdown}
                </pre>
                <div className="flex flex-wrap gap-2">
                  <button
                    type="button"
                    onClick={async () => {
                      setError(null);
                      try {
                        await apiFetch('/api/v1/house-rules/acknowledge', { method: 'POST' });
                        await loadTab();
                      } catch (err: unknown) {
                        setError(err instanceof Error ? err.message : 'Failed to acknowledge rules.');
                      }
                    }}
                    className="sh-btn-primary px-3 py-1.5 text-xs"
                  >
                    Acknowledge Rules ({rules.acknowledgements.length} signed)
                  </button>
                  <button
                    type="button"
                    onClick={async () => {
                      if (showRulesHistory) {
                        setShowRulesHistory(false);
                        return;
                      }
                      setError(null);
                      try {
                        const hist = await apiFetch<typeof rulesHistory>('/api/v1/house-rules/history');
                        setRulesHistory(hist);
                        setShowRulesHistory(true);
                      } catch (err: unknown) {
                        setError(err instanceof Error ? err.message : 'Failed to load rules history.');
                      }
                    }}
                    className="sh-btn-secondary px-3 py-1.5 text-xs"
                  >
                    {showRulesHistory ? 'Hide History' : 'Version History'}
                  </button>
                </div>
                {showRulesHistory && rulesHistory.length > 0 && (
                  <div className="space-y-1 pt-1">
                    {rulesHistory.map((h) => (
                      <div key={h.version} className="text-[11px] font-mono p-1.5 rounded" style={{ backgroundColor: 'var(--sh-surface-muted)' }}>
                        v{h.version}: {h.title}
                      </div>
                    ))}
                  </div>
                )}
              </div>
            )}
          </div>

          {!isGuest && (
            <div className="sh-card p-4 space-y-2">
              <h2 className="text-sm font-semibold">Asset & Warranty Vault ({assets.length})</h2>
              {assets.map((a) => (
                <div key={a.id} className="p-2.5 rounded text-xs space-y-1.5" style={{ backgroundColor: 'var(--sh-surface-muted)' }}>
                  <div className="flex items-center justify-between gap-2">
                    <div>
                      <div className="font-semibold">{a.name} ({a.ownership_scope})</div>
                      <div style={{ color: 'var(--sh-text-muted)' }}>
                        Borrowing: {a.borrowing_policy} · Location: {a.location || 'Common'}
                      </div>
                    </div>
                    {me.role === 'admin' && (
                      <button
                        type="button"
                        onClick={async () => {
                          setError(null);
                          try {
                            await apiFetch(`/api/v1/assets/${encodeURIComponent(a.id)}`, { method: 'DELETE' });
                            await loadTab();
                          } catch (err: unknown) {
                            setError(err instanceof Error ? err.message : 'Failed to delete asset.');
                          }
                        }}
                        className="sh-btn-secondary px-2 py-1 text-[11px]"
                      >
                        Delete
                      </button>
                    )}
                  </div>
                  <div className="flex gap-1.5">
                    <input
                      className="sh-input text-xs flex-1"
                      placeholder="Log service / warranty note..."
                      value={assetServiceNote[a.id] ?? ''}
                      onChange={(e) => setAssetServiceNote((prev) => ({ ...prev, [a.id]: e.target.value }))}
                    />
                    <button
                      type="button"
                      onClick={async () => {
                        const summary = (assetServiceNote[a.id] ?? '').trim();
                        if (!summary) return;
                        setError(null);
                        try {
                          await apiFetch(`/api/v1/assets/${encodeURIComponent(a.id)}/service-logs`, {
                            method: 'POST',
                            body: {
                              service_date: new Date().toISOString().slice(0, 10),
                              summary,
                            },
                          });
                          setAssetServiceNote((prev) => ({ ...prev, [a.id]: '' }));
                        } catch (err: unknown) {
                          setError(err instanceof Error ? err.message : 'Failed to add service log.');
                        }
                      }}
                      className="sh-btn-secondary px-2 py-1 text-[11px]"
                    >
                      Log Service
                    </button>
                  </div>
                </div>
              ))}
            </div>
          )}
        </div>
      )}

      {tab === 'privacy' && !isGuest && (
        <div className="space-y-4">
          <div className="sh-card p-4 space-y-3">
            <h2 className="text-sm font-semibold flex items-center gap-2">
              <ShieldCheck className="h-4 w-4" style={{ color: 'var(--sh-accent)' }} />
              My Opt-In Privacy Controls (Self-Only · Off by Default)
            </h2>
            <p className="text-xs" style={{ color: 'var(--sh-text-muted)' }}>
              Even household admins cannot enable presence or sub-meter attribution for you. Only coarse HOME/AWAY states are ever read.
            </p>
            {myPrivacy && (
              <div className="flex flex-wrap gap-3">
                <button type="button" onClick={toggleMyPresenceOptIn} className={myPrivacy.presence_away_opt_in ? 'sh-btn-primary px-3 py-2 text-xs' : 'sh-btn-secondary px-3 py-2 text-xs'}>
                  Presence Away Prompt: {myPrivacy.presence_away_opt_in ? 'OPTED IN' : 'OFF'}
                </button>
                <button type="button" onClick={toggleMySubmeterOptIn} className={myPrivacy.submeter_attribution_opt_in ? 'sh-btn-primary px-3 py-2 text-xs' : 'sh-btn-secondary px-3 py-2 text-xs'}>
                  Sub-meter kWh Attribution: {myPrivacy.submeter_attribution_opt_in ? 'OPTED IN' : 'OFF'}
                </button>
              </div>
            )}
          </div>

          <div className="sh-card p-4 space-y-2">
            <h2 className="text-sm font-semibold">Sensor-Binding Transparency Ledger (Symmetric Visibility)</h2>
            {!sensors || sensors.bindings.length === 0 ? (
              <p className="text-xs" style={{ color: 'var(--sh-text-muted)' }}>Zero Home Assistant sensors currently bound to ShareHouse.</p>
            ) : (
              sensors.bindings.map((b) => (
                <div key={b.entity_id} className="p-2 rounded text-xs font-mono" style={{ backgroundColor: 'var(--sh-surface-muted)' }}>
                  {b.entity_id} · {b.purpose} · Retention: {b.retention_policy}
                </div>
              ))
            )}
          </div>
        </div>
      )}

      {tab === 'audit' && !isGuest && (
        <div className="sh-card p-4 space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h2 className="text-sm font-semibold">Immutable HMAC-SHA256 Audit Log</h2>
            {auditVerify && (
              <span
                className="text-xs font-mono px-2.5 py-1 rounded font-semibold"
                style={{
                  backgroundColor: auditVerify.valid ? 'var(--sh-success-soft)' : 'var(--sh-danger-soft)',
                  color: auditVerify.valid ? 'var(--sh-success)' : 'var(--sh-danger)',
                }}
              >
                Chain {auditVerify.valid ? 'VERIFIED' : 'BROKEN'} · {auditVerify.checked_rows} rows · Head {auditVerify.head_hash.slice(0, 12)}…
              </span>
            )}
          </div>
          <div className="space-y-1.5 max-h-96 overflow-y-auto">
            {auditEvents.map((ev) => (
              <div key={ev.id} className="p-2 rounded text-xs font-mono" style={{ backgroundColor: 'var(--sh-surface-muted)' }}>
                <div className="flex justify-between gap-2">
                  <span className="font-semibold">{ev.action}</span>
                  <span>{ev.timestamp_utc}</span>
                </div>
                <div style={{ color: 'var(--sh-text-muted)' }}>
                  Actor: {ev.actor_display_name} ({ev.auth_channel}) · {ev.entity_type}:{ev.entity_id}
                </div>
              </div>
            ))}
          </div>
        </div>
      )}
    </div>
  );
}

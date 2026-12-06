import { useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { ArrowLeft, ArrowRight, CheckCircle2, ShieldCheck } from 'lucide-react';
import { apiFetch } from '../lib/ingress';
import type { VacancyPolicy } from '../lib/types';
import { ErrorBanner } from '../components/ErrorBanner';
import { GmailOAuthConnectPanel } from '../components/GmailOAuthConnectPanel';

interface OnboardingWizardPageProps {
  isBootstrap: boolean;
  onCompleted: () => void;
}

export function OnboardingWizardPage({ isBootstrap, onCompleted }: OnboardingWizardPageProps) {
  const navigate = useNavigate();
  const [step, setStep] = useState(1);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  // Step 1: House & Region
  const [houseName, setHouseName] = useState('42 Maple St ShareHouse');
  const [currency, setCurrency] = useState('AUD');
  const [timezone, setTimezone] = useState('Australia/Sydney');
  const [vacancyPolicy, setVacancyPolicy] = useState<VacancyPolicy>('absorb_by_active');

  // Step 2: First Room + Optional Housemate
  const [roomName, setRoomName] = useState('Main Bedroom');
  const [roomWeight, setRoomWeight] = useState('1000');
  const [mateName, setMateName] = useState('');
  const [mateEmail, setMateEmail] = useState('');

  // Step 3: Email & AU Bank notice
  const [emailMode, setEmailMode] = useState<'gmail_oauth' | 'imap'>('gmail_oauth');
  const [gmailAccountId, setGmailAccountId] = useState<string | null>(null);
  const [imapHost, setImapHost] = useState('imap.fastmail.com');
  const [imapEmail, setImapEmail] = useState('');
  const [imapPass, setImapPass] = useState('');
  const [upPat, setUpPat] = useState('');

  // Step 4: Chores & Supplies
  const [starterChore, setStarterChore] = useState('Put Recycling & Waste Bins Out');
  const [haTodoEntity, setHaTodoEntity] = useState('todo.shopping_list');

  // Step 5: Wi-Fi & PayID
  const [wifiSsid, setWifiSsid] = useState('');
  const [payidValue, setPayidValue] = useState('');

  const handleStep1Bootstrap = async () => {
    setBusy(true);
    setError(null);
    try {
      if (isBootstrap) {
        await apiFetch('/api/v1/auth/bootstrap', {
          method: 'POST',
          body: {
            house_name: houseName,
            default_currency: currency.toUpperCase(),
            timezone,
            vacancy_policy: vacancyPolicy,
          },
        });
      } else {
        await apiFetch('/api/v1/house', {
          method: 'PATCH',
          body: { house_name: houseName, vacancy_policy: vacancyPolicy },
        });
      }
      setStep(2);
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to initialize household.');
    } finally {
      setBusy(false);
    }
  };

  const handleStep2People = async () => {
    setBusy(true);
    setError(null);
    try {
      const room = await apiFetch<{ id: string }>('/api/v1/rooms', {
        method: 'POST',
        body: { name: roomName || 'Standard Room', weight_milli: Number(roomWeight) || 1000 },
      });
      if (mateName.trim()) {
        await apiFetch('/api/v1/residents', {
          method: 'POST',
          body: {
            display_name: mateName.trim(),
            full_name: mateName.trim(),
            email: mateEmail.trim() || null,
            role: 'member',
            room_id: room.id,
            move_in_date: new Date().toISOString().slice(0, 10),
          },
        });
      }
      setStep(3);
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to save room/resident.');
    } finally {
      setBusy(false);
    }
  };

  const handleStep3EmailBank = async () => {
    setBusy(true);
    setError(null);
    try {
      if (emailMode === 'imap' && imapEmail.trim() && imapPass.trim()) {
        const sec = await apiFetch<{ id: string }>('/api/v1/vault', {
          method: 'POST',
          body: {
            category: 'email_imap',
            label: `IMAP ${imapEmail.trim()}`,
            plaintext_value: imapPass,
          },
        });
        await apiFetch('/api/v1/email/accounts', {
          method: 'POST',
          body: {
            label: 'House Bills Mailbox',
            channel_type: 'imap_app_password',
            email_address: imapEmail.trim(),
            imap_host: imapHost.trim() || 'imap.fastmail.com',
            imap_port: 993,
            vault_secret_id: sec.id,
          },
        });
      }
      if (upPat.trim()) {
        const sec = await apiFetch<{ id: string }>('/api/v1/vault', {
          method: 'POST',
          body: {
            category: 'bank_up',
            label: 'Up Bank PAT',
            plaintext_value: upPat.trim(),
          },
        });
        await apiFetch('/api/v1/banking/connections', {
          method: 'POST',
          body: {
            source_adapter: 'up_api',
            institution_name: 'Up Bank',
            label: 'House Account',
            default_account_mode: 'MIXED_PERSONAL',
            vault_secret_id: sec.id,
          },
        });
      }
      setStep(4);
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to configure email/banking.');
    } finally {
      setBusy(false);
    }
  };

  const handleStep4Ops = async () => {
    setBusy(true);
    setError(null);
    try {
      if (starterChore.trim()) {
        await apiFetch('/api/v1/chores', {
          method: 'POST',
          body: {
            name: starterChore.trim(),
            effort_points: 1,
            assignment_mode: 'round_robin',
            recurrence_rrule: 'FREQ=WEEKLY;BYDAY=TU',
          },
        });
      }
      if (haTodoEntity.trim()) {
        await apiFetch('/api/v1/house', {
          method: 'PATCH',
          body: { ha_todo_entity_id: haTodoEntity.trim() },
        });
      }
      setStep(5);
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to configure chores/supplies.');
    } finally {
      setBusy(false);
    }
  };

  const handleStep5Finish = async () => {
    setBusy(true);
    setError(null);
    try {
      await apiFetch('/api/v1/house', {
        method: 'PATCH',
        body: {
          wifi_ssid: wifiSsid.trim() || null,
          house_payid_type: payidValue.trim() ? (payidValue.includes('@') ? 'email' : 'phone') : null,
          house_payid_value: payidValue.trim() || null,
        },
      });
      onCompleted();
      navigate('/');
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to finish setup.');
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="max-w-3xl mx-auto space-y-4 py-4">
      <ErrorBanner message={error} />
      <div className="sh-card p-6 space-y-5">
        <div className="flex flex-wrap items-center justify-between gap-2 border-b pb-3" style={{ borderColor: 'var(--sh-border)' }}>
          <div>
            <h1 className="text-xl font-bold">ShareHouse 5-Minute Setup Wizard</h1>
            <p className="text-xs" style={{ color: 'var(--sh-text-muted)' }}>
              Step {step} of 5 · Zero-YAML household onboarding
            </p>
          </div>
          <div className="flex gap-1.5">
            {[1, 2, 3, 4, 5].map((n) => (
              <span
                key={n}
                className="h-2.5 w-8 rounded-full"
                style={{
                  backgroundColor: n <= step ? 'var(--sh-accent)' : 'var(--sh-surface-muted)',
                }}
              />
            ))}
          </div>
        </div>

        {step === 1 && (
          <div className="space-y-4">
            <h2 className="font-semibold">Step 1: House & Region</h2>
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
              <div>
                <label className="text-xs font-medium block mb-1">House Name</label>
                <input className="sh-input" value={houseName} onChange={(e) => setHouseName(e.target.value)} />
              </div>
              <div>
                <label className="text-xs font-medium block mb-1">Default Currency (ISO 4217)</label>
                <input className="sh-input font-mono" maxLength={3} value={currency} onChange={(e) => setCurrency(e.target.value.toUpperCase())} />
              </div>
              <div>
                <label className="text-xs font-medium block mb-1">IANA Timezone</label>
                <input className="sh-input font-mono" value={timezone} onChange={(e) => setTimezone(e.target.value)} />
              </div>
              <div>
                <label className="text-xs font-medium block mb-1">Room Vacancy Policy</label>
                <select className="sh-input" value={vacancyPolicy} onChange={(e) => setVacancyPolicy(e.target.value as VacancyPolicy)}>
                  <option value="absorb_by_active">Absorb by active occupants</option>
                  <option value="charge_house_fund">Charge House Fund (3020)</option>
                  <option value="charge_landlord">Charge Landlord Receivable (1200)</option>
                </select>
              </div>
            </div>
            <div className="flex justify-end">
              <button type="button" disabled={busy} onClick={handleStep1Bootstrap} className="sh-btn-primary px-4 py-2 text-sm inline-flex items-center gap-1.5">
                {busy ? 'Saving...' : 'Save & Continue'}
                <ArrowRight className="h-4 w-4" />
              </button>
            </div>
          </div>
        )}

        {step === 2 && (
          <div className="space-y-4">
            <h2 className="font-semibold">Step 2: Rooms & Housemates (Low-Tech Friendly)</h2>
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
              <div>
                <label className="text-xs font-medium block mb-1">First Room Name</label>
                <input className="sh-input" value={roomName} onChange={(e) => setRoomName(e.target.value)} />
              </div>
              <div>
                <label className="text-xs font-medium block mb-1">Milli-Weight (1000 = 1.00×)</label>
                <input className="sh-input font-mono" type="number" min={1} value={roomWeight} onChange={(e) => setRoomWeight(e.target.value)} />
              </div>
              <div>
                <label className="text-xs font-medium block mb-1">Optional Housemate Display Name</label>
                <input className="sh-input" value={mateName} onChange={(e) => setMateName(e.target.value)} placeholder="Alex" />
              </div>
              <div>
                <label className="text-xs font-medium block mb-1">Housemate Email (for digests / :8098)</label>
                <input className="sh-input" type="email" value={mateEmail} onChange={(e) => setMateEmail(e.target.value)} placeholder="alex@example.com" />
              </div>
            </div>
            <div className="flex justify-between">
              <button type="button" onClick={() => setStep(1)} className="sh-btn-secondary px-3 py-2 text-sm inline-flex items-center gap-1">
                <ArrowLeft className="h-4 w-4" /> Back
              </button>
              <div className="flex gap-2">
                <button type="button" onClick={() => setStep(3)} className="sh-btn-secondary px-3 py-2 text-sm">Skip</button>
                <button type="button" disabled={busy} onClick={handleStep2People} className="sh-btn-primary px-4 py-2 text-sm inline-flex items-center gap-1.5">
                  Continue <ArrowRight className="h-4 w-4" />
                </button>
              </div>
            </div>
          </div>
        )}

        {step === 3 && (
          <div className="space-y-4">
            <h2 className="font-semibold">Step 3: Automated Bills & Australian Banking (Optional)</h2>
            <div className="flex flex-wrap gap-2">
              <button
                type="button"
                onClick={() => setEmailMode('gmail_oauth')}
                className={emailMode === 'gmail_oauth' ? 'sh-btn-primary px-3 py-1.5 text-xs' : 'sh-btn-secondary px-3 py-1.5 text-xs'}
              >
                Gmail (OAuth 2.0 — Recommended)
              </button>
              <button
                type="button"
                onClick={() => setEmailMode('imap')}
                className={emailMode === 'imap' ? 'sh-btn-primary px-3 py-1.5 text-xs' : 'sh-btn-secondary px-3 py-1.5 text-xs'}
              >
                Other IMAP (App Password)
              </button>
            </div>
            {emailMode === 'gmail_oauth' ? (
              <GmailOAuthConnectPanel
                existingAccountId={gmailAccountId}
                onAccountCreated={(id) => setGmailAccountId(id)}
                onError={(msg) => setError(msg)}
              />
            ) : (
              <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
                <div>
                  <label className="text-xs font-medium block mb-1">IMAP Host</label>
                  <input className="sh-input font-mono" value={imapHost} onChange={(e) => setImapHost(e.target.value)} placeholder="imap.fastmail.com" />
                </div>
                <div>
                  <label className="text-xs font-medium block mb-1">House Bills Email</label>
                  <input className="sh-input" type="email" value={imapEmail} onChange={(e) => setImapEmail(e.target.value)} placeholder="bills@house.tld" />
                </div>
                <div>
                  <label className="text-xs font-medium block mb-1">IMAP App Password (Vaulted)</label>
                  <input className="sh-input" type="password" value={imapPass} onChange={(e) => setImapPass(e.target.value)} />
                </div>
              </div>
            )}
            <div>
              <label className="text-xs font-medium block mb-1">Up Bank Personal Access Token (Optional)</label>
              <input className="sh-input font-mono" type="password" value={upPat} onChange={(e) => setUpPat(e.target.value)} placeholder="up:yeah:..." />
            </div>
            <div className="rounded p-3 text-xs space-y-1" style={{ backgroundColor: 'var(--sh-info-soft)', color: 'var(--sh-info)' }}>
              <div className="font-semibold flex items-center gap-1.5">
                <ShieldCheck className="h-4 w-4" />
                ASIC ePayments Code Clause 12.2 & Privacy Guardrail
              </div>
              <p>
                ShareHouse NEVER asks for your online banking password or uses screen scraping. Mixed personal accounts default strictly to <code className="font-mono">PRIVATE_QUARANTINE</code>.
              </p>
            </div>
            <div className="flex justify-between">
              <button type="button" onClick={() => setStep(2)} className="sh-btn-secondary px-3 py-2 text-sm inline-flex items-center gap-1">
                <ArrowLeft className="h-4 w-4" /> Back
              </button>
              <div className="flex gap-2">
                <button type="button" onClick={() => setStep(4)} className="sh-btn-secondary px-3 py-2 text-sm">Skip for Now</button>
                <button type="button" disabled={busy} onClick={handleStep3EmailBank} className="sh-btn-primary px-4 py-2 text-sm inline-flex items-center gap-1.5">
                  Save & Continue <ArrowRight className="h-4 w-4" />
                </button>
              </div>
            </div>
          </div>
        )}

        {step === 4 && (
          <div className="space-y-4">
            <h2 className="font-semibold">Step 4: Chores & Shared Supplies Sync</h2>
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
              <div>
                <label className="text-xs font-medium block mb-1">Starter Chore</label>
                <input className="sh-input" value={starterChore} onChange={(e) => setStarterChore(e.target.value)} />
              </div>
              <div>
                <label className="text-xs font-medium block mb-1">HA Shopping List Entity (todo.*)</label>
                <input className="sh-input font-mono" value={haTodoEntity} onChange={(e) => setHaTodoEntity(e.target.value)} />
              </div>
            </div>
            <div className="flex justify-between">
              <button type="button" onClick={() => setStep(3)} className="sh-btn-secondary px-3 py-2 text-sm inline-flex items-center gap-1">
                <ArrowLeft className="h-4 w-4" /> Back
              </button>
              <button type="button" disabled={busy} onClick={handleStep4Ops} className="sh-btn-primary px-4 py-2 text-sm inline-flex items-center gap-1.5">
                Continue <ArrowRight className="h-4 w-4" />
              </button>
            </div>
          </div>
        )}

        {step === 5 && (
          <div className="space-y-4">
            <h2 className="font-semibold">Step 5: House Info & PayID Destination</h2>
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
              <div>
                <label className="text-xs font-medium block mb-1">House Wi-Fi SSID (for Onboarding Pack & Kiosk)</label>
                <input className="sh-input" value={wifiSsid} onChange={(e) => setWifiSsid(e.target.value)} placeholder="MapleHouse5G" />
              </div>
              <div>
                <label className="text-xs font-medium block mb-1">House PayID (Email or Phone)</label>
                <input className="sh-input" value={payidValue} onChange={(e) => setPayidValue(e.target.value)} placeholder="house42@example.com" />
              </div>
            </div>
            <p className="text-xs" style={{ color: 'var(--sh-text-muted)' }}>
              All HA presence (`person.*`) and sub-meter opt-ins remain strictly OFF until toggled by each individual resident in House → Privacy & Sensors.
            </p>
            <div className="flex justify-between">
              <button type="button" onClick={() => setStep(4)} className="sh-btn-secondary px-3 py-2 text-sm inline-flex items-center gap-1">
                <ArrowLeft className="h-4 w-4" /> Back
              </button>
              <button type="button" disabled={busy} onClick={handleStep5Finish} className="sh-btn-primary px-4 py-2 text-sm inline-flex items-center gap-1.5">
                <CheckCircle2 className="h-4 w-4" />
                Complete Setup
              </button>
            </div>
          </div>
        )}
      </div>
    </div>
  );
}

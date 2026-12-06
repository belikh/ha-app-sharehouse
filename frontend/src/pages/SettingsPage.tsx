import { useCallback, useEffect, useState } from 'react';
import {
  Download,
  KeyRound,
  Lock,
  Mail,
  Palette,
  Plus,
  RefreshCw,
  Trash2,
  Unlock,
  UserPlus,
} from 'lucide-react';
import { apiFetch, apiFetchBlob } from '../lib/ingress';
import { useTheme, type ShareHouseTheme } from '../lib/theme';
import type {
  AuthMeResponse,
  EmailAccount,
  HouseSettings,
  Resident,
  SystemInfoResponse,
  VaultSecretMetadata,
  VendorProfile,
} from '../lib/types';
import { ErrorBanner } from '../components/ErrorBanner';
import { GmailOAuthConnectPanel } from '../components/GmailOAuthConnectPanel';

interface SettingsPageProps {
  me: AuthMeResponse;
  house: HouseSettings | null;
  onHouseUpdated: () => void;
}

export function SettingsPage({ me, house, onHouseUpdated }: SettingsPageProps) {
  const { theme, setTheme } = useTheme();
  const [sysInfo, setSysInfo] = useState<SystemInfoResponse | null>(null);
  const [vaultSecrets, setVaultSecrets] = useState<VaultSecretMetadata[]>([]);
  const [emailAccounts, setEmailAccounts] = useState<EmailAccount[]>([]);
  const [vendors, setVendors] = useState<VendorProfile[]>([]);
  const [residents, setResidents] = useState<Resident[]>([]);
  const [houseName, setHouseName] = useState(house?.house_name ?? '');
  const [payidVal, setPayidVal] = useState(house?.house_payid_value ?? '');
  const [retention, setRetention] = useState(house?.raw_artifact_retention ?? '90d');

  useEffect(() => {
    if (!house) return;
    setHouseName(house.house_name ?? '');
    setPayidVal(house.house_payid_value ?? '');
    setRetention(house.raw_artifact_retention ?? '90d');
  }, [house]);

  // Vault unlock + add secret
  const [unlockPass, setUnlockPass] = useState('');
  const [secCategory, setSecCategory] = useState('email_imap');
  const [secLabel, setSecLabel] = useState('');
  const [secPlain, setSecPlain] = useState('');

  // Invite creation
  const [inviteResId, setInviteResId] = useState('');
  const [inviteRole, setInviteRole] = useState<'member' | 'guest' | 'former_tenant'>('member');
  const [createdInvite, setCreatedInvite] = useState<{ claim_url: string; token: string } | null>(null);

  // Email account add / OAuth
  const [showAddEmail, setShowAddEmail] = useState(false);
  const [newEmailMode, setNewEmailMode] = useState<'gmail_oauth' | 'imap'>('gmail_oauth');
  const [newImapHost, setNewImapHost] = useState('imap.fastmail.com');
  const [newImapAddr, setNewImapAddr] = useState('');
  const [newImapPass, setNewImapPass] = useState('');
  const [reauthAccountId, setReauthAccountId] = useState<string | null>(null);
  const [deviceCodeInfo, setDeviceCodeInfo] = useState<{ accountId: string; user_code: string; verification_uri: string } | null>(null);

  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const loadSettings = useCallback(async () => {
    setError(null);
    try {
      const [infoRes, resList, emailRes, vendRes] = await Promise.all([
        apiFetch<SystemInfoResponse>('/api/v1/system/info'),
        apiFetch<Resident[]>('/api/v1/residents'),
        apiFetch<EmailAccount[]>('/api/v1/email/accounts'),
        apiFetch<VendorProfile[]>('/api/v1/vendors'),
      ]);
      setSysInfo(infoRes);
      setResidents(resList);
      setEmailAccounts(emailRes);
      setVendors(vendRes);
      if (resList.length > 0) {
        setInviteResId((prev) => prev || resList[0].id);
      }

      try {
        const v = await apiFetch<VaultSecretMetadata[]>('/api/v1/vault');
        setVaultSecrets(v);
      } catch {
        // Vault may be locked (423)
      }
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to load settings.');
    }
  }, []);

  useEffect(() => {
    loadSettings();
  }, [loadSettings]);

  const saveHouse = async (e: React.FormEvent) => {
    e.preventDefault();
    setBusy(true);
    try {
      await apiFetch('/api/v1/house', {
        method: 'PATCH',
        body: {
          house_name: houseName,
          house_payid_value: payidVal || null,
          house_payid_type: payidVal ? (payidVal.includes('@') ? 'email' : 'phone') : null,
          raw_artifact_retention: retention,
        },
      });
      setNotice('Household settings saved.');
      onHouseUpdated();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to update settings.');
    } finally {
      setBusy(false);
    }
  };

  const unlockVault = async (e: React.FormEvent) => {
    e.preventDefault();
    setBusy(true);
    try {
      await apiFetch('/api/v1/vault/unlock', {
        method: 'POST',
        body: { passphrase: unlockPass },
      });
      setUnlockPass('');
      setNotice('Encrypted vault unlocked in RAM.');
      await loadSettings();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Vault unlock failed.');
    } finally {
      setBusy(false);
    }
  };

  const addSecret = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!secLabel.trim() || !secPlain) return;
    setBusy(true);
    try {
      await apiFetch('/api/v1/vault', {
        method: 'POST',
        body: { category: secCategory, label: secLabel.trim(), plaintext_value: secPlain },
      });
      setSecLabel('');
      setSecPlain('');
      await loadSettings();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to store secret.');
    } finally {
      setBusy(false);
    }
  };

  const generateInvite = async () => {
    if (!inviteResId) return;
    setError(null);
    try {
      const res = await apiFetch<{ claim_url: string; token: string }>('/api/v1/auth/invites', {
        method: 'POST',
        body: { resident_id: inviteResId, role: inviteRole, invite_type: 'onboarding_invite', ttl_hours: 72 },
      });
      setCreatedInvite(res);
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to generate invite.');
    }
  };

  const downloadArchive = async () => {
    setError(null);
    try {
      const { blob } = await apiFetchBlob('/api/v1/system/export-archive');
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = 'sharehouse-archive.sharc';
      a.click();
      URL.revokeObjectURL(url);
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Archive export failed.');
    }
  };

  return (
    <div className="space-y-5">
      <ErrorBanner message={error} />
      {notice && (
        <div className="sh-card p-3 text-xs" style={{ backgroundColor: 'var(--sh-success-soft)', color: 'var(--sh-success)' }}>
          {notice}
        </div>
      )}

      <div>
        <h1 className="text-2xl font-bold">Settings, Vault & Invites</h1>
        <p className="text-xs" style={{ color: 'var(--sh-text-muted)' }}>
          {sysInfo ? `v${sysInfo.version} · Backup: ${sysInfo.backup_mode} · Portal :8098 ${sysInfo.external_portal_enabled ? 'Enabled' : 'Disabled'}` : 'Admin configuration'}
        </p>
      </div>

      {/* Theme Selector (Jupiter Design System Light / Dark) */}
      <div className="sh-card p-4 space-y-3">
        <div>
          <h2 className="text-sm font-semibold flex items-center gap-2">
            <Palette className="h-4 w-4" />
            Interface Theme (Per-Device Preference)
          </h2>
          <p className="text-xs" style={{ color: 'var(--sh-text-muted)' }}>
            Switch between Jupiter Light and Dark themes without resetting forms.
          </p>
        </div>
        <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
          {(
            [
              ['light', 'Light (Default)', 'Clean paper surfaces & Jupiter purple accent'],
              ['dark', 'Dark', 'Low-glare dark surfaces & accessible contrast'],
            ] as Array<[ShareHouseTheme, string, string]>
          ).map(([id, title, desc]) => (
            <button
              key={id}
              type="button"
              onClick={() => setTheme(id)}
              className={`p-3 rounded text-left border ${theme === id ? 'font-semibold' : ''}`}
              style={{
                borderColor: theme === id ? 'var(--sh-accent)' : 'var(--sh-border)',
                backgroundColor: theme === id ? 'var(--sh-accent-soft)' : 'var(--sh-surface-muted)',
              }}
            >
              <div className="text-sm">{title}</div>
              <div className="text-xs" style={{ color: 'var(--sh-text-muted)' }}>{desc}</div>
            </button>
          ))}
        </div>
      </div>

      {/* House Settings */}
      <form onSubmit={saveHouse} className="sh-card p-4 space-y-3">
        <h2 className="text-sm font-semibold">Household Policies</h2>
        <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
          <div>
            <label className="text-xs font-medium block mb-1">House Name</label>
            <input className="sh-input text-xs" value={houseName} onChange={(e) => setHouseName(e.target.value)} />
          </div>
          <div>
            <label className="text-xs font-medium block mb-1">House PayID</label>
            <input className="sh-input text-xs" value={payidVal} onChange={(e) => setPayidVal(e.target.value)} />
          </div>
          <div>
            <label className="text-xs font-medium block mb-1">Raw Attachment TTL</label>
            <select className="sh-input text-xs" value={retention} onChange={(e) => setRetention(e.target.value as '0d' | '90d' | '1y' | '7y')}>
              <option value="0d">0d (Parse & Delete)</option>
              <option value="90d">90d (Quarterly Default)</option>
              <option value="1y">1y (Annual)</option>
              <option value="7y">7y (Tax Archive)</option>
            </select>
          </div>
        </div>
        <button type="submit" disabled={busy} className="sh-btn-primary px-4 py-1.5 text-xs">
          Save Household Settings
        </button>
      </form>

      {/* Encrypted Secret Vault */}
      <div className="sh-card p-4 space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h2 className="text-sm font-semibold flex items-center gap-2">
            <Lock className="h-4 w-4" />
            Encrypted Secret Vault (/data/vault.db · Write-Only Masked)
          </h2>
          {sysInfo?.vault_locked && me.auth_channel === 'ingress' && (
            <form onSubmit={unlockVault} className="flex gap-2">
              <input
                type="password"
                className="sh-input text-xs w-44"
                placeholder="Key Mode 2 Passphrase"
                value={unlockPass}
                onChange={(e) => setUnlockPass(e.target.value)}
              />
              <button type="submit" className="sh-btn-primary px-3 py-1 text-xs inline-flex items-center gap-1">
                <Unlock className="h-3.5 w-3.5" /> Unlock
              </button>
            </form>
          )}
        </div>

        <form onSubmit={addSecret} className="grid grid-cols-1 sm:grid-cols-4 gap-2">
          <select className="sh-input text-xs" value={secCategory} onChange={(e) => setSecCategory(e.target.value)}>
            <option value="email_imap">email_imap</option>
            <option value="email_oauth">email_oauth</option>
            <option value="bank_up">bank_up</option>
            <option value="bank_cdr">bank_cdr</option>
            <option value="webhook_hmac">webhook_hmac</option>
            <option value="llm_api">llm_api</option>
            <option value="pdf_password">pdf_password</option>
          </select>
          <input className="sh-input text-xs" placeholder="Label" value={secLabel} onChange={(e) => setSecLabel(e.target.value)} required />
          <input className="sh-input text-xs" type="password" placeholder="Secret Value (write-only)" value={secPlain} onChange={(e) => setSecPlain(e.target.value)} required />
          <button type="submit" disabled={busy} className="sh-btn-secondary px-3 py-1.5 text-xs inline-flex items-center justify-center gap-1">
            <Plus className="h-3.5 w-3.5" /> Store Secret
          </button>
        </form>

        <div className="space-y-1.5">
          {vaultSecrets.map((s) => (
            <div key={s.id} className="flex items-center justify-between p-2 rounded text-xs font-mono" style={{ backgroundColor: 'var(--sh-surface-muted)' }}>
              <div>
                <span className="font-semibold">{s.label}</span> ({s.category}) · {s.masked_hint} · v{s.key_version}
              </div>
              <button
                type="button"
                onClick={async () => {
                  setError(null);
                  try {
                    await apiFetch(`/api/v1/vault/${encodeURIComponent(s.id)}`, { method: 'DELETE' });
                    await loadSettings();
                  } catch (err: unknown) {
                    setError(err instanceof Error ? err.message : 'Failed to delete secret.');
                  }
                }}
                className="text-red-500 p-1"
                title="Delete secret"
              >
                <Trash2 className="h-3.5 w-3.5" />
              </button>
            </div>
          ))}
        </div>
      </div>

      {/* Resident Invites & Offboarding */}
      <div className="sh-card p-4 space-y-3">
        <h2 className="text-sm font-semibold flex items-center gap-2">
          <UserPlus className="h-4 w-4" />
          Residents & Single-Use Onboarding Invites ({residents.length})
        </h2>
        <div className="grid grid-cols-1 sm:grid-cols-3 gap-2">
          <select className="sh-input text-xs" value={inviteResId} onChange={(e) => setInviteResId(e.target.value)}>
            {residents.map((r) => (
              <option key={r.id} value={r.id}>{r.display_name} ({r.role})</option>
            ))}
          </select>
          <select className="sh-input text-xs" value={inviteRole} onChange={(e) => setInviteRole(e.target.value as 'member' | 'guest' | 'former_tenant')}>
            <option value="member">member</option>
            <option value="guest">guest (time-bounded)</option>
            <option value="former_tenant">former_tenant</option>
          </select>
          <button type="button" onClick={generateInvite} className="sh-btn-primary px-3 py-1.5 text-xs inline-flex items-center justify-center gap-1">
            <KeyRound className="h-3.5 w-3.5" /> Generate Invite Link
          </button>
        </div>
        {createdInvite && (
          <div className="p-2.5 rounded text-xs font-mono break-all" style={{ backgroundColor: 'var(--sh-surface-muted)' }}>
            Claim Path: {createdInvite.claim_url}
          </div>
        )}
        {residents.length > 0 && (
          <div className="space-y-1.5 pt-2 border-t" style={{ borderColor: 'var(--sh-border)' }}>
            {residents.map((r) => (
              <div key={r.id} className="flex flex-wrap items-center justify-between gap-2 p-2 rounded text-xs" style={{ backgroundColor: 'var(--sh-surface-muted)' }}>
                <div>
                  <span className="font-semibold">{r.display_name}</span>
                  <span className="ml-2 font-mono text-[11px]" style={{ color: 'var(--sh-text-muted)' }}>
                    {r.role} · {r.is_active ? 'active' : 'inactive'}
                  </span>
                </div>
                <div className="flex flex-wrap items-center gap-1.5">
                  <button
                    type="button"
                    onClick={async () => {
                      setError(null);
                      try {
                        const { blob } = await apiFetchBlob(`/api/v1/residents/${encodeURIComponent(r.id)}/onboarding-pack`);
                        const url = URL.createObjectURL(blob);
                        const a = document.createElement('a');
                        a.href = url;
                        a.download = `${r.display_name.toLowerCase().replace(/\s+/g, '-')}-onboarding-pack.pdf`;
                        a.click();
                        URL.revokeObjectURL(url);
                      } catch (err: unknown) {
                        setError(err instanceof Error ? err.message : 'Failed to download onboarding pack.');
                      }
                    }}
                    className="sh-btn-secondary px-2 py-1 text-[11px]"
                  >
                    Onboarding Pack
                  </button>
                  <button
                    type="button"
                    onClick={async () => {
                      setError(null);
                      try {
                        await apiFetch(`/api/v1/auth/sessions/${encodeURIComponent(r.id)}`, { method: 'DELETE' });
                        setNotice(`Revoked portal sessions for ${r.display_name}.`);
                      } catch (err: unknown) {
                        setError(err instanceof Error ? err.message : 'Failed to revoke sessions.');
                      }
                    }}
                    className="sh-btn-secondary px-2 py-1 text-[11px]"
                  >
                    Revoke Sessions
                  </button>
                  {r.is_active && r.id !== me.resident_id && (
                    <button
                      type="button"
                      onClick={async () => {
                        setError(null);
                        try {
                          await apiFetch(`/api/v1/residents/${encodeURIComponent(r.id)}/offboard`, {
                            method: 'POST',
                            body: { move_out_date: new Date().toISOString().slice(0, 10) },
                          });
                          setNotice(`Offboarded ${r.display_name} to former_tenant.`);
                          await loadSettings();
                        } catch (err: unknown) {
                          setError(err instanceof Error ? err.message : 'Failed to offboard resident.');
                        }
                      }}
                      className="sh-btn-secondary px-2 py-1 text-[11px]"
                    >
                      Offboard
                    </button>
                  )}
                </div>
              </div>
            ))}
          </div>
        )}
      </div>

      {/* Email & Vendors + Portable Archive */}
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
        <div className="sh-card p-4 space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h2 className="text-sm font-semibold flex items-center gap-2">
              <Mail className="h-4 w-4" /> Email Ingestion Accounts ({emailAccounts.length})
            </h2>
            <button
              type="button"
              onClick={() => setShowAddEmail((prev) => !prev)}
              className="sh-btn-secondary px-2.5 py-1 text-xs inline-flex items-center gap-1"
            >
              <Plus className="h-3.5 w-3.5" /> {showAddEmail ? 'Close' : 'Add Email Account'}
            </button>
          </div>

          {showAddEmail && (
            <div className="space-y-3 rounded border p-3" style={{ borderColor: 'var(--sh-border)', backgroundColor: 'var(--sh-surface-muted)' }}>
              <div className="flex flex-wrap gap-2">
                <button
                  type="button"
                  onClick={() => setNewEmailMode('gmail_oauth')}
                  className={newEmailMode === 'gmail_oauth' ? 'sh-btn-primary px-3 py-1 text-xs' : 'sh-btn-secondary px-3 py-1 text-xs'}
                >
                  Gmail (OAuth 2.0)
                </button>
                <button
                  type="button"
                  onClick={() => setNewEmailMode('imap')}
                  className={newEmailMode === 'imap' ? 'sh-btn-primary px-3 py-1 text-xs' : 'sh-btn-secondary px-3 py-1 text-xs'}
                >
                  Other IMAP (App Password)
                </button>
              </div>
              {newEmailMode === 'gmail_oauth' ? (
                <GmailOAuthConnectPanel
                  onConnected={async () => {
                    setNotice('Gmail OAuth 2.0 connected and encrypted in vault.');
                    setShowAddEmail(false);
                    await loadSettings();
                  }}
                  onAccountCreated={async () => {
                    await loadSettings();
                  }}
                  onError={(msg) => setError(msg)}
                />
              ) : (
                <form
                  onSubmit={async (e) => {
                    e.preventDefault();
                    if (!newImapAddr.trim() || !newImapPass) return;
                    setBusy(true);
                    setError(null);
                    try {
                      const sec = await apiFetch<{ id: string }>('/api/v1/vault', {
                        method: 'POST',
                        body: {
                          category: 'email_imap',
                          label: `IMAP ${newImapAddr.trim()}`,
                          plaintext_value: newImapPass,
                        },
                      });
                      await apiFetch('/api/v1/email/accounts', {
                        method: 'POST',
                        body: {
                          label: `IMAP ${newImapAddr.trim()}`,
                          channel_type: 'imap_app_password',
                          email_address: newImapAddr.trim(),
                          imap_host: newImapHost.trim() || 'imap.fastmail.com',
                          imap_port: 993,
                          vault_secret_id: sec.id,
                        },
                      });
                      setNewImapAddr('');
                      setNewImapPass('');
                      setShowAddEmail(false);
                      setNotice('IMAP email account added.');
                      await loadSettings();
                    } catch (err: unknown) {
                      setError(err instanceof Error ? err.message : 'Failed to add IMAP account.');
                    } finally {
                      setBusy(false);
                    }
                  }}
                  className="grid grid-cols-1 sm:grid-cols-3 gap-2"
                >
                  <input
                    className="sh-input text-xs font-mono"
                    value={newImapHost}
                    onChange={(e) => setNewImapHost(e.target.value)}
                    placeholder="imap.fastmail.com"
                    required
                  />
                  <input
                    className="sh-input text-xs"
                    type="email"
                    value={newImapAddr}
                    onChange={(e) => setNewImapAddr(e.target.value)}
                    placeholder="bills@house.tld"
                    required
                  />
                  <div className="flex gap-2">
                    <input
                      className="sh-input text-xs flex-1"
                      type="password"
                      value={newImapPass}
                      onChange={(e) => setNewImapPass(e.target.value)}
                      placeholder="App Password"
                      required
                    />
                    <button type="submit" disabled={busy} className="sh-btn-primary px-3 py-1 text-xs">
                      Add
                    </button>
                  </div>
                </form>
              )}
            </div>
          )}

          {emailAccounts.map((acc) => (
            <div key={acc.id} className="space-y-2 p-2.5 rounded text-xs" style={{ backgroundColor: 'var(--sh-surface-muted)' }}>
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div>
                  <div className="font-semibold">{acc.label} ({acc.email_address})</div>
                  <div style={{ color: 'var(--sh-text-muted)' }}>
                    {acc.channel_type} · {acc.status}
                    {acc.oauth_refresh_expires_at ? ` · OAuth expires ${acc.oauth_refresh_expires_at}` : ''}
                  </div>
                </div>
                <div className="flex flex-wrap items-center gap-1.5">
                  {acc.channel_type === 'byo_gcp_gmail' && (
                    <button
                      type="button"
                      onClick={() => setReauthAccountId((prev) => (prev === acc.id ? null : acc.id))}
                      className="sh-btn-secondary px-2 py-1 text-xs inline-flex items-center gap-1"
                    >
                      <KeyRound className="h-3 w-3" /> {reauthAccountId === acc.id ? 'Hide OAuth' : 'Connect / Re-auth OAuth'}
                    </button>
                  )}
                  {acc.channel_type === 'ms_graph_device_code' && (
                    <button
                      type="button"
                      onClick={async () => {
                        setError(null);
                        try {
                          const dc = await apiFetch<{ user_code: string; verification_uri: string }>(
                            `/api/v1/email/accounts/${encodeURIComponent(acc.id)}/device-code/start`,
                            { method: 'POST', body: {} }
                          );
                          setDeviceCodeInfo({ accountId: acc.id, ...dc });
                        } catch (err: unknown) {
                          setError(err instanceof Error ? err.message : 'Device code start failed.');
                        }
                      }}
                      className="sh-btn-secondary px-2 py-1 text-xs inline-flex items-center gap-1"
                    >
                      <KeyRound className="h-3 w-3" /> Device Code
                    </button>
                  )}
                  <button
                    type="button"
                    onClick={async () => {
                      setError(null);
                      try {
                        await apiFetch(`/api/v1/email/accounts/${encodeURIComponent(acc.id)}/sync`, { method: 'POST' });
                        setNotice(`Triggered sync for ${acc.label}.`);
                        await loadSettings();
                      } catch (err: unknown) {
                        setError(err instanceof Error ? err.message : 'Email sync failed.');
                      }
                    }}
                    className="sh-btn-secondary px-2 py-1 text-xs inline-flex items-center gap-1"
                  >
                    <RefreshCw className="h-3 w-3" /> Sync
                  </button>
                  {acc.channel_type === 'ms_graph_device_code' && (
                    <button
                      type="button"
                      onClick={async () => {
                        setError(null);
                        try {
                          const dc = await apiFetch<{ user_code: string; verification_uri: string }>(
                            `/api/v1/email/accounts/${encodeURIComponent(acc.id)}/device-code/start`,
                            { method: 'POST', body: {} }
                          );
                          setDeviceCodeInfo({ accountId: acc.id, ...dc });
                        } catch (err: unknown) {
                          setError(err instanceof Error ? err.message : 'Device code start failed.');
                        }
                      }}
                      className="sh-btn-secondary px-2 py-1 text-xs inline-flex items-center gap-1"
                    >
                      <KeyRound className="h-3 w-3" /> Device Code
                    </button>
                  )}
                  <button
                    type="button"
                    onClick={async () => {
                      setError(null);
                      try {
                        await apiFetch(`/api/v1/email/accounts/${encodeURIComponent(acc.id)}`, { method: 'DELETE' });
                        if (reauthAccountId === acc.id) setReauthAccountId(null);
                        await loadSettings();
                      } catch (err: unknown) {
                        setError(err instanceof Error ? err.message : 'Failed to delete email account.');
                      }
                    }}
                    className="text-red-500 p-1"
                    title="Delete email account"
                  >
                    <Trash2 className="h-3.5 w-3.5" />
                  </button>
                </div>
              </div>
              {deviceCodeInfo && deviceCodeInfo.accountId === acc.id && (
                <div className="p-2 rounded border space-y-1.5" style={{ borderColor: 'var(--sh-border)' }}>
                  <div>
                    Enter code <strong className="font-mono">{deviceCodeInfo.user_code}</strong> at{' '}
                    <a href={deviceCodeInfo.verification_uri} target="_blank" rel="noreferrer" className="underline">
                      {deviceCodeInfo.verification_uri}
                    </a>
                  </div>
                  <button
                    type="button"
                    onClick={async () => {
                      setError(null);
                      try {
                        await apiFetch(
                          `/api/v1/email/accounts/${encodeURIComponent(acc.id)}/device-code/poll`,
                          { method: 'POST', body: {} }
                        );
                        setDeviceCodeInfo(null);
                        setNotice(`Microsoft Graph connected for ${acc.email_address}.`);
                        await loadSettings();
                      } catch (err: unknown) {
                        setError(err instanceof Error ? err.message : 'Device code poll failed.');
                      }
                    }}
                    className="sh-btn-primary px-2.5 py-1 text-xs"
                  >
                    Complete Sign-In
                  </button>
                </div>
              )}
              {acc.channel_type === 'byo_gcp_gmail' && reauthAccountId === acc.id && (
                <GmailOAuthConnectPanel
                  existingAccountId={acc.id}
                  initialEmail={acc.email_address}
                  requireClientCredentials={false}
                  onConnected={async () => {
                    setNotice(`Gmail OAuth updated for ${acc.email_address}.`);
                    setReauthAccountId(null);
                    await loadSettings();
                  }}
                  onError={(msg) => setError(msg)}
                />
              )}
            </div>
          ))}
        </div>

        <div className="sh-card p-4 space-y-3">
          <h2 className="text-sm font-semibold">Vendors ({vendors.length}) & Portable Archive</h2>
          <p className="text-xs" style={{ color: 'var(--sh-text-muted)' }}>
            Export an AES-256-GCM encrypted household archive excluding plaintext secrets.
          </p>
          <div className="flex flex-wrap gap-2">
            <button type="button" onClick={downloadArchive} className="sh-btn-secondary px-3 py-1.5 text-xs inline-flex items-center gap-1.5">
              <Download className="h-3.5 w-3.5" /> Export Encrypted Archive (.sharc)
            </button>
            <label className="sh-btn-secondary px-3 py-1.5 text-xs inline-flex items-center gap-1.5 cursor-pointer">
              <span>Import Archive (.sharc)</span>
              <input
                type="file"
                accept=".sharc,.json"
                className="hidden"
                onChange={async (e) => {
                  const file = e.target.files?.[0];
                  if (!file) return;
                  setBusy(true);
                  setError(null);
                  try {
                    const fd = new FormData();
                    fd.append('file', file);
                    await apiFetch('/api/v1/system/import-archive', { method: 'POST', body: fd });
                    setNotice('Archive imported.');
                    await loadSettings();
                  } catch (err: unknown) {
                    setError(err instanceof Error ? err.message : 'Archive import failed.');
                  } finally {
                    setBusy(false);
                    e.target.value = '';
                  }
                }}
              />
            </label>
          </div>
        </div>
      </div>
    </div>
  );
}

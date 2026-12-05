import { useState } from 'react';
import { KeyRound, Mail, ShieldCheck, UserCheck } from 'lucide-react';
import { apiFetch, setCsrfToken } from '../lib/ingress';
import {
  arrayBufferToBase64Url,
  toPublicKeyRequestOptions,
  type RawWebAuthnRequestOptions,
} from '../lib/webauthn';
import type { AuthMeResponse } from '../lib/types';
import { ErrorBanner } from '../components/ErrorBanner';

interface PortalAuthPageProps {
  mode: 'login' | 'invite';
  initialToken?: string;
  onAuthenticated: (me: AuthMeResponse) => void;
}

export function PortalAuthPage({ mode, initialToken = '', onAuthenticated }: PortalAuthPageProps) {
  const [authTab, setAuthTab] = useState<'password' | 'magic' | 'ha' | 'passkey'>('password');
  const [email, setEmail] = useState('');
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [inviteToken, setInviteToken] = useState(initialToken);
  const [magicToken, setMagicToken] = useState('');
  const [magicSent, setMagicSent] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const handlePortalLogin = async (e: React.FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      const me = await apiFetch<AuthMeResponse>('/api/v1/auth/login', {
        method: 'POST',
        body:
          authTab === 'ha'
            ? { auth_method: 'ha_auth_api', username, password }
            : { auth_method: 'password', email, password },
      });
      setCsrfToken(me.csrf_token);
      onAuthenticated(me);
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Login failed.');
    } finally {
      setBusy(false);
    }
  };

  const handlePasskeyLogin = async () => {
    setBusy(true);
    setError(null);
    try {
      const opts = await apiFetch<{ challenge: string; options_json?: RawWebAuthnRequestOptions }>(
        '/api/v1/auth/passkey/options',
        { method: 'POST', body: { flow: 'authenticate', email: email || null } }
      );
      if (typeof navigator !== 'undefined' && navigator.credentials?.get && opts.options_json) {
        const publicKey = toPublicKeyRequestOptions({
          ...opts.options_json,
          challenge: opts.options_json.challenge || opts.challenge,
        });
        const cred = (await navigator.credentials.get({
          publicKey,
        })) as PublicKeyCredential | null;
        if (cred) {
          const assertionResp = cred.response as AuthenticatorAssertionResponse;
          const me = await apiFetch<AuthMeResponse>('/api/v1/auth/login', {
            method: 'POST',
            body: {
              auth_method: 'passkey',
              webauthn_assertion: {
                id: cred.id,
                rawId: arrayBufferToBase64Url(cred.rawId),
                type: cred.type,
                response: {
                  clientDataJSON: arrayBufferToBase64Url(assertionResp.clientDataJSON),
                  authenticatorData: arrayBufferToBase64Url(assertionResp.authenticatorData),
                  signature: arrayBufferToBase64Url(assertionResp.signature),
                  userHandle: assertionResp.userHandle
                    ? arrayBufferToBase64Url(assertionResp.userHandle)
                    : null,
                },
              },
            },
          });
          setCsrfToken(me.csrf_token);
          onAuthenticated(me);
        }
      } else {
        setError('WebAuthn Passkey is not available in this browser context.');
      }
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Passkey authentication failed.');
    } finally {
      setBusy(false);
    }
  };

  const requestMagicLink = async (e: React.FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      await apiFetch('/api/v1/auth/magic-link/request', {
        method: 'POST',
        body: { email },
      });
      setMagicSent(true);
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to request magic link.');
    } finally {
      setBusy(false);
    }
  };

  const verifyMagicLink = async (e: React.FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      const me = await apiFetch<AuthMeResponse>('/api/v1/auth/magic-link/verify', {
        method: 'POST',
        body: { token: magicToken },
      });
      setCsrfToken(me.csrf_token);
      onAuthenticated(me);
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Invalid or expired magic link.');
    } finally {
      setBusy(false);
    }
  };

  const claimInvite = async (e: React.FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      const me = await apiFetch<AuthMeResponse>('/api/v1/auth/invites/claim', {
        method: 'POST',
        body: { token: inviteToken.trim(), password: password.length >= 12 ? password : null },
      });
      setCsrfToken(me.csrf_token);
      onAuthenticated(me);
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Invite claim failed.');
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="min-h-screen flex items-center justify-center p-4" style={{ backgroundColor: 'var(--sh-bg)' }}>
      <div className="sh-card p-6 w-full max-w-md space-y-4">
        <div className="flex items-center gap-2">
          <ShieldCheck className="h-6 w-6" style={{ color: 'var(--sh-accent)' }} />
          <div>
            <h1 className="text-lg font-bold">
              {mode === 'invite' ? 'Claim ShareHouse Invite' : 'ShareHouse External Portal'}
            </h1>
            <p className="text-xs" style={{ color: 'var(--sh-text-muted)' }}>
              Isolated portal authentication · Zero HA device exposure
            </p>
          </div>
        </div>

        <ErrorBanner message={error} />

        {mode === 'invite' ? (
          <form onSubmit={claimInvite} className="space-y-3">
            <div>
              <label className="text-xs font-medium block mb-1">Single-Use Invite Token</label>
              <input className="sh-input font-mono text-xs" value={inviteToken} onChange={(e) => setInviteToken(e.target.value)} required />
            </div>
            <div>
              <label className="text-xs font-medium block mb-1">
                Optional Portal Password (12+ chars; leave blank on HA Ingress)
              </label>
              <input type="password" className="sh-input text-xs" value={password} onChange={(e) => setPassword(e.target.value)} />
            </div>
            <button type="submit" disabled={busy} className="sh-btn-primary w-full py-2 text-sm inline-flex items-center justify-center gap-1.5">
              <UserCheck className="h-4 w-4" /> Claim Invite & Enter
            </button>
          </form>
        ) : (
          <>
            <div className="grid grid-cols-4 gap-1.5 text-xs">
              {(
                [
                  ['password', 'Password'],
                  ['magic', 'Magic Link'],
                  ['passkey', 'Passkey'],
                  ['ha', 'HA Auth'],
                ] as const
              ).map(([id, label]) => (
                <button
                  key={id}
                  type="button"
                  onClick={() => setAuthTab(id)}
                  className={authTab === id ? 'sh-btn-primary py-1.5' : 'sh-btn-secondary py-1.5'}
                >
                  {label}
                </button>
              ))}
            </div>

            {authTab === 'magic' ? (
              <div className="space-y-3">
                <form onSubmit={requestMagicLink} className="space-y-2">
                  <input type="email" className="sh-input text-xs" placeholder="Your household email" value={email} onChange={(e) => setEmail(e.target.value)} required />
                  <button type="submit" disabled={busy} className="sh-btn-secondary w-full py-2 text-xs inline-flex items-center justify-center gap-1">
                    <Mail className="h-3.5 w-3.5" /> Send 15-Minute Magic Link
                  </button>
                </form>
                {magicSent && (
                  <div className="text-xs" style={{ color: 'var(--sh-success)' }}>
                    If your email is registered, a 15-minute link has been dispatched.
                  </div>
                )}
                <form onSubmit={verifyMagicLink} className="space-y-2 border-t pt-2" style={{ borderColor: 'var(--sh-border)' }}>
                  <input className="sh-input font-mono text-xs" placeholder="Paste magic-link token" value={magicToken} onChange={(e) => setMagicToken(e.target.value)} required />
                  <button type="submit" disabled={busy} className="sh-btn-primary w-full py-2 text-xs">
                    Verify Magic Link
                  </button>
                </form>
              </div>
            ) : authTab === 'passkey' ? (
              <div className="space-y-3">
                <input type="email" className="sh-input text-xs" placeholder="Optional email hint" value={email} onChange={(e) => setEmail(e.target.value)} />
                <button type="button" disabled={busy} onClick={handlePasskeyLogin} className="sh-btn-primary w-full py-2 text-sm inline-flex items-center justify-center gap-1.5">
                  <KeyRound className="h-4 w-4" /> Sign In with Passkey (WebAuthn)
                </button>
              </div>
            ) : (
              <form onSubmit={handlePortalLogin} className="space-y-3">
                {authTab === 'ha' ? (
                  <input className="sh-input text-xs" placeholder="Home Assistant Username" value={username} onChange={(e) => setUsername(e.target.value)} required />
                ) : (
                  <input type="email" className="sh-input text-xs" placeholder="Email address" value={email} onChange={(e) => setEmail(e.target.value)} required />
                )}
                <input type="password" className="sh-input text-xs" placeholder="Password" value={password} onChange={(e) => setPassword(e.target.value)} required />
                <button type="submit" disabled={busy} className="sh-btn-primary w-full py-2 text-sm">
                  {busy ? 'Signing in...' : 'Sign In'}
                </button>
              </form>
            )}
          </>
        )}
      </div>
    </div>
  );
}

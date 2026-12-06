import { useState } from 'react';
import { AlertTriangle, CheckCircle2, ExternalLink, KeyRound } from 'lucide-react';
import { apiFetch } from '../lib/ingress';
import type { EmailAccount } from '../lib/types';

export interface GmailOAuthResult {
  account: EmailAccount;
  testing_mode_warning: boolean;
  oauth_refresh_expires_at?: string | null;
}

interface GmailOAuthConnectPanelProps {
  existingAccountId?: string | null;
  initialEmail?: string;
  accountLabel?: string;
  requireClientCredentials?: boolean;
  onAccountCreated?: (accountId: string) => void;
  onConnected?: (result: GmailOAuthResult) => void;
  onError?: (message: string | null) => void;
}

export function GmailOAuthConnectPanel({
  existingAccountId = null,
  initialEmail = '',
  accountLabel = 'House Bills Gmail (OAuth 2.0)',
  requireClientCredentials = true,
  onAccountCreated,
  onConnected,
  onError,
}: GmailOAuthConnectPanelProps) {
  const [accountId, setAccountId] = useState<string | null>(existingAccountId);
  const [email, setEmail] = useState(initialEmail);
  const [clientId, setClientId] = useState('');
  const [clientSecret, setClientSecret] = useState('');
  const [redirectUri, setRedirectUri] = useState('http://127.0.0.1');
  const [authUrl, setAuthUrl] = useState<string | null>(null);
  const [codeOrUrl, setCodeOrUrl] = useState('');
  const [busy, setBusy] = useState(false);
  const [connectedResult, setConnectedResult] = useState<GmailOAuthResult | null>(null);

  const reportError = (msg: string | null) => {
    if (onError) onError(msg);
  };

  const handleStartOAuth = async () => {
    reportError(null);
    let targetId = existingAccountId ?? accountId;
    if (!targetId && !email.trim()) {
      reportError('Enter the Gmail address for your house bills mailbox.');
      return;
    }
    if (requireClientCredentials && (!clientId.trim() || !clientSecret.trim())) {
      reportError('Enter your Google Cloud OAuth Client ID and Client Secret.');
      return;
    }

    setBusy(true);
    try {
      if (!targetId) {
        const created = await apiFetch<EmailAccount>('/api/v1/email/accounts', {
          method: 'POST',
          body: {
            label: accountLabel,
            channel_type: 'byo_gcp_gmail',
            email_address: email.trim(),
            monitored_folders: ['INBOX'],
          },
        });
        targetId = created.id;
        setAccountId(created.id);
        onAccountCreated?.(created.id);
      }

      const startPayload: Record<string, string> = {
        redirect_uri: redirectUri.trim() || 'http://127.0.0.1',
      };
      if (clientId.trim()) startPayload.client_id = clientId.trim();
      if (clientSecret.trim()) startPayload.client_secret = clientSecret.trim();

      const started = await apiFetch<{
        authorization_url: string;
        redirect_uri: string;
        state: string;
        expires_in_seconds: number;
      }>(`/api/v1/email/accounts/${encodeURIComponent(targetId)}/gmail-oauth/start`, {
        method: 'POST',
        body: startPayload,
      });
      setAuthUrl(started.authorization_url);
      setConnectedResult(null);
    } catch (err: unknown) {
      reportError(err instanceof Error ? err.message : 'Failed to start Gmail OAuth 2.0 flow.');
    } finally {
      setBusy(false);
    }
  };

  const handleExchangeCode = async () => {
    const targetId = existingAccountId ?? accountId;
    if (!targetId || !codeOrUrl.trim()) {
      reportError('Paste the full redirected URL (or authorization code) from Google.');
      return;
    }
    reportError(null);
    setBusy(true);
    try {
      const res = await apiFetch<GmailOAuthResult>(
        `/api/v1/email/accounts/${encodeURIComponent(targetId)}/gmail-oauth/exchange`,
        {
          method: 'POST',
          body: { code_or_redirect_url: codeOrUrl.trim() },
        },
      );
      setConnectedResult(res);
      setAuthUrl(null);
      setCodeOrUrl('');
      setClientSecret('');
      onConnected?.(res);
    } catch (err: unknown) {
      reportError(err instanceof Error ? err.message : 'Failed to exchange Gmail OAuth code.');
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="space-y-3 rounded border p-3" style={{ borderColor: 'var(--sh-border)' }}>
      <div className="text-xs space-y-1" style={{ color: 'var(--sh-text-muted)' }}>
        <div className="font-semibold flex items-center gap-1.5" style={{ color: 'var(--sh-text)' }}>
          <KeyRound className="h-3.5 w-3.5" />
          Gmail API via Google OAuth 2.0 (PKCE · Read-Only)
        </div>
        <p>
          Create a Google Cloud <code className="font-mono">Desktop app</code> OAuth client with{' '}
          <code className="font-mono">gmail.readonly</code> scope. Publish the OAuth consent screen{' '}
          <span className="font-semibold">In production</span> (no verification needed for personal Gmail) to avoid Google&apos;s 7-day Testing token expiry.
        </p>
      </div>

      <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
        {!existingAccountId && (
          <div>
            <label className="text-xs font-medium block mb-1">Gmail Address</label>
            <input
              className="sh-input text-xs"
              type="email"
              value={email}
              onChange={(e) => setEmail(e.target.value)}
              placeholder="42maple.bills@gmail.com"
            />
          </div>
        )}
        <div>
          <label className="text-xs font-medium block mb-1">
            Redirect URI (Desktop Loopback)
          </label>
          <input
            className="sh-input text-xs font-mono"
            value={redirectUri}
            onChange={(e) => setRedirectUri(e.target.value)}
            placeholder="http://127.0.0.1"
          />
        </div>
        <div>
          <label className="text-xs font-medium block mb-1">
            Google OAuth Client ID{!requireClientCredentials ? ' (optional if already vaulted)' : ''}
          </label>
          <input
            className="sh-input text-xs font-mono"
            value={clientId}
            onChange={(e) => setClientId(e.target.value)}
            placeholder="1234567890-xxxx.apps.googleusercontent.com"
          />
        </div>
        <div>
          <label className="text-xs font-medium block mb-1">
            Google OAuth Client Secret (Vaulted){!requireClientCredentials ? ' (optional)' : ''}
          </label>
          <input
            className="sh-input text-xs font-mono"
            type="password"
            value={clientSecret}
            onChange={(e) => setClientSecret(e.target.value)}
            placeholder="GOCSPX-..."
          />
        </div>
      </div>

      <div className="flex flex-wrap items-center gap-2">
        <button
          type="button"
          disabled={busy}
          onClick={handleStartOAuth}
          className="sh-btn-primary px-3 py-1.5 text-xs inline-flex items-center gap-1.5"
        >
          <KeyRound className="h-3.5 w-3.5" />
          {busy ? 'Preparing...' : existingAccountId ? 'Start / Re-authorize Google OAuth' : 'Connect Gmail via Google OAuth'}
        </button>
      </div>

      {authUrl && (
        <div className="rounded p-3 space-y-2 text-xs" style={{ backgroundColor: 'var(--sh-surface-muted)' }}>
          <div className="font-semibold">Step A: Authorize in Google</div>
          <p style={{ color: 'var(--sh-text-muted)' }}>
            Open Google&apos;s consent screen, approve read-only Gmail access, then copy the final{' '}
            <code className="font-mono">http://127.0.0.1/?code=...</code> URL from your browser&apos;s address bar (even if the browser shows a connection refused page).
          </p>
          <a
            href={authUrl}
            target="_blank"
            rel="noopener noreferrer"
            className="sh-btn-secondary px-3 py-1.5 text-xs inline-flex items-center gap-1.5"
          >
            <ExternalLink className="h-3.5 w-3.5" />
            Open Google Consent Screen
          </a>
          <div className="pt-1 space-y-1.5">
            <label className="text-xs font-medium block">Step B: Paste Redirect URL or Authorization Code</label>
            <div className="flex flex-col sm:flex-row gap-2">
              <input
                className="sh-input text-xs font-mono flex-1"
                value={codeOrUrl}
                onChange={(e) => setCodeOrUrl(e.target.value)}
                placeholder="http://127.0.0.1/?state=...&code=4/0A..."
              />
              <button
                type="button"
                disabled={busy || !codeOrUrl.trim()}
                onClick={handleExchangeCode}
                className="sh-btn-primary px-3 py-1.5 text-xs whitespace-nowrap"
              >
                {busy ? 'Exchanging...' : 'Complete Gmail OAuth'}
              </button>
            </div>
          </div>
        </div>
      )}

      {connectedResult && (
        <div
          className="rounded p-2.5 text-xs space-y-1"
          style={{
            backgroundColor: connectedResult.testing_mode_warning ? 'var(--sh-warn-soft, #fef3c7)' : 'var(--sh-success-soft)',
            color: connectedResult.testing_mode_warning ? 'var(--sh-warn, #92400e)' : 'var(--sh-success)',
          }}
        >
          <div className="font-semibold flex items-center gap-1.5">
            {connectedResult.testing_mode_warning ? (
              <AlertTriangle className="h-4 w-4" />
            ) : (
              <CheckCircle2 className="h-4 w-4" />
            )}
            Gmail OAuth connected ({connectedResult.account.email_address} · {connectedResult.account.status})
          </div>
          {connectedResult.testing_mode_warning && (
            <p>
              Google reported a 7-day Testing-mode refresh token (expires{' '}
              <code className="font-mono">{connectedResult.oauth_refresh_expires_at ?? 'soon'}</code>). Publish your GCP OAuth app{' '}
              <span className="font-semibold">In production</span> to prevent automatic expiry.
            </p>
          )}
        </div>
      )}
    </div>
  );
}

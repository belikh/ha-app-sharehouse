import { useEffect, useState } from 'react';
import { Download, FileText, Lock, ZoomIn, ZoomOut } from 'lucide-react';
import { apiFetch, apiFetchBlob, ApiClientError } from '../lib/ingress';

interface BillPreviewerProps {
  billId: string;
  pdfPasswordRequired?: boolean;
  isAdmin?: boolean;
  onUnlocked?: () => void;
}

export function BillPreviewer({
  billId,
  pdfPasswordRequired = false,
  isAdmin = false,
  onUnlocked,
}: BillPreviewerProps) {
  const [objectUrl, setObjectUrl] = useState<string | null>(null);
  const [contentType, setContentType] = useState<string>('');
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [purged, setPurged] = useState(false);
  const [zoom, setZoom] = useState(100);
  const [pdfPassword, setPdfPassword] = useState('');
  const [saveToVault, setSaveToVault] = useState(true);
  const [unlocking, setUnlocking] = useState(false);

  useEffect(() => {
    let cancelled = false;
    let createdUrl: string | null = null;
    setObjectUrl(null);
    setErrorMsg(null);
    setPurged(false);

    if (pdfPasswordRequired) {
      return () => {};
    }

    apiFetchBlob(`/api/v1/bills/${encodeURIComponent(billId)}/attachment`)
      .then(({ blob, contentType: ct }) => {
        if (cancelled) return;
        createdUrl = URL.createObjectURL(blob);
        setObjectUrl(createdUrl);
        setContentType(ct);
      })
      .catch((err: unknown) => {
        if (cancelled) return;
        if (err instanceof ApiClientError && err.status === 410) {
          setPurged(true);
        } else if (err instanceof ApiClientError && err.status === 404) {
          setErrorMsg('No source document attached to this bill.');
        } else {
          setErrorMsg(err instanceof Error ? err.message : 'Unable to load attachment.');
        }
      });

    return () => {
      cancelled = true;
      if (createdUrl) URL.revokeObjectURL(createdUrl);
    };
  }, [billId, pdfPasswordRequired]);

  const handleUnlock = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!pdfPassword.trim()) return;
    setUnlocking(true);
    setErrorMsg(null);
    try {
      await apiFetch(`/api/v1/bills/${encodeURIComponent(billId)}/unlock-pdf`, {
        method: 'POST',
        body: { password: pdfPassword, save_to_vault: saveToVault },
      });
      setPdfPassword('');
      onUnlocked?.();
    } catch (err: unknown) {
      setErrorMsg(err instanceof Error ? err.message : 'PDF unlock failed.');
    } finally {
      setUnlocking(false);
    }
  };

  if (pdfPasswordRequired) {
    return (
      <div className="sh-card p-4 space-y-3">
        <div className="flex items-center gap-2 text-sm font-semibold" style={{ color: 'var(--sh-warn)' }}>
          <Lock className="h-4 w-4" />
          <span>Password-Protected PDF Detected</span>
        </div>
        <p className="text-xs" style={{ color: 'var(--sh-text-muted)' }}>
          Decryption runs strictly in memory via pikepdf. Password is never logged.
        </p>
        {isAdmin ? (
          <form onSubmit={handleUnlock} className="space-y-2">
            <input
              type="password"
              className="sh-input"
              value={pdfPassword}
              onChange={(e) => setPdfPassword(e.target.value)}
              placeholder="Enter PDF unlock password"
              autoComplete="off"
            />
            <label className="flex items-center gap-2 text-xs">
              <input
                type="checkbox"
                checked={saveToVault}
                onChange={(e) => setSaveToVault(e.target.checked)}
              />
              Save password to encrypted /data/vault.db for future vendor bills
            </label>
            <button type="submit" disabled={unlocking} className="sh-btn-primary px-3 py-1.5 text-xs">
              {unlocking ? 'Unlocking in RAM...' : 'Unlock & Re-Extract'}
            </button>
            {errorMsg && <div className="text-xs text-red-600">{errorMsg}</div>}
          </form>
        ) : (
          <div className="text-xs" style={{ color: 'var(--sh-text-muted)' }}>
            Ask a household admin to unlock this password-protected PDF.
          </div>
        )}
      </div>
    );
  }

  return (
    <div className="sh-card p-3 flex flex-col gap-2">
      <div className="flex items-center justify-between gap-2 border-b pb-2" style={{ borderColor: 'var(--sh-border)' }}>
        <div className="flex items-center gap-2 text-xs font-semibold">
          <FileText className="h-4 w-4" />
          <span>SOURCE DOCUMENT PREVIEW</span>
        </div>
        <div className="flex items-center gap-1.5">
          <button
            type="button"
            className="sh-btn-secondary px-2 py-1 text-xs"
            onClick={() => setZoom((z) => Math.max(60, z - 20))}
            aria-label="Zoom out"
          >
            <ZoomOut className="h-3.5 w-3.5" />
          </button>
          <span className="text-xs font-mono w-10 text-center">{zoom}%</span>
          <button
            type="button"
            className="sh-btn-secondary px-2 py-1 text-xs"
            onClick={() => setZoom((z) => Math.min(200, z + 20))}
            aria-label="Zoom in"
          >
            <ZoomIn className="h-3.5 w-3.5" />
          </button>
          {objectUrl && (
            <a
              href={objectUrl}
              download={`bill-${billId}.${contentType.includes('pdf') ? 'pdf' : 'bin'}`}
              className="sh-btn-secondary px-2 py-1 text-xs inline-flex items-center gap-1"
            >
              <Download className="h-3.5 w-3.5" />
              PDF
            </a>
          )}
        </div>
      </div>

      {purged && (
        <div className="rounded p-4 text-xs" style={{ backgroundColor: 'var(--sh-surface-muted)' }}>
          Source file purged per household <code className="font-mono">raw_artifact_retention</code> TTL policy.
          Structured ledger rows remain intact.
        </div>
      )}

      {errorMsg && !purged && (
        <div className="rounded p-4 text-xs" style={{ backgroundColor: 'var(--sh-surface-muted)', color: 'var(--sh-text-muted)' }}>
          {errorMsg}
        </div>
      )}

      {objectUrl && (
        <div className="overflow-auto rounded border bg-white" style={{ borderColor: 'var(--sh-border)', maxHeight: '460px' }}>
          {contentType.includes('image') ? (
            <img
              src={objectUrl}
              alt={`Bill ${billId}`}
              style={{ width: `${zoom}%` }}
              className="h-auto block mx-auto"
            />
          ) : (
            <iframe
              src={objectUrl}
              title={`Bill ${billId} PDF`}
              className="w-full"
              style={{ height: `${Math.round(420 * (zoom / 100))}px` }}
            />
          )}
        </div>
      )}
    </div>
  );
}

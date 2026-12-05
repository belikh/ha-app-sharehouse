import { AlertTriangle, Lock } from 'lucide-react';
import { Link } from 'react-router-dom';

interface ErrorBannerProps {
  message: string | null;
  isVaultLocked?: boolean;
}

export function ErrorBanner({ message, isVaultLocked = false }: ErrorBannerProps) {
  if (!message && !isVaultLocked) return null;

  if (isVaultLocked) {
    return (
      <div
        className="sh-card p-3 flex flex-wrap items-center justify-between gap-2 text-sm"
        style={{ backgroundColor: 'var(--sh-warn-soft)', color: 'var(--sh-warn)' }}
      >
        <div className="flex items-center gap-2">
          <Lock className="h-4 w-4 shrink-0" />
          <span>
            Encrypted Vault is locked (Key Mode 2). Unlock via HA Ingress in Settings to run email/bank sync.
          </span>
        </div>
        <Link to="/settings" className="sh-btn-secondary px-2.5 py-1 text-xs">
          Open Settings
        </Link>
      </div>
    );
  }

  return (
    <div
      className="sh-card p-3 flex items-center gap-2 text-sm"
      style={{ backgroundColor: 'var(--sh-danger-soft)', color: 'var(--sh-danger)' }}
      role="alert"
    >
      <AlertTriangle className="h-4 w-4 shrink-0" />
      <span>{message}</span>
    </div>
  );
}

import { ShieldAlert, ShieldCheck, FileCheck, MailCheck, Smartphone } from 'lucide-react';
import type { TrustLevel } from '../lib/types';

export function TrustBadge({ trust }: { trust: TrustLevel | string }) {
  const map: Record<
    string,
    { label: string; bg: string; fg: string; Icon: typeof ShieldCheck }
  > = {
    authoritative_api: {
      label: 'Authoritative API',
      bg: 'var(--sh-success-soft)',
      fg: 'var(--sh-success)',
      Icon: ShieldCheck,
    },
    authoritative_file: {
      label: 'Statement File',
      bg: 'var(--sh-info-soft)',
      fg: 'var(--sh-info)',
      Icon: FileCheck,
    },
    verified_dkim_email: {
      label: 'DKIM Verified Email',
      bg: 'var(--sh-info-soft)',
      fg: 'var(--sh-info)',
      Icon: MailCheck,
    },
    tentative_push: {
      label: 'Tentative Push',
      bg: 'var(--sh-warn-soft)',
      fg: 'var(--sh-warn)',
      Icon: Smartphone,
    },
    unverified_quarantine: {
      label: 'Unverified Quarantine',
      bg: 'var(--sh-danger-soft)',
      fg: 'var(--sh-danger)',
      Icon: ShieldAlert,
    },
  };

  const entry = map[trust] ?? {
    label: trust,
    bg: 'var(--sh-surface-muted)',
    fg: 'var(--sh-text-muted)',
    Icon: ShieldAlert,
  };
  const { Icon } = entry;

  return (
    <span
      className="inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-xs font-medium"
      style={{ backgroundColor: entry.bg, color: entry.fg }}
    >
      <Icon className="h-3.5 w-3.5" />
      {entry.label}
    </span>
  );
}

export function ValidationBadge({ status }: { status: 'PASS' | 'WARN' | 'FAIL' }) {
  const style =
    status === 'PASS'
      ? { bg: 'var(--sh-success-soft)', fg: 'var(--sh-success)' }
      : status === 'WARN'
        ? { bg: 'var(--sh-warn-soft)', fg: 'var(--sh-warn)' }
        : { bg: 'var(--sh-danger-soft)', fg: 'var(--sh-danger)' };

  return (
    <span
      className="inline-flex items-center rounded px-2 py-0.5 text-xs font-semibold font-mono"
      style={{ backgroundColor: style.bg, color: style.fg }}
    >
      {status}
    </span>
  );
}

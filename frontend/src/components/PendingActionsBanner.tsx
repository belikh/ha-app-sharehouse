import { useState } from 'react';
import { BellRing, Check, X } from 'lucide-react';
import { apiFetch } from '../lib/ingress';
import type { PendingActionItem } from '../lib/types';

interface PendingActionsBannerProps {
  items: PendingActionItem[];
  onResolved: () => void;
}

export function PendingActionsBanner({ items, onResolved }: PendingActionsBannerProps) {
  const [busyId, setBusyId] = useState<string | null>(null);

  if (items.length === 0) return null;

  const resolveItem = async (
    item: PendingActionItem,
    resolution: 'confirm' | 'dismiss',
    selectedActionId?: string
  ) => {
    setBusyId(item.id);
    try {
      await apiFetch(`/api/v1/actions/${encodeURIComponent(item.id)}/resolve`, {
        method: 'POST',
        body: { resolution, selected_action_id: selectedActionId ?? null },
      });
      onResolved();
    } finally {
      setBusyId(null);
    }
  };

  return (
    <div
      className="sh-card p-3 space-y-2 border-l-4"
      style={{ borderLeftColor: 'var(--sh-accent)' }}
      aria-label="Pending Confirmations Queue"
    >
      <div className="flex items-center gap-2 text-xs font-semibold uppercase tracking-wide">
        <BellRing className="h-4 w-4" style={{ color: 'var(--sh-accent)' }} />
        <span>Pending Confirmations ({items.length})</span>
      </div>
      <div className="space-y-2">
        {items.map((item) => (
          <div
            key={item.id}
            className="flex flex-col sm:flex-row sm:items-center justify-between gap-2 rounded p-2"
            style={{ backgroundColor: 'var(--sh-surface-muted)' }}
          >
            <div>
              <div className="text-sm font-medium">{item.title}</div>
              <div className="text-xs" style={{ color: 'var(--sh-text-muted)' }}>
                {item.message}
              </div>
            </div>
            <div className="flex flex-wrap items-center gap-1.5">
              {item.actions.map((act) => (
                <button
                  key={act.action}
                  type="button"
                  disabled={busyId === item.id}
                  onClick={() => resolveItem(item, 'confirm', act.action)}
                  className="sh-btn-primary px-2.5 py-1 text-xs inline-flex items-center gap-1"
                >
                  <Check className="h-3.5 w-3.5" />
                  {act.title}
                </button>
              ))}
              {item.actions.length === 0 && (
                <button
                  type="button"
                  disabled={busyId === item.id}
                  onClick={() => resolveItem(item, 'confirm')}
                  className="sh-btn-primary px-2.5 py-1 text-xs inline-flex items-center gap-1"
                >
                  <Check className="h-3.5 w-3.5" />
                  Confirm
                </button>
              )}
              <button
                type="button"
                disabled={busyId === item.id}
                onClick={() => resolveItem(item, 'dismiss')}
                className="sh-btn-secondary px-2 py-1 text-xs inline-flex items-center gap-1"
              >
                <X className="h-3.5 w-3.5" />
                Dismiss
              </button>
            </div>
          </div>
        ))}
      </div>
    </div>
  );
}

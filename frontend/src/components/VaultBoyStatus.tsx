import { useTheme } from '../lib/theme';

export type VaultBoyMood =
  | 'settled'
  | 'review'
  | 'chores'
  | 'maintenance'
  | 'privacy_lock'
  | 'alert';

interface VaultBoyStatusProps {
  mood: VaultBoyMood;
  label?: string;
  size?: number;
  forceShow?: boolean;
}

/**
 * State-based Pip-Boy / Vault Boy monochrome SVG status indicator.
 * Renders automatically when Pip-Boy theme is active (or forceShow=true in Settings preview).
 */
export function VaultBoyStatus({
  mood,
  label,
  size = 56,
  forceShow = false,
}: VaultBoyStatusProps) {
  const { isPipBoy } = useTheme();
  if (!isPipBoy && !forceShow) return null;

  const badgeText =
    label ??
    ({
      settled: 'S.P.E.C.I.A.L. LEDGER BALANCED',
      review: 'V.A.T.S. BILL SCAN',
      chores: 'VAULT DUTY READY',
      maintenance: 'C.A.M.P. REPAIR',
      privacy_lock: 'VAULT-TEC PRIVACY LOCK',
      alert: 'RADIATION / ARREARS CHECK',
    }[mood]);

  return (
    <div
      className="inline-flex items-center gap-2.5 rounded border px-2.5 py-1.5"
      style={{
        borderColor: 'var(--sh-border-strong)',
        backgroundColor: 'var(--sh-accent-soft)',
        color: 'var(--sh-accent)',
      }}
      role="img"
      aria-label={badgeText}
    >
      <svg
        width={size}
        height={size}
        viewBox="0 0 64 64"
        fill="none"
        stroke="currentColor"
        strokeWidth="2.2"
        strokeLinecap="round"
        strokeLinejoin="round"
        className="shrink-0"
      >
        {/* Head */}
        <circle cx="32" cy="22" r="12" />
        {/* Hair swirl */}
        <path d="M22 16 C24 9, 36 8, 42 13 C38 14, 34 12, 31 14" />
        {/* Eyes */}
        {mood === 'alert' ? (
          <>
            <path d="M26 19 L29 22 M29 19 L26 22" />
            <path d="M35 19 L38 22 M38 19 L35 22" />
          </>
        ) : (
          <>
            <circle cx="27.5" cy="21" r="1.2" fill="currentColor" />
            <circle cx="36.5" cy="21" r="1.2" fill="currentColor" />
          </>
        )}
        {/* Mouth */}
        {mood === 'alert' ? (
          <path d="M27 28 Q32 25 37 28" />
        ) : mood === 'review' ? (
          <line x1="27" y1="27" x2="37" y2="27" />
        ) : (
          <path d="M26 26 Q32 31 38 26" />
        )}
        {/* Torso jumpsuit */}
        <path d="M20 36 L44 36 L42 56 L22 56 Z" />
        <line x1="32" y1="36" x2="32" y2="56" />
        {/* Mood-specific props */}
        {mood === 'settled' && (
          <>
            {/* Thumbs up */}
            <path d="M44 40 L52 38 L52 30 C52 28, 55 28, 55 31 L55 42 L44 45" />
          </>
        )}
        {mood === 'review' && (
          <>
            {/* Magnifying glass */}
            <circle cx="51" cy="36" r="6" />
            <line x1="47" y1="41" x2="43" y2="47" />
          </>
        )}
        {mood === 'chores' && (
          <>
            {/* Broom / checkmark */}
            <path d="M46 44 L50 48 L57 37" />
          </>
        )}
        {mood === 'maintenance' && (
          <>
            {/* Wrench */}
            <path d="M46 46 L54 34 M52 32 A4 4 0 1 1 56 36" />
          </>
        )}
        {mood === 'privacy_lock' && (
          <>
            {/* Padlock */}
            <rect x="46" y="38" width="12" height="10" rx="1.5" />
            <path d="M49 38 V34 A3 3 0 0 1 55 34 V38" />
          </>
        )}
        {mood === 'alert' && (
          <>
            {/* Warning triangle */}
            <path d="M51 30 L58 44 L44 44 Z" />
            <line x1="51" y1="35" x2="51" y2="39" />
            <circle cx="51" cy="41.5" r="0.6" fill="currentColor" />
          </>
        )}
      </svg>
      <div className="text-xs font-mono leading-tight tracking-wide">
        <div className="font-bold uppercase">{badgeText}</div>
        <div className="opacity-80">STATUS: {mood.replace('_', ' ').toUpperCase()}</div>
      </div>
    </div>
  );
}

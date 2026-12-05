/**
 * Int64 minor-unit currency formatter & exact parser.
 * Zero IEEE 754 float arithmetic is used for monetary rounding or splitting.
 */

const CURRENCY_DECIMALS: Record<string, number> = {
  BIF: 0,
  CLP: 0,
  DJF: 0,
  GNF: 0,
  ISK: 0,
  JPY: 0,
  KMF: 0,
  KRW: 0,
  PYG: 0,
  RWF: 0,
  UGX: 0,
  VND: 0,
  VUV: 0,
  XAF: 0,
  XOF: 0,
  XPF: 0,
  BHD: 3,
  IQD: 3,
  JOD: 3,
  KWD: 3,
  LYD: 3,
  OMR: 3,
  TND: 3,
};

const CURRENCY_SYMBOLS: Record<string, string> = {
  AUD: 'A$',
  USD: 'US$',
  NZD: 'NZ$',
  CAD: 'CA$',
  SGD: 'S$',
  HKD: 'HK$',
  GBP: '£',
  EUR: '€',
  JPY: '¥',
  KWD: 'KWD ',
  BHD: 'BHD ',
  CHF: 'CHF ',
};

export function getCurrencyDecimals(currency: string): number {
  const code = (currency || 'AUD').toUpperCase();
  return code in CURRENCY_DECIMALS ? CURRENCY_DECIMALS[code] : 2;
}

export function getCurrencySymbol(currency: string): string {
  const code = (currency || 'AUD').toUpperCase();
  return CURRENCY_SYMBOLS[code] ?? `${code} `;
}

function addThousandsSeparators(intStr: string): string {
  return intStr.replace(/\B(?=(\d{3})+(?!\d))/g, ',');
}

function toBigIntMinor(minorUnits: number | bigint | string | null | undefined): bigint | null {
  if (minorUnits === null || minorUnits === undefined) return null;
  if (typeof minorUnits === 'bigint') return minorUnits;
  if (typeof minorUnits === 'number') {
    if (!Number.isFinite(minorUnits)) return null;
    return BigInt(Math.trunc(minorUnits));
  }
  const trimmed = minorUnits.trim();
  if (!/^-?\d+$/.test(trimmed)) return null;
  return BigInt(trimmed);
}

/**
 * Formats an int64 minor-unit value (number or bigint or integer string) cleanly
 * without IEEE 754 float precision loss.
 */
export function formatMinorUnits(
  minorUnits: number | bigint | string | null | undefined,
  currency = 'AUD',
  options: { showPlus?: boolean; symbol?: boolean; includeSymbol?: boolean; separators?: boolean } = {}
): string {
  const value = toBigIntMinor(minorUnits);
  if (value === null) return '—';

  const decimals = getCurrencyDecimals(currency);
  const negative = value < 0n;
  const absVal = negative ? -value : value;
  const sign = negative ? '-' : options.showPlus && value > 0n ? '+' : '';
  const showSymbol = options.includeSymbol ?? options.symbol ?? true;
  const prefix = showSymbol ? getCurrencySymbol(currency) : '';
  const useSeparators = options.separators ?? true;

  if (decimals === 0) {
    const intPart = useSeparators ? addThousandsSeparators(absVal.toString()) : absVal.toString();
    return `${sign}${prefix}${intPart}`;
  }

  const scale = 10n ** BigInt(decimals);
  const whole = absVal / scale;
  const frac = (absVal % scale).toString().padStart(decimals, '0');
  const wholeStr = useSeparators ? addThousandsSeparators(whole.toString()) : whole.toString();
  return `${sign}${prefix}${wholeStr}.${frac}`;
}

/**
 * Formats minor units into a plain editable decimal string (no currency symbol, no commas)
 * using pure BigInt integer math so JPY (0dp), AUD (2dp), and KWD (3dp) never lose precision.
 */
export function formatMinorUnitsForInput(
  minorUnits: number | bigint | string | null | undefined,
  currency = 'AUD'
): string {
  const value = toBigIntMinor(minorUnits);
  if (value === null) return '';
  return formatMinorUnits(value, currency, { includeSymbol: false, separators: false });
}

/**
 * Parses a decimal major-unit user input string (e.g., "253.68" or "-12.5")
 * into exact integer minor units without float precision loss.
 */
export function parseMajorToMinorCents(input: string, currency = 'AUD'): number | null {
  const cleaned = input.trim().replace(/,/g, '');
  if (!cleaned) return null;
  const match = /^([+-])?(\d+)(?:\.(\d+))?$/.exec(cleaned);
  if (!match) return null;

  const sign = match[1] === '-' ? -1n : 1n;
  const wholePart = BigInt(match[2]);
  const decimals = getCurrencyDecimals(currency);
  const fracRaw = match[3] ?? '';

  if (decimals === 0) {
    if (fracRaw && /[1-9]/.test(fracRaw)) return null;
    const result = sign * wholePart;
    return Number(result);
  }

  if (fracRaw.length > decimals) {
    if (/[1-9]/.test(fracRaw.slice(decimals))) return null;
  }
  const paddedFrac = fracRaw.slice(0, decimals).padEnd(decimals, '0');
  const scale = 10n ** BigInt(decimals);
  const result = sign * (wholePart * scale + BigInt(paddedFrac));
  return Number(result);
}

export function formatShortDate(iso: string | null | undefined): string {
  if (!iso) return '—';
  const d = iso.slice(0, 10);
  if (!/^\d{4}-\d{2}-\d{2}$/.test(d)) return iso;
  const [y, m, day] = d.split('-');
  const months = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
  const monthIdx = Number(m) - 1;
  return `${Number(day)} ${months[monthIdx] ?? m} ${y}`;
}

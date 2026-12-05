import { beforeEach, describe, expect, it, vi } from 'vitest';
import {
  formatMinorUnits,
  formatMinorUnitsForInput,
  parseMajorToMinorCents,
} from '../lib/format';
import { initHaSafeAreaSubscription } from '../lib/haSafeArea';
import {
  apiFetch,
  buildApiUrl,
  getIngressBasePath,
  setCsrfToken,
} from '../lib/ingress';
import {
  arrayBufferToBase64Url,
  base64UrlToArrayBuffer,
  toPublicKeyRequestOptions,
} from '../lib/webauthn';

describe('formatMinorUnits & parseMajorToMinorCents', () => {
  it('formats AUD, USD, JPY, and KWD accurately using integer minor units', () => {
    expect(formatMinorUnits(25368, 'AUD')).toBe('A$253.68');
    expect(formatMinorUnits(-7046, 'AUD')).toBe('-A$70.46');
    expect(formatMinorUnits(1500, 'JPY')).toBe('¥1,500');
    expect(formatMinorUnits(12345, 'KWD')).toBe('KWD 12.345');
    expect(formatMinorUnits(1000, 'USD', { showPlus: true })).toBe('+US$10.00');
  });

  it('supports includeSymbol: false and formatMinorUnitsForInput without float math', () => {
    expect(formatMinorUnits(25368, 'AUD', { includeSymbol: false })).toBe('253.68');
    expect(formatMinorUnitsForInput(25368, 'AUD')).toBe('253.68');
    expect(formatMinorUnitsForInput(1500, 'JPY')).toBe('1500');
    expect(formatMinorUnitsForInput(12345, 'KWD')).toBe('12.345');
    expect(formatMinorUnitsForInput(9007199254740993n, 'AUD')).toBe('90071992547409.93');
  });

  it('preserves full int64 precision beyond IEEE 754 MAX_SAFE_INTEGER', () => {
    expect(formatMinorUnits(9007199254740993n, 'AUD')).toBe('A$90,071,992,547,409.93');
    expect(formatMinorUnits('9007199254740999', 'AUD')).toBe('A$90,071,992,547,409.99');
  });

  it('parses decimal major units without float precision bugs (0.1 + 0.2 / 19.99)', () => {
    expect(parseMajorToMinorCents('19.99', 'AUD')).toBe(1999);
    expect(parseMajorToMinorCents('1,234.50', 'AUD')).toBe(123450);
    expect(parseMajorToMinorCents('1500', 'JPY')).toBe(1500);
    expect(parseMajorToMinorCents('1.234', 'KWD')).toBe(1234);
    expect(parseMajorToMinorCents('1.234', 'AUD')).toBeNull();
  });
});

describe('ingress helper & apiFetch', () => {
  beforeEach(() => {
    document.head.innerHTML = '';
    setCsrfToken(null);
  });

  it('reads valid X-Ingress-Path from meta tag and rejects malformed or placeholder paths', () => {
    const meta = document.createElement('meta');
    meta.name = 'ingress-path';
    meta.content = '__SH_INGRESS_PATH__';
    document.head.appendChild(meta);
    expect(getIngressBasePath()).toBe('');

    meta.content = '/api/hassio_ingress/abc12345_XYZ';
    expect(getIngressBasePath()).toBe('/api/hassio_ingress/abc12345_XYZ');
    expect(buildApiUrl('/api/v1/bills')).toBe('/api/hassio_ingress/abc12345_XYZ/api/v1/bills');

    meta.content = 'javascript:alert(1)';
    expect(getIngressBasePath()).toBe('');
  });

  it('sends credentials: include and X-CSRF-Token on mutating requests', async () => {
    const meta = document.createElement('meta');
    meta.name = 'ingress-path';
    meta.content = '/api/hassio_ingress/tok_12345678';
    document.head.appendChild(meta);
    setCsrfToken('csrf_test_token');

    const fetchSpy = vi.fn().mockResolvedValue(
      new Response(JSON.stringify({ ok: true }), {
        status: 200,
        headers: { 'content-type': 'application/json' },
      })
    );
    vi.stubGlobal('fetch', fetchSpy);

    await apiFetch('/api/v1/consumables', {
      method: 'POST',
      body: { name: 'Soap' },
      idempotencyKey: '11111111-1111-4111-8111-111111111111',
    });

    expect(fetchSpy).toHaveBeenCalledTimes(1);
    const [url, init] = fetchSpy.mock.calls[0];
    expect(url).toBe('/api/hassio_ingress/tok_12345678/api/v1/consumables');
    expect(init.credentials).toBe('include');
    const hdrs = new Headers(init.headers);
    expect(hdrs.get('X-CSRF-Token')).toBe('csrf_test_token');
    expect(hdrs.get('Idempotency-Key')).toBe('11111111-1111-4111-8111-111111111111');
  });
});

describe('WebAuthn base64url helpers', () => {
  it('converts base64url challenges and credential IDs to ArrayBuffer and back', () => {
    const sampleB64Url = 'SGVsbG8tV29ybGRfMTIz';
    const buf = base64UrlToArrayBuffer(sampleB64Url);
    expect(buf).toBeInstanceOf(ArrayBuffer);
    expect(arrayBufferToBase64Url(buf)).toBe(sampleB64Url);

    const opts = toPublicKeyRequestOptions({
      challenge: sampleB64Url,
      rpId: 'localhost',
      allowCredentials: [{ id: sampleB64Url, type: 'public-key' }],
    });
    expect(opts.challenge).toBeInstanceOf(ArrayBuffer);
    expect(opts.allowCredentials?.[0].id).toBeInstanceOf(ArrayBuffer);
  });
});

describe('HA 2026.8 safe-area postMessage handler', () => {
  it('validates event.source === window.parent before updating --sh-safe-* CSS vars', () => {
    const fakeParent = { postMessage: vi.fn() } as unknown as Window;
    const origParent = window.parent;
    Object.defineProperty(window, 'parent', { value: fakeParent, configurable: true });

    const cleanup = initHaSafeAreaSubscription();
    expect(fakeParent.postMessage).toHaveBeenCalledWith(
      { type: 'home-assistant/subscribe-properties', handleSafeArea: true },
      '*'
    );

    // Spoofed source must be ignored
    window.dispatchEvent(
      new MessageEvent('message', {
        source: window,
        data: { safeAreaInsets: { top: 99, bottom: 99 } },
      })
    );
    expect(document.documentElement.style.getPropertyValue('--sh-safe-top')).toBe(
      'env(safe-area-inset-top, 0px)'
    );

    // Authentic parent source updates vars
    window.dispatchEvent(
      new MessageEvent('message', {
        source: fakeParent,
        data: { properties: { safeAreaInsets: { top: 44, bottom: 34, left: 0, right: 0 } } },
      })
    );
    expect(document.documentElement.style.getPropertyValue('--sh-safe-top')).toBe('44px');
    expect(document.documentElement.style.getPropertyValue('--sh-safe-bottom')).toBe('34px');

    cleanup();
    Object.defineProperty(window, 'parent', { value: origParent, configurable: true });
  });
});

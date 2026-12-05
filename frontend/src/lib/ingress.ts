/**
 * Ingress Base Path, Authenticated API Client, CSRF Protection & Offline IndexedDB Outbox.
 */

const INGRESS_PATH_REGEX = /^\/api\/hassio_ingress\/[A-Za-z0-9_-]{8,128}$/;
const OUTBOX_DB_NAME = 'sharehouse-outbox-v1';
const OUTBOX_STORE = 'mutations';
const MUTATING_METHODS = new Set(['POST', 'PUT', 'PATCH', 'DELETE']);

let csrfTokenMemory: string | null = null;

export function setCsrfToken(token: string | null | undefined): void {
  csrfTokenMemory = token ?? null;
  if (typeof navigator !== 'undefined' && navigator.serviceWorker?.controller) {
    navigator.serviceWorker.controller.postMessage({
      type: 'SET_CSRF_TOKEN',
      csrfToken: csrfTokenMemory,
    });
  }
}

export function getCsrfToken(): string | null {
  return csrfTokenMemory;
}

/**
 * Reads <meta name="ingress-path"> rendered by FastAPI (:8099 Ingress or "" on :8098).
 */
export function getIngressBasePath(): string {
  if (typeof document === 'undefined') return '';
  const meta = document.querySelector('meta[name="ingress-path"]');
  const raw = meta?.getAttribute('content')?.trim() ?? '';
  if (!raw || raw === '__SH_INGRESS_PATH__') return '';
  const normalized = raw.replace(/\/+$/, '');
  if (INGRESS_PATH_REGEX.test(normalized)) {
    return normalized;
  }
  return '';
}

export function buildApiUrl(path: string): string {
  const base = getIngressBasePath();
  const cleanPath = path.startsWith('/') ? path : `/${path}`;
  return `${base}${cleanPath}`;
}

export function generateIdempotencyKey(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID();
  }
  // Fallback RFC 4122 v4 UUID
  const bytes = new Uint8Array(16);
  if (typeof crypto !== 'undefined' && crypto.getRandomValues) {
    crypto.getRandomValues(bytes);
  } else {
    for (let i = 0; i < 16; i += 1) bytes[i] = Math.floor(Math.random() * 256);
  }
  bytes[6] = (bytes[6] & 0x0f) | 0x40;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('');
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}

export class ApiClientError extends Error {
  status: number;
  errorCode: string;
  details?: unknown;

  constructor(status: number, errorCode: string, message: string, details?: unknown) {
    super(message);
    this.name = 'ApiClientError';
    this.status = status;
    this.errorCode = errorCode;
    this.details = details;
  }
}

export interface ApiFetchOptions extends Omit<RequestInit, 'body'> {
  body?: unknown;
  idempotencyKey?: string;
  queueIfOffline?: boolean;
  offlineLabel?: string;
}

export interface OutboxMutation {
  idempotencyKey: string;
  url: string;
  method: string;
  headers: Record<string, string>;
  body: string | null;
  label: string;
  createdAt: string;
}

function openOutboxDb(): Promise<IDBDatabase> {
  return new Promise((resolve, reject) => {
    if (typeof indexedDB === 'undefined') {
      reject(new Error('IndexedDB unavailable'));
      return;
    }
    const req = indexedDB.open(OUTBOX_DB_NAME, 1);
    req.onupgradeneeded = () => {
      const db = req.result;
      if (!db.objectStoreNames.contains(OUTBOX_STORE)) {
        db.createObjectStore(OUTBOX_STORE, { keyPath: 'idempotencyKey' });
      }
    };
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error);
  });
}

export async function enqueueOutboxMutation(item: OutboxMutation): Promise<void> {
  const db = await openOutboxDb();
  await new Promise<void>((resolve, reject) => {
    const tx = db.transaction(OUTBOX_STORE, 'readwrite');
    tx.objectStore(OUTBOX_STORE).put(item);
    tx.oncomplete = () => resolve();
    tx.onerror = () => reject(tx.error);
  });
  if (typeof navigator !== 'undefined' && 'serviceWorker' in navigator) {
    try {
      const reg = await navigator.serviceWorker.ready;
      const syncReg = reg as ServiceWorkerRegistration & {
        sync?: { register: (tag: string) => Promise<void> };
      };
      if (syncReg.sync) {
        await syncReg.sync.register('sharehouse-outbox-sync');
      }
    } catch {
      // Background sync optional
    }
  }
}

export async function listOutboxMutations(): Promise<OutboxMutation[]> {
  try {
    const db = await openOutboxDb();
    return await new Promise<OutboxMutation[]>((resolve, reject) => {
      const tx = db.transaction(OUTBOX_STORE, 'readonly');
      const req = tx.objectStore(OUTBOX_STORE).getAll();
      req.onsuccess = () => resolve((req.result as OutboxMutation[]) ?? []);
      req.onerror = () => reject(req.error);
    });
  } catch {
    return [];
  }
}

export async function removeOutboxMutation(idempotencyKey: string): Promise<void> {
  try {
    const db = await openOutboxDb();
    await new Promise<void>((resolve, reject) => {
      const tx = db.transaction(OUTBOX_STORE, 'readwrite');
      tx.objectStore(OUTBOX_STORE).delete(idempotencyKey);
      tx.oncomplete = () => resolve();
      tx.onerror = () => reject(tx.error);
    });
  } catch {
    // ignore
  }
}

export async function flushOutboxMutations(): Promise<{ synced: number; remaining: number }> {
  const items = await listOutboxMutations();
  let synced = 0;
  for (const item of items) {
    try {
      const headers = new Headers(item.headers);
      headers.set('Idempotency-Key', item.idempotencyKey);
      if (csrfTokenMemory) {
        headers.set('X-CSRF-Token', csrfTokenMemory);
      } else {
        headers.delete('X-CSRF-Token');
      }
      const res = await fetch(item.url, {
        method: item.method,
        headers,
        body: item.body ?? undefined,
        credentials: 'include',
      });
      if (res.ok || (res.status >= 400 && res.status < 500 && res.status !== 408 && res.status !== 429)) {
        await removeOutboxMutation(item.idempotencyKey);
        if (res.ok) synced += 1;
      }
    } catch {
      break;
    }
  }
  const remaining = (await listOutboxMutations()).length;
  return { synced, remaining };
}

export async function apiFetch<T = unknown>(
  path: string,
  options: ApiFetchOptions = {}
): Promise<T> {
  const method = (options.method ?? 'GET').toUpperCase();
  const url = buildApiUrl(path);
  const headers = new Headers(options.headers);
  const isFormData = typeof FormData !== 'undefined' && options.body instanceof FormData;

  let serializedBody: BodyInit | undefined;
  let outboxBodyString: string | null = null;
  if (options.body !== undefined) {
    if (isFormData || typeof options.body === 'string' || options.body instanceof Blob) {
      serializedBody = options.body as BodyInit;
      if (typeof options.body === 'string') outboxBodyString = options.body;
    } else {
      if (!headers.has('Content-Type')) {
        headers.set('Content-Type', 'application/json');
      }
      outboxBodyString = JSON.stringify(options.body);
      serializedBody = outboxBodyString;
    }
  }

  if (MUTATING_METHODS.has(method)) {
    if (csrfTokenMemory && !headers.has('X-CSRF-Token')) {
      headers.set('X-CSRF-Token', csrfTokenMemory);
    }
    const idem = options.idempotencyKey ?? (options.queueIfOffline ? generateIdempotencyKey() : undefined);
    if (idem) {
      headers.set('Idempotency-Key', idem);
    }

    try {
      const response = await fetch(url, {
        ...options,
        method,
        headers,
        body: serializedBody,
        credentials: 'include',
      });
      return await parseResponse<T>(response);
    } catch (err) {
      if (options.queueIfOffline && !isFormData && idem) {
        const headerObj: Record<string, string> = {};
        headers.forEach((v, k) => {
          headerObj[k] = v;
        });
        await enqueueOutboxMutation({
          idempotencyKey: idem,
          url,
          method,
          headers: headerObj,
          body: outboxBodyString,
          label: options.offlineLabel ?? `${method} ${path}`,
          createdAt: new Date().toISOString(),
        });
        return { queued_offline: true, idempotency_key: idem } as unknown as T;
      }
      throw err;
    }
  }

  const response = await fetch(url, {
    ...options,
    method,
    headers,
    body: serializedBody,
    credentials: 'include',
  });
  return parseResponse<T>(response);
}

async function parseResponse<T>(response: Response): Promise<T> {
  if (response.status === 204) {
    return undefined as T;
  }
  const contentType = response.headers.get('content-type') ?? '';
  if (!response.ok) {
    let errorCode = `http_${response.status}`;
    let message = response.statusText || `Request failed (${response.status})`;
    let details: unknown;
    if (contentType.includes('application/json')) {
      try {
        const errJson = (await response.json()) as Record<string, unknown>;
        if (typeof errJson.error_code === 'string') errorCode = errJson.error_code;
        if (typeof errJson.message === 'string') message = errJson.message;
        else if (typeof errJson.detail === 'string') message = errJson.detail;
        details = errJson.details;
      } catch {
        // ignore JSON parse failure
      }
    }
    throw new ApiClientError(response.status, errorCode, message, details);
  }
  if (contentType.includes('application/json')) {
    return (await response.json()) as T;
  }
  return (await response.text()) as unknown as T;
}

export async function apiFetchBlob(path: string): Promise<{ blob: Blob; contentType: string }> {
  const url = buildApiUrl(path);
  const response = await fetch(url, { credentials: 'include' });
  if (!response.ok) {
    await parseResponse(response);
  }
  return {
    blob: await response.blob(),
    contentType: response.headers.get('content-type') ?? 'application/octet-stream',
  };
}

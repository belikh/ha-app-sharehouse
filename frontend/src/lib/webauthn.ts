/**
 * WebAuthn Base64URL <-> ArrayBuffer conversion utilities for FIDO2 Passkey flows.
 */

export function base64UrlToArrayBuffer(base64url: string): ArrayBuffer {
  const normalized = base64url.replace(/-/g, '+').replace(/_/g, '/');
  const padding = normalized.length % 4 === 0 ? '' : '='.repeat(4 - (normalized.length % 4));
  const binary = atob(normalized + padding);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i += 1) {
    bytes[i] = binary.charCodeAt(i);
  }
  return bytes.buffer;
}

export function arrayBufferToBase64Url(buffer: ArrayBuffer): string {
  const bytes = new Uint8Array(buffer);
  let binary = '';
  for (let i = 0; i < bytes.byteLength; i += 1) {
    binary += String.fromCharCode(bytes[i]);
  }
  return btoa(binary).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
}

export interface RawWebAuthnRequestOptions {
  challenge: string;
  rpId?: string;
  timeout?: number;
  userVerification?: UserVerificationRequirement;
  allowCredentials?: Array<{
    id: string;
    type: PublicKeyCredentialType;
    transports?: AuthenticatorTransport[];
  }>;
}

export function toPublicKeyRequestOptions(
  raw: RawWebAuthnRequestOptions
): PublicKeyCredentialRequestOptions {
  return {
    challenge: base64UrlToArrayBuffer(raw.challenge),
    rpId: raw.rpId,
    timeout: raw.timeout,
    userVerification: raw.userVerification,
    allowCredentials: raw.allowCredentials?.map((c) => ({
      ...c,
      id: base64UrlToArrayBuffer(c.id),
    })),
  };
}

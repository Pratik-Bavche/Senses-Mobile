import { PairingSession } from './types';

function randomHex(length: number): string {
  let out = '';
  const chars = '0123456789abcdef';
  for (let i = 0; i < length; i += 1) {
    out += chars[Math.floor(Math.random() * chars.length)];
  }
  return out;
}

export function generateId(prefix: string): string {
  const globalCrypto = (globalThis as { crypto?: { randomUUID?: () => string } }).crypto;
  if (globalCrypto && typeof globalCrypto.randomUUID === 'function') {
    return `${prefix}-${globalCrypto.randomUUID()}`;
  }
  return `${prefix}-${randomHex(8)}-${randomHex(4)}-4${randomHex(3)}-${randomHex(4)}-${randomHex(12)}`;
}

export function normalizeBackendUrl(rawUrl: string): string {
  const trimmed = rawUrl.trim().replace(/\/+$/, '');
  if (!/^https?:\/\/.+/i.test(trimmed)) {
    throw new Error('Backend URL must start with http:// or https://');
  }
  return trimmed;
}

export function deriveMobileWsUrl(backendHttpUrl: string): string {
  const normalized = normalizeBackendUrl(backendHttpUrl);
  if (normalized.toLowerCase().startsWith('https://')) {
    return `wss://${normalized.slice(8)}/ws/mobile`;
  }
  return `ws://${normalized.slice(7)}/ws/mobile`;
}

async function parseErrorDetail(response: Response): Promise<string> {
  try {
    const body = (await response.json()) as {
      detail?: string | { code?: string; message?: string };
    };
    if (typeof body.detail === 'string') {
      return body.detail;
    }
    if (body.detail && typeof body.detail.message === 'string') {
      return body.detail.message;
    }
  } catch {
    // Fall back to HTTP status text below.
  }
  return `Request failed with HTTP ${response.status}`;
}

export async function claimPairingCode(params: {
  backendUrl: string;
  pairingCode: string;
  mobileId: string;
  deviceName?: string;
}): Promise<PairingSession> {
  const normalizedUrl = normalizeBackendUrl(params.backendUrl);
  const cleanedCode = params.pairingCode.trim().toUpperCase().replace(/[-\s]/g, '');
  if (cleanedCode.length < 4) {
    throw new Error('Enter the pairing code displayed by the laptop agent.');
  }

  let response: Response;
  try {
    response = await fetch(`${normalizedUrl}/api/pair/claim`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        pairing_code: cleanedCode,
        mobile_id: params.mobileId,
        device_name: params.deviceName ?? 'SENSES Mobile',
      }),
    });
  } catch (err) {
    const reason = err instanceof Error ? err.message : 'Network error';
    throw new Error(`Cannot reach backend at ${normalizedUrl}: ${reason}`);
  }

  if (!response.ok) {
    throw new Error(await parseErrorDetail(response));
  }

  const data = (await response.json()) as {
    pair_id: string;
    laptop_id: string;
    laptop_name: string;
    mobile_id: string;
    access_token: string;
    refresh_token: string;
    token_expires_at: number;
  };

  return {
    backendUrl: normalizedUrl,
    pairId: data.pair_id,
    laptopId: data.laptop_id,
    laptopName: data.laptop_name,
    mobileId: data.mobile_id,
    accessToken: data.access_token,
    refreshToken: data.refresh_token,
    tokenExpiresAt: data.token_expires_at,
  };
}

export async function refreshSessionToken(session: PairingSession): Promise<PairingSession> {
  const response = await fetch(`${session.backendUrl}/api/auth/refresh`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ refresh_token: session.refreshToken }),
  });

  if (!response.ok) {
    throw new Error(await parseErrorDetail(response));
  }

  const data = (await response.json()) as {
    access_token: string;
    refresh_token: string;
    token_expires_at: number;
  };

  return {
    ...session,
    accessToken: data.access_token,
    refreshToken: data.refresh_token,
    tokenExpiresAt: data.token_expires_at,
  };
}

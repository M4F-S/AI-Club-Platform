import { HubClient } from '../api/client';
import {
  HubApiError,
  type DeviceSession,
  type LoginRequest,
  type MeResponse,
} from '../api/types';

const SERVER_URL_STORAGE_KEY = 'agent-hub.server-url';

function readStoredServerUrl(): string {
  try {
    if (typeof globalThis.localStorage !== 'undefined') {
      return globalThis.localStorage.getItem(SERVER_URL_STORAGE_KEY) ?? '';
    }
  } catch {
    // Storage unavailable (private mode / sandbox).
  }
  return '';
}

function writeStoredServerUrl(url: string): void {
  try {
    if (typeof globalThis.localStorage !== 'undefined') {
      if (url) {
        globalThis.localStorage.setItem(SERVER_URL_STORAGE_KEY, url);
      } else {
        globalThis.localStorage.removeItem(SERVER_URL_STORAGE_KEY);
      }
    }
  } catch {
    // Ignore storage write errors.
  }
}

function base64UrlToArrayBuffer(value: string): ArrayBuffer {
  const padded = value.replace(/-/g, '+').replace(/_/g, '/');
  const padLen = (4 - (padded.length % 4)) % 4;
  const binary = atob(padded + '='.repeat(padLen));
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i++) {
    bytes[i] = binary.charCodeAt(i);
  }
  return bytes.buffer;
}

function arrayBufferToBase64Url(buffer: ArrayBuffer): string {
  const bytes = new Uint8Array(buffer);
  let binary = '';
  for (let i = 0; i < bytes.length; i++) {
    binary += String.fromCharCode(bytes[i]);
  }
  return btoa(binary).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
}

function normalizePublicKeyRequestOptions(
  raw: Record<string, unknown>,
): PublicKeyCredentialRequestOptions {
  const challenge =
    typeof raw.challenge === 'string'
      ? base64UrlToArrayBuffer(raw.challenge)
      : (raw.challenge as BufferSource);

  const allowCredentials = Array.isArray(raw.allowCredentials)
    ? raw.allowCredentials.map((cred) => {
        const item = cred as Record<string, unknown>;
        return {
          ...item,
          type: (item.type as PublicKeyCredentialType) || 'public-key',
          id:
            typeof item.id === 'string'
              ? base64UrlToArrayBuffer(item.id)
              : (item.id as BufferSource),
        } as PublicKeyCredentialDescriptor;
      })
    : undefined;

  return {
    ...(raw as unknown as PublicKeyCredentialRequestOptions),
    challenge,
    allowCredentials,
  };
}

function serializeAssertionCredential(credential: PublicKeyCredential): Record<string, unknown> {
  const response = credential.response as AuthenticatorAssertionResponse;
  return {
    id: credential.id,
    rawId: arrayBufferToBase64Url(credential.rawId),
    type: credential.type,
    authenticatorAttachment: credential.authenticatorAttachment ?? undefined,
    response: {
      clientDataJSON: arrayBufferToBase64Url(response.clientDataJSON),
      authenticatorData: arrayBufferToBase64Url(response.authenticatorData),
      signature: arrayBufferToBase64Url(response.signature),
      userHandle: response.userHandle ? arrayBufferToBase64Url(response.userHandle) : null,
    },
  };
}

function normalizePublicKeyCreationOptions(
  raw: Record<string, unknown>,
): PublicKeyCredentialCreationOptions {
  const challenge =
    typeof raw.challenge === 'string'
      ? base64UrlToArrayBuffer(raw.challenge)
      : (raw.challenge as BufferSource);

  const rawUser = (raw.user ?? {}) as Record<string, unknown>;
  const userId =
    typeof rawUser.id === 'string'
      ? base64UrlToArrayBuffer(rawUser.id)
      : (rawUser.id as BufferSource);

  const excludeCredentials = Array.isArray(raw.excludeCredentials)
    ? raw.excludeCredentials.map((cred) => {
        const item = cred as Record<string, unknown>;
        return {
          ...item,
          type: (item.type as PublicKeyCredentialType) || 'public-key',
          id:
            typeof item.id === 'string'
              ? base64UrlToArrayBuffer(item.id)
              : (item.id as BufferSource),
        } as PublicKeyCredentialDescriptor;
      })
    : undefined;

  return {
    ...(raw as unknown as PublicKeyCredentialCreationOptions),
    challenge,
    user: {
      ...(rawUser as unknown as PublicKeyCredentialUserEntity),
      id: userId,
    },
    excludeCredentials,
  };
}

function serializeAttestationCredential(credential: PublicKeyCredential): Record<string, unknown> {
  const response = credential.response as AuthenticatorAttestationResponse;
  const transports =
    typeof response.getTransports === 'function' ? response.getTransports() : [];
  return {
    id: credential.id,
    rawId: arrayBufferToBase64Url(credential.rawId),
    type: credential.type,
    authenticatorAttachment: credential.authenticatorAttachment ?? undefined,
    response: {
      clientDataJSON: arrayBufferToBase64Url(response.clientDataJSON),
      attestationObject: arrayBufferToBase64Url(response.attestationObject),
      transports,
    },
  };
}

function formatAuthError(err: unknown): string {
  if (err instanceof HubApiError) {
    if (err.status === 429 && err.retryAfter) {
      return `Too many attempts. Try again in ${err.retryAfter}s.`;
    }
    return err.detail || `Authentication failed (${err.status})`;
  }
  if (err instanceof Error) {
    return err.message;
  }
  return 'Authentication failed.';
}

export class AuthStore {
  readonly client: HubClient;

  user = $state<MeResponse | null>(null);
  authenticated = $state<boolean>(false);
  loading = $state<boolean>(false);
  initializing = $state<boolean>(true);
  demoMode = $state<boolean>(false);
  error = $state<string | null>(null);
  serverUrl = $state<string>('');
  devices = $state<DeviceSession[]>([]);

  stepUpValid = $derived(Boolean(this.user?.step_up_valid));

  constructor(client?: HubClient) {
    this.client = client ?? new HubClient();
    const storedUrl = readStoredServerUrl();
    if (storedUrl && !this.client.getBaseUrl()) {
      this.serverUrl = storedUrl;
      this.client.setBaseUrl(storedUrl);
    } else {
      this.serverUrl = this.client.getBaseUrl();
    }
    this.demoMode = this.client.isDemoMode();
  }

  setServerUrl(url: string): void {
    const trimmed = url.trim().replace(/\/+$/, '');
    this.serverUrl = trimmed;
    this.client.setBaseUrl(trimmed);
    writeStoredServerUrl(trimmed);
  }

  clearError(): void {
    this.error = null;
  }

  async checkSession(): Promise<boolean> {
    this.initializing = true;
    this.error = null;
    try {
      const me = await this.client.me();
      this.user = me;
      this.authenticated = true;
      this.demoMode = this.client.isDemoMode();
      return true;
    } catch {
      this.user = null;
      this.authenticated = false;
      return false;
    } finally {
      this.initializing = false;
    }
  }

  async login(req: LoginRequest): Promise<boolean> {
    this.loading = true;
    this.error = null;
    try {
      this.client.enableDemoMode(false);
      this.demoMode = false;
      const loginRes = await this.client.login(req);
      try {
        const me = await this.client.me();
        this.user = me;
      } catch {
        this.user = {
          user_id: loginRes.user_id,
          username: loginRes.username,
          auth_mode: loginRes.auth_mode,
          session_id: loginRes.session_id,
          csrf_token: loginRes.csrf_token ?? null,
          last_mfa_at: Math.floor(Date.now() / 1000),
          step_up_valid: Boolean(req.totp_code),
        };
      }
      this.authenticated = true;
      return true;
    } catch (err) {
      this.error = formatAuthError(err);
      this.authenticated = false;
      return false;
    } finally {
      this.loading = false;
    }
  }

  async loginWithPasskey(username = ''): Promise<boolean> {
    this.loading = true;
    this.error = null;
    try {
      if (
        typeof navigator === 'undefined' ||
        !navigator.credentials ||
        typeof navigator.credentials.get !== 'function'
      ) {
        throw new Error('Passkeys (WebAuthn) are not supported in this browser.');
      }

      this.client.enableDemoMode(false);
      this.demoMode = false;

      const optionsRes = await this.client.passkeyLoginOptions(username.trim());
      const publicKey = normalizePublicKeyRequestOptions(optionsRes.options);
      const rawCredential = await navigator.credentials.get({ publicKey });

      if (!rawCredential || !(rawCredential instanceof PublicKeyCredential)) {
        throw new Error('Passkey sign-in was cancelled.');
      }

      const serialized = serializeAssertionCredential(rawCredential);
      const loginRes = await this.client.passkeyLoginVerify(
        optionsRes.challenge_id,
        serialized,
        typeof navigator !== 'undefined' ? navigator.platform || 'Passkey' : 'Passkey',
      );

      try {
        this.user = await this.client.me();
      } catch {
        this.user = {
          user_id: loginRes.user_id,
          username: loginRes.username,
          auth_mode: loginRes.auth_mode,
          session_id: loginRes.session_id,
          csrf_token: loginRes.csrf_token ?? null,
          last_mfa_at: Math.floor(Date.now() / 1000),
          step_up_valid: true,
        };
      }
      this.authenticated = true;
      return true;
    } catch (err) {
      this.error = formatAuthError(err);
      this.authenticated = false;
      return false;
    } finally {
      this.loading = false;
    }
  }

  async enterDemoMode(): Promise<void> {
    this.loading = true;
    this.error = null;
    try {
      this.client.enableDemoMode(true);
      this.demoMode = true;
      await this.client.login({ username: 'demo-operator', password: '' });
      this.user = await this.client.me();
      this.authenticated = true;
    } catch (err) {
      this.error = formatAuthError(err);
      this.authenticated = false;
    } finally {
      this.loading = false;
      this.initializing = false;
    }
  }

  async stepUp(totpCode: string): Promise<boolean> {
    this.error = null;
    try {
      const res = await this.client.stepUp(totpCode.trim());
      if (res.ok && this.user) {
        this.user = {
          ...this.user,
          last_mfa_at: res.last_mfa_at,
          step_up_valid: true,
        };
      }
      return res.ok;
    } catch (err) {
      this.error = formatAuthError(err);
      return false;
    }
  }

  async loadDevices(): Promise<DeviceSession[]> {
    const res = await this.client.listDevices();
    this.devices = res.devices;
    return res.devices;
  }

  async revokeDevice(sessionId: string): Promise<void> {
    await this.client.revokeDevice(sessionId);
    this.devices = this.devices.filter((d) => d.session_id !== sessionId);
  }

  async registerPasskey(
    deviceName = 'Browser Passkey',
  ): Promise<{ ok: boolean; stepUpRequired?: boolean; detail: string }> {
    this.error = null;
    if (this.demoMode) {
      return {
        ok: true,
        detail: `Demo Mode: simulated passkey registration for "${deviceName}".`,
      };
    }
    if (
      typeof navigator === 'undefined' ||
      !navigator.credentials ||
      typeof navigator.credentials.create !== 'function'
    ) {
      return {
        ok: false,
        detail: 'Passkeys (WebAuthn) are not supported in this browser.',
      };
    }
    try {
      const optionsRes = await this.client.passkeyRegisterOptions();
      const publicKey = normalizePublicKeyCreationOptions(optionsRes.options);
      const rawCredential = await navigator.credentials.create({ publicKey });
      if (!rawCredential || !(rawCredential instanceof PublicKeyCredential)) {
        return { ok: false, detail: 'Passkey registration was cancelled.' };
      }
      const serialized = serializeAttestationCredential(rawCredential);
      const verifyRes = await this.client.passkeyRegisterVerify(
        optionsRes.challenge_id,
        serialized,
        deviceName.trim() || 'Passkey',
      );
      return {
        ok: verifyRes.ok,
        detail: verifyRes.ok
          ? `Passkey registered (${verifyRes.credential_id.slice(0, 12)}…).`
          : 'Passkey registration failed.',
      };
    } catch (err) {
      if (err instanceof HubApiError && err.status === 403 && /step[- ]?up|mfa/i.test(err.detail)) {
        return {
          ok: false,
          stepUpRequired: true,
          detail: 'Step-up MFA verification required to register a passkey.',
        };
      }
      const detail = formatAuthError(err);
      this.error = detail;
      return { ok: false, detail };
    }
  }

  async logout(): Promise<void> {
    this.loading = true;
    this.error = null;
    try {
      await this.client.logout();
    } catch {
      // Clear local auth state even if network logout fails.
    } finally {
      this.client.enableDemoMode(false);
      this.demoMode = false;
      this.user = null;
      this.authenticated = false;
      this.devices = [];
      this.loading = false;
    }
  }
}

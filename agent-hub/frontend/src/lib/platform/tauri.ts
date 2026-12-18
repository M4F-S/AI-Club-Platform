import type {
  AudioRecordingHandle,
  AudioRecordingOptions,
  HapticStyle,
  PlatformAdapter,
  PushRegistrationResult,
  TokenStore,
} from './types';
import { detectSupportedAudioMime, startBrowserAudioRecording } from './web';

interface TauriInternals {
  invoke?: <T = unknown>(cmd: string, args?: Record<string, unknown>) => Promise<T>;
}

const KEYCHAIN_ACCOUNT = 'agent_hub_bearer_token';

function getTauriInternals(): TauriInternals | null {
  const raw = (globalThis as { __TAURI_INTERNALS__?: TauriInternals }).__TAURI_INTERNALS__;
  return raw && typeof raw === 'object' ? raw : null;
}

class TauriKeychainTokenStore implements TokenStore {
  private memoryFallback: string | null = null;

  async getToken(): Promise<string | null> {
    const tauri = getTauriInternals();
    if (tauri?.invoke) {
      try {
        const result = await tauri.invoke<string | null>('get_secure_token', {
          key: KEYCHAIN_ACCOUNT,
        });
        if (typeof result === 'string' && result.length > 0) {
          this.memoryFallback = result;
          return result;
        }
      } catch {
        // Fall back to in-memory token if native keychain command is unavailable.
      }
    }
    return this.memoryFallback;
  }

  async setToken(token: string): Promise<void> {
    this.memoryFallback = token;
    const tauri = getTauriInternals();
    if (tauri?.invoke) {
      try {
        await tauri.invoke('set_secure_token', { key: KEYCHAIN_ACCOUNT, value: token });
      } catch {
        // Keep in-memory token active for the current desktop session.
      }
    }
  }

  async clearToken(): Promise<void> {
    this.memoryFallback = null;
    const tauri = getTauriInternals();
    if (tauri?.invoke) {
      try {
        await tauri.invoke('clear_secure_token', { key: KEYCHAIN_ACCOUNT });
      } catch {
        // Ignore keychain clear errors if entry was absent.
      }
    }
  }
}

export class TauriPlatformAdapter implements PlatformAdapter {
  readonly kind = 'tauri' as const;
  readonly isNative = true;
  readonly tokenStore: TokenStore = new TauriKeychainTokenStore();

  getSupportedAudioMime(): string {
    return detectSupportedAudioMime();
  }

  recordAudio(options?: AudioRecordingOptions): Promise<AudioRecordingHandle> {
    return startBrowserAudioRecording(options);
  }

  async registerPush(): Promise<PushRegistrationResult> {
    if (typeof globalThis.Notification !== 'undefined') {
      const permission = await globalThis.Notification.requestPermission();
      return {
        supported: true,
        platform: 'tauri',
        subscribed: permission === 'granted',
        reason: permission === 'granted' ? undefined : `Desktop notification permission ${permission}`,
      };
    }
    return {
      supported: false,
      platform: 'tauri',
      subscribed: false,
      reason: 'Desktop notification API is unavailable',
    };
  }

  async hapticTap(_style?: HapticStyle): Promise<void> {
    // Desktop shell has no haptic motor.
  }
}

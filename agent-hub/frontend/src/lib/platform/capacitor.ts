import type {
  AudioRecordingHandle,
  AudioRecordingOptions,
  HapticStyle,
  PlatformAdapter,
  PushRegistrationResult,
  TokenStore,
} from './types';
import { detectSupportedAudioMime, startBrowserAudioRecording } from './web';

interface CapacitorSecureStorage {
  get(opts: { key: string }): Promise<{ value?: string | null }>;
  set(opts: { key: string; value: string }): Promise<void>;
  remove(opts: { key: string }): Promise<void>;
}

interface CapacitorHaptics {
  impact(opts: { style: 'LIGHT' | 'MEDIUM' | 'HEAVY' }): Promise<void>;
}

interface CapacitorPushNotifications {
  requestPermissions(): Promise<{ receive: string }>;
  register(): Promise<void>;
}

interface CapacitorGlobal {
  isNativePlatform?: () => boolean;
  Plugins?: {
    SecureStoragePlugin?: CapacitorSecureStorage;
    Haptics?: CapacitorHaptics;
    PushNotifications?: CapacitorPushNotifications;
  };
}

const SECURE_TOKEN_KEY = 'agent_hub_bearer_token';

function getCapacitor(): CapacitorGlobal | null {
  const cap = (globalThis as { Capacitor?: CapacitorGlobal }).Capacitor;
  return cap && typeof cap === 'object' ? cap : null;
}

class CapacitorTokenStore implements TokenStore {
  private memoryFallback: string | null = null;

  private getPlugin(): CapacitorSecureStorage | null {
    const plugins = getCapacitor()?.Plugins;
    // Never fall back to unencrypted Preferences (NSUserDefaults / SharedPreferences) for bearer tokens.
    return plugins?.SecureStoragePlugin ?? null;
  }

  async getToken(): Promise<string | null> {
    const plugin = this.getPlugin();
    if (plugin) {
      try {
        const res = await plugin.get({ key: SECURE_TOKEN_KEY });
        if (res?.value) {
          this.memoryFallback = res.value;
          return res.value;
        }
      } catch {
        // Fall back to in-memory token.
      }
    }
    return this.memoryFallback;
  }

  async setToken(token: string): Promise<void> {
    this.memoryFallback = token;
    const plugin = this.getPlugin();
    if (plugin) {
      try {
        await plugin.set({ key: SECURE_TOKEN_KEY, value: token });
      } catch {
        // Keep in-memory token active for the session.
      }
    }
  }

  async clearToken(): Promise<void> {
    this.memoryFallback = null;
    const plugin = this.getPlugin();
    if (plugin) {
      try {
        await plugin.remove({ key: SECURE_TOKEN_KEY });
      } catch {
        // Ignore missing key errors.
      }
    }
  }
}

export class CapacitorPlatformAdapter implements PlatformAdapter {
  readonly kind = 'capacitor' as const;
  readonly isNative = true;
  readonly tokenStore: TokenStore = new CapacitorTokenStore();

  getSupportedAudioMime(): string {
    return detectSupportedAudioMime();
  }

  recordAudio(options?: AudioRecordingOptions): Promise<AudioRecordingHandle> {
    return startBrowserAudioRecording(options);
  }

  async registerPush(): Promise<PushRegistrationResult> {
    const push = getCapacitor()?.Plugins?.PushNotifications;
    if (!push) {
      return {
        supported: false,
        platform: 'capacitor',
        subscribed: false,
        reason: 'Capacitor PushNotifications plugin is not installed',
      };
    }
    const perm = await push.requestPermissions();
    if (perm.receive !== 'granted') {
      return {
        supported: true,
        platform: 'capacitor',
        subscribed: false,
        reason: `Push permission ${perm.receive}`,
      };
    }
    await push.register();
    return {
      supported: true,
      platform: 'capacitor',
      subscribed: true,
    };
  }

  async hapticTap(style: HapticStyle = 'light'): Promise<void> {
    const haptics = getCapacitor()?.Plugins?.Haptics;
    if (haptics) {
      const mapped = style === 'heavy' ? 'HEAVY' : style === 'medium' ? 'MEDIUM' : 'LIGHT';
      try {
        await haptics.impact({ style: mapped });
        return;
      } catch {
        // Fallback to web vibrate below.
      }
    }
    try {
      globalThis.navigator?.vibrate?.(style === 'heavy' ? 25 : 10);
    } catch {
      // Best-effort haptics.
    }
  }
}

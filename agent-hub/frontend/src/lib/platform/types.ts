export type PlatformKind = 'web' | 'tauri' | 'capacitor';

export type HapticStyle = 'light' | 'medium' | 'heavy';

export interface TokenStore {
  getToken(): Promise<string | null>;
  setToken(token: string): Promise<void>;
  clearToken(): Promise<void>;
}

export interface AudioRecordingOptions {
  maxDurationMs?: number;
  mimeType?: string;
}

export interface AudioRecordingResult {
  blob: Blob;
  mimeType: string;
  durationMs: number;
  filename: string;
}

export interface AudioRecordingHandle {
  readonly mimeType: string;
  readonly startedAt: number;
  stop(): Promise<AudioRecordingResult>;
  cancel(): void;
}

export interface PushRegistrationResult {
  supported: boolean;
  platform: PlatformKind;
  subscribed: boolean;
  endpoint?: string;
  p256dh?: string;
  auth?: string;
  nativeToken?: string;
  reason?: string;
}

export interface PlatformAdapter {
  readonly kind: PlatformKind;
  readonly isNative: boolean;
  readonly tokenStore: TokenStore;
  getSupportedAudioMime(): string;
  recordAudio(options?: AudioRecordingOptions): Promise<AudioRecordingHandle>;
  registerPush(vapidPublicKey?: string): Promise<PushRegistrationResult>;
  hapticTap(style?: HapticStyle): Promise<void>;
}

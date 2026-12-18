import type {
  AudioRecordingHandle,
  AudioRecordingOptions,
  AudioRecordingResult,
  HapticStyle,
  PlatformAdapter,
  PushRegistrationResult,
  TokenStore,
} from './types';

const AUDIO_MIME_CANDIDATES: readonly string[] = [
  'audio/webm;codecs=opus',
  'audio/webm',
  'audio/mp4',
  'audio/mp4;codecs=mp4a.40.2',
  'audio/ogg;codecs=opus',
];

export function detectSupportedAudioMime(): string {
  const recorder = (globalThis as { MediaRecorder?: typeof MediaRecorder }).MediaRecorder;
  if (!recorder || typeof recorder.isTypeSupported !== 'function') {
    return '';
  }
  for (const candidate of AUDIO_MIME_CANDIDATES) {
    try {
      if (recorder.isTypeSupported(candidate)) {
        return candidate;
      }
    } catch {
      // Ignore browser-specific MIME probe exceptions and try next candidate.
    }
  }
  return '';
}

function extensionForAudioMime(mimeType: string): string {
  const lower = mimeType.toLowerCase();
  if (lower.includes('mp4') || lower.includes('m4a')) return 'm4a';
  if (lower.includes('ogg')) return 'ogg';
  if (lower.includes('wav')) return 'wav';
  return 'webm';
}

export async function startBrowserAudioRecording(
  options: AudioRecordingOptions = {},
): Promise<AudioRecordingHandle> {
  const mediaDevices = globalThis.navigator?.mediaDevices;
  if (!mediaDevices || typeof mediaDevices.getUserMedia !== 'function') {
    throw new Error('Microphone capture is not supported in this browser');
  }
  const RecorderCtor = (globalThis as { MediaRecorder?: typeof MediaRecorder }).MediaRecorder;
  if (!RecorderCtor) {
    throw new Error('MediaRecorder is unavailable in this environment');
  }

  const stream = await mediaDevices.getUserMedia({ audio: true });
  const chosenMime = options.mimeType ?? detectSupportedAudioMime();
  const recorder = chosenMime
    ? new RecorderCtor(stream, { mimeType: chosenMime })
    : new RecorderCtor(stream);

  const chunks: BlobPart[] = [];
  const startedAt = Date.now();
  let stopped = false;
  let cancelled = false;
  let autoStopTimer: ReturnType<typeof setTimeout> | null = null;

  const stopTracks = (): void => {
    if (autoStopTimer !== null) {
      clearTimeout(autoStopTimer);
      autoStopTimer = null;
    }
    for (const track of stream.getTracks()) {
      track.stop();
    }
  };

  recorder.ondataavailable = (ev: BlobEvent) => {
    if (ev.data && ev.data.size > 0) {
      chunks.push(ev.data);
    }
  };

  const stopPromiseFactory = (): Promise<AudioRecordingResult> =>
    new Promise<AudioRecordingResult>((resolve, reject) => {
      if (cancelled) {
        reject(new Error('Audio recording was cancelled'));
        return;
      }

      const finish = (): void => {
        stopTracks();
        const finalMime = recorder.mimeType || chosenMime || 'audio/webm';
        const blob = new Blob(chunks, { type: finalMime });
        const ext = extensionForAudioMime(finalMime);
        resolve({
          blob,
          mimeType: finalMime,
          durationMs: Math.max(0, Date.now() - startedAt),
          filename: `voice-${startedAt}.${ext}`,
        });
      };

      if (stopped && recorder.state === 'inactive') {
        finish();
        return;
      }

      recorder.onstop = () => finish();
      recorder.onerror = () => {
        stopTracks();
        reject(new Error('Audio recording failed'));
      };

      stopped = true;
      if (recorder.state !== 'inactive') {
        recorder.stop();
      } else {
        finish();
      }
    });

  recorder.start(250);

  if (options.maxDurationMs && options.maxDurationMs > 0) {
    autoStopTimer = setTimeout(() => {
      if (!stopped && !cancelled && recorder.state !== 'inactive') {
        stopped = true;
        recorder.stop();
      }
    }, options.maxDurationMs);
  }

  return {
    mimeType: recorder.mimeType || chosenMime || 'audio/webm',
    startedAt,
    stop: stopPromiseFactory,
    cancel(): void {
      cancelled = true;
      stopped = true;
      if (recorder.state !== 'inactive') {
        try {
          recorder.stop();
        } catch {
          // Ignore stop errors during cancel.
        }
      }
      stopTracks();
    },
  };
}

function base64UrlToUint8Array(base64Url: string): Uint8Array<ArrayBuffer> {
  const padding = '='.repeat((4 - (base64Url.length % 4)) % 4);
  const base64 = (base64Url + padding).replace(/-/g, '+').replace(/_/g, '/');
  const raw = atob(base64);
  const buffer = new ArrayBuffer(raw.length);
  const output = new Uint8Array(buffer);
  for (let i = 0; i < raw.length; i += 1) {
    output[i] = raw.charCodeAt(i);
  }
  return output;
}

function arrayBufferToBase64Url(buf: ArrayBuffer | null): string {
  if (!buf) return '';
  const bytes = new Uint8Array(buf);
  let binary = '';
  for (let i = 0; i < bytes.length; i += 1) {
    binary += String.fromCharCode(bytes[i]);
  }
  return btoa(binary).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
}

/**
 * Browser sessions rely on HttpOnly cookies + X-CSRF-Token; never persist raw
 * bearer tokens into localStorage/sessionStorage on web.
 */
const webCookieTokenStore: TokenStore = {
  async getToken(): Promise<string | null> {
    return null;
  },
  async setToken(_token: string): Promise<void> {
    // No-op for cookie-authenticated browser shell.
  },
  async clearToken(): Promise<void> {
    // No-op for cookie-authenticated browser shell.
  },
};

export class WebPlatformAdapter implements PlatformAdapter {
  readonly kind = 'web' as const;
  readonly isNative = false;
  readonly tokenStore: TokenStore = webCookieTokenStore;

  getSupportedAudioMime(): string {
    return detectSupportedAudioMime();
  }

  recordAudio(options?: AudioRecordingOptions): Promise<AudioRecordingHandle> {
    return startBrowserAudioRecording(options);
  }

  async registerPush(vapidPublicKey?: string): Promise<PushRegistrationResult> {
    if (
      typeof globalThis.navigator === 'undefined' ||
      !('serviceWorker' in globalThis.navigator) ||
      typeof globalThis.PushManager === 'undefined' ||
      typeof globalThis.Notification === 'undefined'
    ) {
      return {
        supported: false,
        platform: 'web',
        subscribed: false,
        reason: 'Web Push API is unavailable in this browser',
      };
    }

    if (!vapidPublicKey || !vapidPublicKey.trim()) {
      return {
        supported: true,
        platform: 'web',
        subscribed: false,
        reason: 'VAPID public key is not configured',
      };
    }

    const permission = await globalThis.Notification.requestPermission();
    if (permission !== 'granted') {
      return {
        supported: true,
        platform: 'web',
        subscribed: false,
        reason: `Notification permission ${permission}`,
      };
    }

    const registration = await globalThis.navigator.serviceWorker.ready;
    const existing = await registration.pushManager.getSubscription();
    const subscription =
      existing ??
      (await registration.pushManager.subscribe({
        userVisibleOnly: true,
        applicationServerKey: base64UrlToUint8Array(vapidPublicKey.trim()),
      }));

    return {
      supported: true,
      platform: 'web',
      subscribed: true,
      endpoint: subscription.endpoint,
      p256dh: arrayBufferToBase64Url(subscription.getKey('p256dh')),
      auth: arrayBufferToBase64Url(subscription.getKey('auth')),
    };
  }

  async hapticTap(style: HapticStyle = 'light'): Promise<void> {
    const duration = style === 'heavy' ? 28 : style === 'medium' ? 16 : 8;
    try {
      globalThis.navigator?.vibrate?.(duration);
    } catch {
      // Vibration is best-effort.
    }
  }
}

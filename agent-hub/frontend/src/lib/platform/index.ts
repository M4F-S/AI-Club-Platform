import { CapacitorPlatformAdapter } from './capacitor';
import { TauriPlatformAdapter } from './tauri';
import type { PlatformAdapter, PlatformKind } from './types';
import { WebPlatformAdapter } from './web';

interface RuntimeGlobals {
  __TAURI_INTERNALS__?: unknown;
  Capacitor?: {
    isNativePlatform?: () => boolean;
  };
}

let cachedAdapter: PlatformAdapter | null = null;
let cachedKind: PlatformKind | null = null;

export function detectPlatformKind(globals: RuntimeGlobals = globalThis as RuntimeGlobals): PlatformKind {
  if (globals.__TAURI_INTERNALS__) {
    return 'tauri';
  }
  if (typeof globals.Capacitor?.isNativePlatform === 'function' && globals.Capacitor.isNativePlatform()) {
    return 'capacitor';
  }
  return 'web';
}

export function createPlatformAdapter(kind: PlatformKind = detectPlatformKind()): PlatformAdapter {
  switch (kind) {
    case 'tauri':
      return new TauriPlatformAdapter();
    case 'capacitor':
      return new CapacitorPlatformAdapter();
    case 'web':
    default:
      return new WebPlatformAdapter();
  }
}

export function getPlatform(): PlatformAdapter {
  const kind = detectPlatformKind();
  if (!cachedAdapter || cachedKind !== kind) {
    cachedKind = kind;
    cachedAdapter = createPlatformAdapter(kind);
  }
  return cachedAdapter;
}

export function resetPlatformCache(): void {
  cachedAdapter = null;
  cachedKind = null;
}

export { CapacitorPlatformAdapter, TauriPlatformAdapter, WebPlatformAdapter };
export type {
  AudioRecordingHandle,
  AudioRecordingOptions,
  AudioRecordingResult,
  HapticStyle,
  PlatformAdapter,
  PlatformKind,
  PushRegistrationResult,
  TokenStore,
} from './types';

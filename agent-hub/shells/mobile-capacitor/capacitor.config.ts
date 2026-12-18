export interface CapacitorConfig {
  appId: string;
  appName: string;
  webDir: string;
  server?: {
    androidScheme?: 'https' | 'http';
    iosScheme?: string;
    cleartext?: boolean;
  };
  ios?: {
    contentInset?: 'automatic' | 'scrollableAxes' | 'never' | 'always';
    backgroundColor?: string;
    preferredContentMode?: 'recommended' | 'mobile' | 'desktop';
  };
  android?: {
    backgroundColor?: string;
    allowMixedContent?: boolean;
  };
  plugins?: Record<string, Record<string, unknown>>;
}

const config: CapacitorConfig = {
  appId: 'tech.sovereign.agenthub',
  appName: 'Sovereign Agent Hub',
  webDir: '../../frontend/dist',
  server: {
    androidScheme: 'https',
    iosScheme: 'capacitor',
    cleartext: false,
  },
  ios: {
    contentInset: 'automatic',
    backgroundColor: '#0b0f17',
    preferredContentMode: 'mobile',
  },
  android: {
    backgroundColor: '#0b0f17',
    allowMixedContent: false,
  },
  plugins: {
    Keyboard: {
      resize: 'native',
      style: 'DARK',
      resizeOnFullScreen: true,
    },
    StatusBar: {
      style: 'DARK',
      backgroundColor: '#0b0f17',
    },
    PushNotifications: {
      presentationOptions: ['badge', 'sound', 'alert'],
    },
  },
};

export default config;

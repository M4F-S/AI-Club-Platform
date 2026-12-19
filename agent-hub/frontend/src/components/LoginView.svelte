<script lang="ts">
  import { ChevronDown, ChevronRight, Fingerprint, KeyRound, Server, Shield, Sparkles } from 'lucide-svelte';
  import type { AuthStore } from '../lib/stores/auth.svelte';

  interface Props {
    auth: AuthStore;
    onAuthenticated?: () => void;
  }

  let { auth, onAuthenticated }: Props = $props();

  let username = $state('');
  let password = $state('');
  let totpCode = $state('');
  let requireTotp = $state(false);
  let showServerUrl = $state(false);
  let serverUrlDraft = $state('');

  $effect(() => {
    serverUrlDraft = auth.serverUrl;
  });

  $effect(() => {
    const base = auth.serverUrl.trim().replace(/\/+$/, '');
    const url = `${base}/api/auth/config`;
    let cancelled = false;
    fetch(url, { credentials: 'include' })
      .then((res) => (res.ok ? res.json() : null))
      .then((data) => {
        if (!cancelled && data && typeof data.require_totp === 'boolean') {
          requireTotp = data.require_totp;
        }
      })
      .catch(() => {
        // Keep TOTP hidden if config endpoint is unreachable (e.g. offline demo)
      });
    return () => {
      cancelled = true;
    };
  });

  async function handleSubmit(event: SubmitEvent): Promise<void> {
    event.preventDefault();
    if (!username.trim() || !password) return;
    if (serverUrlDraft.trim() !== auth.serverUrl) {
      auth.setServerUrl(serverUrlDraft);
    }
    const ok = await auth.login({
      username: username.trim(),
      password,
      totp_code: requireTotp ? totpCode.replace(/\D/g, '').slice(0, 6) || undefined : undefined,
    });
    if (ok) {
      password = '';
      totpCode = '';
      onAuthenticated?.();
    }
  }

  async function handlePasskeySignIn(): Promise<void> {
    if (serverUrlDraft.trim() !== auth.serverUrl) {
      auth.setServerUrl(serverUrlDraft);
    }
    const ok = await auth.loginWithPasskey(username.trim());
    if (ok) {
      onAuthenticated?.();
    }
  }

  async function handleDemoMode(): Promise<void> {
    await auth.enterDemoMode();
    if (auth.authenticated) {
      onAuthenticated?.();
    }
  }

  function handleTotpInput(event: Event): void {
    const target = event.currentTarget as HTMLInputElement;
    totpCode = target.value.replace(/\D/g, '').slice(0, 6);
  }
</script>

<main class="login-shell">
  <section class="login-card" aria-labelledby="login-heading">
    <header class="login-brand">
      <div class="login-logo" aria-hidden="true">
        <Shield size={22} />
      </div>
      <div>
        <h1 id="login-heading" class="login-title">Sovereign Agent Hub</h1>
        <p class="login-subtitle">Encrypted Fleet Command Center</p>
      </div>
    </header>

    {#if auth.error}
      <div class="alert-banner" role="alert">
        <span>{auth.error}</span>
        <button
          type="button"
          class="btn btn-ghost btn-sm"
          onclick={() => auth.clearError()}
          aria-label="Dismiss error"
        >
          ×
        </button>
      </div>
    {/if}

    <form class="login-form" onsubmit={handleSubmit}>
      <div class="field-group">
        <label class="field-label" for="login-username">Username</label>
        <input
          id="login-username"
          class="field-input"
          type="text"
          autocomplete="username"
          placeholder="operator"
          bind:value={username}
          required
          disabled={auth.loading}
        />
      </div>

      <div class="field-group">
        <label class="field-label" for="login-password">Password</label>
        <input
          id="login-password"
          class="field-input"
          type="password"
          autocomplete="current-password"
          placeholder="••••••••••••"
          bind:value={password}
          required
          disabled={auth.loading}
        />
      </div>

      {#if requireTotp}
        <div class="field-group">
          <label class="field-label" for="login-totp">
            <span>6-Digit TOTP Code</span>
            <span class="mono" style="color: var(--text-muted); font-weight: 400;">MFA</span>
          </label>
          <input
            id="login-totp"
            class="field-input mono"
            type="text"
            inputmode="numeric"
            autocomplete="one-time-code"
            placeholder="000000"
            value={totpCode}
            oninput={handleTotpInput}
            disabled={auth.loading}
          />
        </div>
      {/if}

      <button
        type="button"
        class="server-url-toggle"
        aria-expanded={showServerUrl}
        onclick={() => (showServerUrl = !showServerUrl)}
      >
        {#if showServerUrl}
          <ChevronDown size={14} />
        {:else}
          <ChevronRight size={14} />
        {/if}
        <Server size={13} />
        <span>Server URL {auth.serverUrl ? `(${auth.serverUrl})` : '(default same-origin)'}</span>
      </button>

      {#if showServerUrl}
        <div class="field-group">
          <label class="field-label" for="login-server-url">Hub Base URL</label>
          <input
            id="login-server-url"
            class="field-input mono"
            type="url"
            placeholder="https://hub.example.com"
            bind:value={serverUrlDraft}
            onblur={() => auth.setServerUrl(serverUrlDraft)}
            disabled={auth.loading}
          />
        </div>
      {/if}

      <button type="submit" class="btn btn-primary" disabled={auth.loading || !username.trim() || !password}>
        <KeyRound size={15} />
        <span>{auth.loading ? 'Signing in…' : 'Sign In'}</span>
      </button>
    </form>

    <div class="login-divider">or</div>

    <div class="login-actions-row">
      <button
        type="button"
        class="btn"
        onclick={handlePasskeySignIn}
        disabled={auth.loading}
      >
        <Fingerprint size={16} />
        <span>Sign in with Passkey</span>
      </button>

      <button
        type="button"
        class="btn btn-indigo"
        onclick={handleDemoMode}
        disabled={auth.loading}
      >
        <Sparkles size={15} />
        <span>Try Offline Demo Mode</span>
      </button>
    </div>
  </section>
</main>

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
  let totpDigits = $state<string[]>(['', '', '', '', '', '']);
  let totpInputs = $state<Array<HTMLInputElement | null>>([null, null, null, null, null, null]);
  let rememberDevice = $state(true);
  let requireTotp = $state(false);
  let showServerUrl = $state(false);
  let serverUrlDraft = $state('');
  let formEl: HTMLFormElement | null = null;

  let totpCode = $derived(totpDigits.join(''));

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
      remember_device: rememberDevice,
    });
    if (ok) {
      password = '';
      totpDigits = ['', '', '', '', '', ''];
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

  function fillOtpFrom(startIndex: number, raw: string): void {
    const cleaned = raw.replace(/\D/g, '').slice(0, 6 - startIndex);
    if (!cleaned) return;
    const next = [...totpDigits];
    for (let i = 0; i < cleaned.length; i += 1) {
      next[startIndex + i] = cleaned[i];
    }
    totpDigits = next;
    const focusIdx = Math.min(5, startIndex + cleaned.length);
    totpInputs[focusIdx]?.focus();
    if (next.every((d) => d.length === 1) && username.trim() && password && !auth.loading) {
      formEl?.requestSubmit();
    }
  }

  function handleOtpInput(index: number, event: Event): void {
    const target = event.currentTarget as HTMLInputElement;
    const digits = target.value.replace(/\D/g, '');
    if (!digits) {
      const next = [...totpDigits];
      next[index] = '';
      totpDigits = next;
      return;
    }
    if (digits.length > 1) {
      fillOtpFrom(index, digits);
      return;
    }
    const next = [...totpDigits];
    next[index] = digits;
    totpDigits = next;
    if (index < 5) {
      totpInputs[index + 1]?.focus();
    } else if (next.every((d) => d.length === 1) && username.trim() && password && !auth.loading) {
      formEl?.requestSubmit();
    }
  }

  function handleOtpKeydown(index: number, event: KeyboardEvent): void {
    if (event.key === 'Backspace' && !totpDigits[index] && index > 0) {
      const next = [...totpDigits];
      next[index - 1] = '';
      totpDigits = next;
      totpInputs[index - 1]?.focus();
      event.preventDefault();
    } else if (event.key === 'ArrowLeft' && index > 0) {
      totpInputs[index - 1]?.focus();
      event.preventDefault();
    } else if (event.key === 'ArrowRight' && index < 5) {
      totpInputs[index + 1]?.focus();
      event.preventDefault();
    }
  }

  function handleOtpPaste(index: number, event: ClipboardEvent): void {
    const text = event.clipboardData?.getData('text') ?? '';
    const digits = text.replace(/\D/g, '');
    if (!digits) return;
    event.preventDefault();
    fillOtpFrom(digits.length >= 6 ? 0 : index, digits);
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

    <form class="login-form" bind:this={formEl} onsubmit={handleSubmit}>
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
          <label class="field-label" for="login-totp-0">
            <span>6-Digit TOTP Code</span>
            <span class="mono" style="color: var(--text-muted); font-weight: 400;">MFA</span>
          </label>
          <div class="otp-grid" role="group" aria-label="6-digit authenticator code">
            {#each totpDigits as digit, idx (idx)}
              <input
                id={`login-totp-${idx}`}
                bind:this={totpInputs[idx]}
                class="field-input mono otp-box"
                type="text"
                inputmode="numeric"
                autocomplete={idx === 0 ? 'one-time-code' : 'off'}
                maxlength={6}
                aria-label={`Digit ${idx + 1} of 6`}
                value={digit}
                oninput={(e) => handleOtpInput(idx, e)}
                onkeydown={(e) => handleOtpKeydown(idx, e)}
                onpaste={(e) => handleOtpPaste(idx, e)}
                disabled={auth.loading}
              />
            {/each}
          </div>
        </div>
      {/if}

      <label class="trust-device-row">
        <input
          type="checkbox"
          bind:checked={rememberDevice}
          disabled={auth.loading}
        />
        <span>Trust this device for 30 days</span>
      </label>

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

<style>
  .otp-grid {
    display: grid;
    grid-template-columns: repeat(6, minmax(0, 1fr));
    gap: 8px;
  }

  .otp-box {
    text-align: center;
    font-size: 1.05rem;
    font-weight: 600;
    padding: 10px 0;
  }

  .trust-device-row {
    display: flex;
    align-items: center;
    gap: 8px;
    font-size: 0.82rem;
    color: var(--text-secondary);
    cursor: pointer;
    user-select: none;
  }

  .trust-device-row input[type='checkbox'] {
    accent-color: var(--accent-primary);
    width: 15px;
    height: 15px;
    cursor: pointer;
  }
</style>

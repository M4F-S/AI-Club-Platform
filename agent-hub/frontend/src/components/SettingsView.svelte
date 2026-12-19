<script lang="ts">
  import Bell from 'lucide-svelte/icons/bell';
  import Check from 'lucide-svelte/icons/check';
  import Fingerprint from 'lucide-svelte/icons/fingerprint';
  import KeyRound from 'lucide-svelte/icons/key-round';
  import LogOut from 'lucide-svelte/icons/log-out';
  import RefreshCw from 'lucide-svelte/icons/refresh-cw';
  import Settings from 'lucide-svelte/icons/settings';
  import Shield from 'lucide-svelte/icons/shield';
  import Trash2 from 'lucide-svelte/icons/trash-2';
  import type { AuthStore } from '../lib/stores/auth.svelte';
  import { formatTimestamp, type OpsStore } from '../lib/stores/ops.svelte';

  interface Props {
    auth: AuthStore;
    ops: OpsStore;
    onLogout?: () => void;
  }

  let { auth, ops, onLogout }: Props = $props();

  let totpCode = $state('');
  let stepUpBusy = $state(false);
  let stepUpMessage = $state<string | null>(null);

  let passkeyLabel = $state('');
  let passkeyBusy = $state(false);
  let passkeyMessage = $state<string | null>(null);

  let loadingDevices = $state(false);
  let revokingId = $state<string | null>(null);
  let devicesError = $state<string | null>(null);

  let platformKind = $derived(auth.client.getPlatform().kind);

  $effect(() => {
    void refreshDevices();
    void ops.loadPushConfig();
  });

  async function refreshDevices(): Promise<void> {
    loadingDevices = true;
    devicesError = null;
    try {
      await auth.loadDevices();
    } catch (err) {
      devicesError = err instanceof Error ? err.message : 'Unable to load active devices.';
    } finally {
      loadingDevices = false;
    }
  }

  async function handleStepUp(event: SubmitEvent): Promise<void> {
    event.preventDefault();
    if (totpCode.length < 6) return;
    stepUpBusy = true;
    stepUpMessage = null;
    try {
      const ok = await auth.stepUp(totpCode);
      if (ok) {
        totpCode = '';
        stepUpMessage = 'Step-up MFA verified for 15 minutes.';
      } else {
        stepUpMessage = auth.error || 'TOTP verification failed.';
      }
    } finally {
      stepUpBusy = false;
    }
  }

  async function handleRegisterPasskey(): Promise<void> {
    passkeyBusy = true;
    passkeyMessage = null;
    try {
      const res = await auth.registerPasskey(passkeyLabel.trim() || 'Operator Passkey');
      passkeyMessage = res.detail;
      if (res.ok) {
        passkeyLabel = '';
      }
    } finally {
      passkeyBusy = false;
    }
  }

  async function handleTogglePush(): Promise<void> {
    if (ops.pushSubscribed) {
      await ops.disableWebPush();
    } else {
      await ops.enableWebPush();
    }
  }

  async function handleRevokeDevice(sessionId: string, isCurrent: boolean): Promise<void> {
    revokingId = sessionId;
    devicesError = null;
    try {
      await auth.revokeDevice(sessionId);
      if (isCurrent) {
        onLogout?.();
      }
    } catch (err) {
      devicesError = err instanceof Error ? err.message : 'Failed to revoke device session.';
    } finally {
      revokingId = null;
    }
  }

  function handleTotpInput(event: Event): void {
    const input = event.currentTarget as HTMLInputElement;
    totpCode = input.value.replace(/\D/g, '').slice(0, 6);
  }
</script>

<section class="ops-view" aria-label="Security, Notifications, and Device Settings">
  <header class="ops-view-header">
    <div>
      <h2 class="ops-view-title">
        <Settings size={18} />
        <span>Security &amp; Settings</span>
      </h2>
      <p class="ops-view-subtitle">
        Step-up MFA status, VAPID Web Push, Passkey registration, and active sessions
      </p>
    </div>

    {#if onLogout}
      <button type="button" class="btn btn-danger btn-sm" onclick={onLogout}>
        <LogOut size={14} />
        <span>Sign Out</span>
      </button>
    {/if}
  </header>

  <div class="settings-grid">
    <!-- TOTP Step-Up MFA Status -->
    <article class="ops-card">
      <div class="ops-card-head">
        <span class="ops-card-label">
          <Shield size={15} />
          <span>Step-Up MFA Status</span>
        </span>
        <span class={`state-pill ${auth.stepUpValid ? 'healthy' : 'paused'}`}>
          {auth.stepUpValid ? 'Active (15m window)' : 'Verification needed'}
        </span>
      </div>

      <p class="settings-desc">
        Signed in as <strong class="mono">{auth.user?.username ?? 'operator'}</strong> · mode
        <code class="mono">{auth.user?.auth_mode ?? 'cookie'}</code> · shell
        <code class="mono">{platformKind}</code>
        {#if auth.user?.last_mfa_at}
          · last MFA <span class="mono">{formatTimestamp(auth.user.last_mfa_at)}</span>
        {/if}
      </p>

      <form class="settings-inline-form" onsubmit={handleStepUp}>
        <label class="sr-only" for="settings-totp">6-digit TOTP code</label>
        <input
          id="settings-totp"
          type="text"
          class="field-input mono"
          inputmode="numeric"
          maxlength={6}
          placeholder="Enter 6-digit TOTP"
          value={totpCode}
          oninput={handleTotpInput}
          disabled={stepUpBusy}
        />
        <button
          type="submit"
          class="btn btn-primary btn-sm"
          disabled={stepUpBusy || totpCode.length < 6}
        >
          <KeyRound size={14} />
          <span>{stepUpBusy ? 'Verifying…' : 'Verify Step-Up'}</span>
        </button>
      </form>

      {#if stepUpMessage}
        <div class="settings-feedback">{stepUpMessage}</div>
      {/if}
    </article>

    <!-- VAPID Web Push Notifications -->
    <article class="ops-card">
      <div class="ops-card-head">
        <span class="ops-card-label">
          <Bell size={15} />
          <span>VAPID Web Push Alerts</span>
        </span>
        <span class={`state-pill ${ops.pushSubscribed ? 'healthy' : 'paused'}`}>
          {ops.pushSubscribed ? 'Subscribed' : 'Off'}
        </span>
      </div>

      <p class="settings-desc">
        Receive proactive cron briefings, disk/RAM warnings, and agent alerts directly on this
        device via Service Worker (<code>/sw.js</code>).
      </p>

      <div class="settings-row">
        <button
          type="button"
          class={ops.pushSubscribed ? 'btn btn-sm' : 'btn btn-primary btn-sm'}
          onclick={handleTogglePush}
          disabled={ops.pushLoading || (!ops.vapidConfigured && !auth.demoMode && !ops.pushSubscribed)}
        >
          {#if ops.pushSubscribed}
            <Bell size={14} />
            <span>{ops.pushLoading ? 'Updating…' : 'Disable Push'}</span>
          {:else}
            <Bell size={14} />
            <span>{ops.pushLoading ? 'Subscribing…' : 'Enable Push Notifications'}</span>
          {/if}
        </button>

        <span class="mono settings-meta-hint">
          {ops.vapidConfigured
            ? 'VAPID key configured'
            : auth.demoMode
              ? 'Demo Mode (simulated)'
              : 'VAPID key not set on server'}
        </span>
      </div>

      {#if ops.pushMessage}
        <div class="settings-feedback">{ops.pushMessage}</div>
      {/if}
    </article>

    <!-- Passkey Registration -->
    <article class="ops-card">
      <div class="ops-card-head">
        <span class="ops-card-label">
          <Fingerprint size={15} />
          <span>Hardware / Biometric Passkeys</span>
        </span>
        <span class="layer-tag">WebAuthn</span>
      </div>

      <p class="settings-desc">
        Register Face ID, Touch ID, or a hardware security key for phishing-resistant sign-in.
        Requires an active step-up MFA window.
      </p>

      <div class="settings-inline-form">
        <label class="sr-only" for="passkey-device-label">Passkey device label</label>
        <input
          id="passkey-device-label"
          type="text"
          class="field-input"
          placeholder="Device name (e.g. MacBook Pro Touch ID)"
          bind:value={passkeyLabel}
          disabled={passkeyBusy}
        />
        <button
          type="button"
          class="btn btn-indigo btn-sm"
          onclick={handleRegisterPasskey}
          disabled={passkeyBusy}
        >
          <Fingerprint size={14} />
          <span>{passkeyBusy ? 'Waiting…' : 'Register Passkey'}</span>
        </button>
      </div>

      {#if passkeyMessage}
        <div class="settings-feedback">{passkeyMessage}</div>
      {/if}
    </article>
  </div>

  <!-- Active Device Sessions -->
  <article class="ops-card ops-table-card">
    <div class="ops-card-head">
      <div>
        <h3 class="ops-section-title">
          Active Device Sessions ({auth.devices.length})
        </h3>
        <p class="ops-view-subtitle" style="margin: 2px 0 0;">
          Revoke any lost or unrecognized browser cookie or native bearer token immediately
        </p>
      </div>
      <button
        type="button"
        class="btn btn-sm"
        onclick={refreshDevices}
        disabled={loadingDevices}
      >
        <RefreshCw size={13} />
        <span>Refresh</span>
      </button>
    </div>

    {#if devicesError}
      <div class="alert-banner" role="alert" style="margin-top: 8px;">
        <span>{devicesError}</span>
      </div>
    {/if}

    <div class="ops-table-wrap">
      <table class="ops-table">
        <thead>
          <tr>
            <th>Device</th>
            <th>Auth Mode</th>
            <th>IP Address</th>
            <th>Last Seen</th>
            <th>Expires</th>
            <th class="action-col">Action</th>
          </tr>
        </thead>
        <tbody>
          {#each auth.devices as device (device.session_id)}
            <tr>
              <td>
                <div class="device-name-cell">
                  <span>{device.device_name || 'Unnamed Device'}</span>
                  {#if device.is_current}
                    <span class="state-pill healthy">
                      <Check size={11} /> Current
                    </span>
                  {/if}
                </div>
                <div class="mono unit-detail">{device.session_id.slice(0, 14)}…</div>
              </td>
              <td><span class="layer-tag">{device.auth_mode}</span></td>
              <td class="mono">{device.ip_address || '—'}</td>
              <td class="mono">{formatTimestamp(device.last_seen_at)}</td>
              <td class="mono">{formatTimestamp(device.expires_at)}</td>
              <td class="action-col">
                <button
                  type="button"
                  class="btn btn-sm btn-danger"
                  disabled={revokingId === device.session_id}
                  onclick={() => handleRevokeDevice(device.session_id, device.is_current)}
                >
                  <Trash2 size={12} />
                  <span>{revokingId === device.session_id ? 'Revoking…' : 'Revoke'}</span>
                </button>
              </td>
            </tr>
          {/each}
          {#if auth.devices.length === 0 && !loadingDevices}
            <tr>
              <td colspan="6" class="empty-table-cell">No active device sessions found.</td>
            </tr>
          {/if}
        </tbody>
      </table>
    </div>
  </article>
</section>

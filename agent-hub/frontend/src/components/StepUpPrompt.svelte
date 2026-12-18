<script lang="ts">
  import KeyRound from 'lucide-svelte/icons/key-round';
  import Shield from 'lucide-svelte/icons/shield';
  import type { AuthStore } from '../lib/stores/auth.svelte';

  interface Props {
    auth: AuthStore;
    promptText: string;
    submitLabel: string;
    onVerified: () => Promise<void> | void;
    onCancel: () => void;
  }

  let { auth, promptText, submitLabel, onVerified, onCancel }: Props = $props();

  let totpCode = $state('');
  let busy = $state(false);
  let error = $state<string | null>(null);

  function handleTotpInput(event: Event): void {
    const input = event.currentTarget as HTMLInputElement;
    totpCode = input.value.replace(/\D/g, '').slice(0, 6);
  }

  async function handleSubmit(event: SubmitEvent): Promise<void> {
    event.preventDefault();
    if (totpCode.length < 6) return;
    busy = true;
    error = null;
    try {
      const ok = await auth.stepUp(totpCode);
      if (!ok) {
        error = auth.error || 'Invalid TOTP code.';
        return;
      }
      totpCode = '';
      await onVerified();
    } finally {
      busy = false;
    }
  }
</script>

<form class="stepup-inline-card" onsubmit={handleSubmit}>
  <div class="stepup-inline-head">
    <Shield size={16} />
    <span>{promptText}</span>
  </div>
  {#if error}
    <div class="stepup-inline-error">{error}</div>
  {/if}
  <div class="stepup-inline-row">
    <input
      type="text"
      class="field-input mono"
      inputmode="numeric"
      maxlength={6}
      placeholder="6-digit TOTP"
      value={totpCode}
      oninput={handleTotpInput}
      disabled={busy}
      aria-label="6-digit TOTP code"
    />
    <button type="submit" class="btn btn-primary btn-sm" disabled={busy || totpCode.length < 6}>
      <KeyRound size={13} />
      <span>{busy ? 'Verifying…' : submitLabel}</span>
    </button>
    <button type="button" class="btn btn-ghost btn-sm" onclick={onCancel}>Cancel</button>
  </div>
</form>

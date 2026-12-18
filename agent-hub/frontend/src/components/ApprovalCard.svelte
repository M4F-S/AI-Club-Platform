<script lang="ts">
  import { Check, ShieldAlert, XCircle } from 'lucide-svelte';
  import type { ApprovalChoice } from '../lib/api/types';
  import type { PendingApproval } from '../lib/stores/chat.svelte';

  interface Props {
    approval: PendingApproval;
    onRespond: (choice: ApprovalChoice, totpCode?: string) => Promise<void>;
  }

  let { approval, onRespond }: Props = $props();

  let totpCode = $state('');
  let submitting = $state(false);
  let localError = $state<string | null>(null);
  let remainingSec = $state<number | null>(null);

  let formattedArgs = $derived.by(() => {
    if (typeof approval.args === 'string') return approval.args;
    try {
      return JSON.stringify(approval.args ?? {}, null, 2);
    } catch {
      return String(approval.args ?? '');
    }
  });

  $effect(() => {
    const deadline =
      typeof approval.expires_at === 'number'
        ? approval.expires_at * 1000
        : typeof approval.timeout_s === 'number'
          ? Date.now() + approval.timeout_s * 1000
          : null;

    if (!deadline) {
      remainingSec = null;
      return;
    }

    const update = () => {
      remainingSec = Math.max(0, Math.ceil((deadline - Date.now()) / 1000));
    };
    update();
    const timer = setInterval(update, 1000);
    return () => clearInterval(timer);
  });

  function handleTotpInput(event: Event): void {
    const target = event.currentTarget as HTMLInputElement;
    totpCode = target.value.replace(/\D/g, '').slice(0, 6);
  }

  let canApprove = $derived(
    !submitting && (!approval.requires_step_up || totpCode.trim().length === 6),
  );

  async function decide(choice: ApprovalChoice): Promise<void> {
    if (submitting) return;
    submitting = true;
    localError = null;
    try {
      await onRespond(choice, approval.requires_step_up ? totpCode.trim() : undefined);
      totpCode = '';
    } catch (err) {
      localError = err instanceof Error ? err.message : 'Approval request failed.';
    } finally {
      submitting = false;
    }
  }
</script>

<div class="approval-card" role="alertdialog" aria-labelledby="approval-card-title">
  <header class="approval-header">
    <div id="approval-card-title" class="approval-title">
      <ShieldAlert size={17} />
      <span>Human Approval Required · <code class="mono">{approval.tool}</code></span>
    </div>

    {#if remainingSec !== null}
      <span class="mono" style="font-size: 11.5px; color: #fcd34d;">
        Expires in {remainingSec}s
      </span>
    {/if}
  </header>

  <pre class="approval-args">{formattedArgs}</pre>

  {#if approval.requires_step_up}
    <div class="approval-stepup-row">
      <label for="approval-totp" style="font-size: 12px; color: #fde68a; font-weight: 600;">
        Step-Up 6-Digit TOTP Required:
      </label>
      <input
        id="approval-totp"
        class="field-input mono approval-totp-input"
        type="text"
        inputmode="numeric"
        autocomplete="one-time-code"
        maxlength={6}
        placeholder="000000"
        value={totpCode}
        oninput={handleTotpInput}
        disabled={submitting}
      />
    </div>
  {/if}

  {#if localError}
    <div class="alert-banner" role="alert">
      <span>{localError}</span>
    </div>
  {/if}

  <div class="approval-actions">
    <button
      type="button"
      class="btn btn-success btn-sm"
      disabled={!canApprove}
      onclick={() => decide('once')}
    >
      <Check size={14} />
      <span>Approve Once</span>
    </button>

    {#if !approval.requires_step_up}
      <button
        type="button"
        class="btn btn-sm"
        disabled={!canApprove}
        onclick={() => decide('session')}
      >
        <span>Approve Session</span>
      </button>
    {/if}

    <button
      type="button"
      class="btn btn-danger btn-sm"
      disabled={submitting}
      onclick={() => decide('deny')}
    >
      <XCircle size={14} />
      <span>Deny</span>
    </button>
  </div>
</div>

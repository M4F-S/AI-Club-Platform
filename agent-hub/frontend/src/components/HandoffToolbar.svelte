<script lang="ts">
  import { FileText, GitBranch, RefreshCcw, X } from 'lucide-svelte';
  import type { ChatStore } from '../lib/stores/chat.svelte';
  import TokenGauge from './TokenGauge.svelte';

  interface Props {
    chat: ChatStore;
  }

  let { chat }: Props = $props();

  const phaseSteps = [1, 2, 3, 4] as const;

  let buttonsDisabled = $derived(
    !chat.activeAgentId ||
      !chat.activeSession ||
      chat.creatingHandoff ||
      Boolean(chat.handoffProgress?.active),
  );
</script>

<div class="handoff-toolbar">
  <div class="handoff-controls">
    <TokenGauge usage={chat.tokenUsage} />

    <button
      type="button"
      class="btn btn-sm"
      disabled={buttonsDisabled}
      onclick={() => chat.triggerManualHandoff()}
      title="Generate 5-section handoff brief in drawer without leaving this session"
    >
      <FileText size={14} />
      <span>Create Handoff</span>
    </button>

    <button
      type="button"
      class="btn btn-sm"
      class:btn-primary={chat.tokenUsage.tier === 'red'}
      class:btn-indigo={chat.tokenUsage.tier !== 'red'}
      disabled={buttonsDisabled || chat.isStreaming}
      onclick={() => chat.triggerAutoResumeHandoff()}
      title="Synthesize brief, archive session, open fresh linked session, and auto-seed Turn 1"
    >
      <RefreshCcw size={14} />
      <span>Handoff &amp; Auto-Resume</span>
    </button>
  </div>

  {#if chat.activeSession?.parent_session_id}
    <div class="parent-breadcrumb" role="status">
      <GitBranch size={13} />
      <span>Continued from Handoff ·</span>
      <button
        type="button"
        class="parent-breadcrumb-btn"
        onclick={() => chat.openParentSession()}
      >
        View Parent Session
      </button>
    </div>
  {/if}

  {#if chat.handoffProgress}
    {@const progress = chat.handoffProgress}
    <div
      class="handoff-progress-bar"
      class:completed={progress.status === 'completed'}
      class:failed={progress.status === 'failed'}
      role="status"
      aria-live="polite"
    >
      <div class="handoff-progress-top">
        <span>
          <span class="mono">Phase {progress.phase}/{progress.total_phases}</span>
          · {progress.label}
          {#if progress.error}
            — {progress.error}
          {/if}
        </span>

        {#if !progress.active}
          <button
            type="button"
            class="btn btn-ghost btn-sm"
            onclick={() => chat.dismissHandoffProgress()}
            aria-label="Dismiss handoff status"
          >
            <X size={13} />
          </button>
        {/if}
      </div>

      <div class="handoff-steps-track" aria-hidden="true">
        {#each phaseSteps as step (step)}
          <div
            class="handoff-step-seg"
            class:done={progress.status === 'completed' || step < progress.phase}
            class:current={progress.status === 'running' && step === progress.phase}
          ></div>
        {/each}
      </div>
    </div>
  {/if}
</div>

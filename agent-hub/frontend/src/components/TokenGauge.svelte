<script lang="ts">
  import { Gauge } from 'lucide-svelte';
  import type { TokenUsageView } from '../lib/stores/chat.svelte';

  interface Props {
    usage: TokenUsageView;
  }

  let { usage }: Props = $props();

  let open = $state(false);
  let containerEl: HTMLDivElement | undefined = $state();

  function formatCompact(num: number): string {
    if (num >= 1_000_000) return `${(num / 1_000_000).toFixed(2)}M`;
    if (num >= 1_000) return `${(num / 1_000).toFixed(1)}k`;
    return String(num);
  }

  function formatFull(num: number): string {
    return num.toLocaleString('en-US');
  }

  function formatUsd(cost: number): string {
    if (cost <= 0) return '$0.0000';
    if (cost < 0.01) return `$${cost.toFixed(4)}`;
    return `$${cost.toFixed(3)}`;
  }

  $effect(() => {
    if (!open) return;

    function handleDocClick(event: MouseEvent): void {
      if (containerEl && !containerEl.contains(event.target as Node)) {
        open = false;
      }
    }

    function handleKeydown(event: KeyboardEvent): void {
      if (event.key === 'Escape') {
        open = false;
      }
    }

    document.addEventListener('click', handleDocClick);
    document.addEventListener('keydown', handleKeydown);
    return () => {
      document.removeEventListener('click', handleDocClick);
      document.removeEventListener('keydown', handleKeydown);
    };
  });
</script>

<div class="token-gauge-wrap" bind:this={containerEl}>
  <button
    type="button"
    class={`token-pill mono tier-${usage.tier}`}
    aria-expanded={open}
    aria-haspopup="dialog"
    aria-label="Context token usage breakdown"
    onclick={() => (open = !open)}
  >
    <Gauge size={14} />
    <span>
      {formatCompact(usage.context_tokens)} / {formatCompact(usage.context_limit)} ({usage.pct.toFixed(1)}%)
    </span>
    {#if usage.tier === 'red'}
      <span class="token-advised-tag">Handoff advised</span>
    {/if}
  </button>

  {#if open}
    <div class="token-popover" role="dialog" aria-label="Token usage breakdown">
      <div class="token-popover-title">
        <span>Context Window</span>
        <span class="mono">{usage.pct.toFixed(1)}%</span>
      </div>

      <div class="token-bar-track" aria-hidden="true">
        <div
          class={`token-bar-fill tier-${usage.tier}`}
          style={`width: ${Math.min(100, Math.max(0, usage.pct))}%`}
        ></div>
      </div>

      <div class="token-stats-grid">
        <span class="token-stat-label">Context</span>
        <span class="token-stat-val mono">
          {formatFull(usage.context_tokens)} / {formatFull(usage.context_limit)}
        </span>

        <span class="token-stat-label">Input</span>
        <span class="token-stat-val mono">{formatFull(usage.input_tokens)}</span>

        <span class="token-stat-label">Output</span>
        <span class="token-stat-val mono">{formatFull(usage.output_tokens)}</span>

        <span class="token-stat-label">Cache hit %</span>
        <span class="token-stat-val mono">
          {usage.cache_hit_pct.toFixed(1)}% ({formatCompact(usage.cached_tokens)})
        </span>

        <span class="token-stat-label">Reasoning</span>
        <span class="token-stat-val mono">{formatFull(usage.reasoning_tokens)}</span>

        <span class="token-stat-label">Est. cost USD</span>
        <span class="token-stat-val mono">{formatUsd(usage.estimated_cost_usd)}</span>
      </div>
    </div>
  {/if}
</div>

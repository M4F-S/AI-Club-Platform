<script lang="ts">
  import Activity from 'lucide-svelte/icons/activity';
  import AlertTriangle from 'lucide-svelte/icons/alert-triangle';
  import Check from 'lucide-svelte/icons/check';
  import DollarSign from 'lucide-svelte/icons/dollar-sign';
  import MessageSquare from 'lucide-svelte/icons/message-square';
  import RefreshCw from 'lucide-svelte/icons/refresh-cw';
  import Square from 'lucide-svelte/icons/square';
  import X from 'lucide-svelte/icons/x';
  import type { HubEvent } from '../lib/api/types';
  import type { MissionStore } from '../lib/stores/mission.svelte';
  import { formatRelativeTime } from '../lib/stores/ops.svelte';

  interface Props {
    mission: MissionStore;
    onOpenAgent: (agentId: string, sessionId?: string) => void;
    onOpenInbox: () => void;
  }

  let { mission, onOpenAgent, onOpenInbox }: Props = $props();

  function formatCompactTokens(tokens: number): string {
    if (!Number.isFinite(tokens) || tokens <= 0) return '0';
    if (tokens >= 1_000_000) return `${(tokens / 1_000_000).toFixed(2)}M`;
    if (tokens >= 1_000) return `${(tokens / 1_000).toFixed(1)}k`;
    return String(tokens);
  }

  function contextPct(tokens: number, limit: number): number {
    if (!limit || limit <= 0) return 0;
    return Math.min(100, Math.round((tokens / limit) * 1000) / 10);
  }

  function contextTier(pct: number): 'green' | 'amber' | 'red' {
    if (pct > 80) return 'red';
    if (pct >= 60) return 'amber';
    return 'green';
  }

  function describeEvent(ev: HubEvent): string {
    if (ev.kind === 'channel.message') {
      const preview = String(ev.payload.preview ?? '').trim();
      const src = String(ev.payload.source ?? '').trim();
      const prefix = src ? `[${src}] ` : '';
      return preview ? `${prefix}${preview}` : `${prefix}New message`;
    }
    if (ev.kind === 'run.started') {
      return `Started run: ${String(ev.payload.prompt_preview ?? '').slice(0, 120)}`;
    }
    if (ev.kind === 'tool.started') {
      return `Tool executing: ${String(ev.payload.tool ?? 'tool')}`;
    }
    if (ev.kind === 'approval.requested') {
      return `Approval needed for ${String(ev.payload.tool ?? 'tool')}`;
    }
    if (ev.kind === 'approval.resolved') {
      return `Approval ${String(ev.payload.choice ?? 'resolved')}`;
    }
    if (ev.kind === 'run.completed') {
      return 'Run completed';
    }
    if (ev.kind === 'run.failed') {
      return `Run failed: ${String(ev.payload.error ?? 'error')}`;
    }
    if (ev.kind === 'inbox.item') {
      return String(ev.payload.title ?? 'New inbox alert');
    }
    return ev.kind;
  }

  let unreadCritical = $derived(
    mission.ops.inboxItems.filter((i) => !i.is_read && (i.severity === 'critical' || i.severity === 'warning')).slice(0, 5),
  );
</script>

<section class="mc-root" aria-label="Mission Control">
  <header class="mc-header">
    <div>
      <h1 class="mc-title">Mission Control</h1>
      <p class="mc-sub">Real-time fleet operations, live runs, approvals, and spend across all agents</p>
    </div>

    <div class="mc-header-actions">
      <span class="mc-pill mono" class:mc-pill--live={mission.streamConnected}>
        <span class="mc-dot" class:online={mission.streamConnected}></span>
        {mission.streamConnected ? 'Live Bus' : 'Reconnecting'}
      </span>
      <span class="mc-pill mono">
        {mission.onlineCount}/{mission.agents.length || 8} Online
      </span>
      <span class="mc-pill mono" title="Cumulative estimated LLM spend across fleet">
        <DollarSign size={12} />
        {mission.totalCostUsd.toFixed(2)}
      </span>
      <button
        type="button"
        class="btn btn-sm"
        onclick={() => mission.loadOverview()}
        disabled={mission.loading}
      >
        <RefreshCw size={13} />
        <span>Refresh</span>
      </button>
    </div>
  </header>

  {#if mission.error}
    <div class="alert-banner" role="alert">
      <span>{mission.error}</span>
    </div>
  {/if}

  <!-- Needs You: Pending Approvals + Critical/Warning Alerts -->
  {#if mission.pendingApprovals.length > 0 || unreadCritical.length > 0}
    <section class="mc-panel mc-panel--attention" aria-label="Needs your attention">
      <div class="mc-panel-head">
        <div class="mc-panel-title">
          <AlertTriangle size={15} />
          <span>Needs You ({mission.pendingApprovals.length + unreadCritical.length})</span>
        </div>
      </div>

      <div class="mc-attention-list">
        {#each mission.pendingApprovals as item (`${item.run_id}:${item.request_id}`)}
          <div class="mc-attention-row">
            <div class="mc-attention-info">
              <div class="mc-attention-top">
                <span class="layer-tag">{item.agent_id}</span>
                <strong>{item.tool}</strong>
                <span class="mono mc-muted">{formatRelativeTime(item.created_at)}</span>
              </div>
              <code class="mc-args mono">{JSON.stringify(item.args).slice(0, 140)}</code>
            </div>
            <div class="mc-attention-btns">
              <button
                type="button"
                class="btn btn-primary btn-sm"
                onclick={() => mission.approvePending(item.run_id, item.request_id, 'once')}
              >
                <Check size={13} />
                <span>Approve</span>
              </button>
              <button
                type="button"
                class="btn btn-ghost btn-sm"
                onclick={() => mission.approvePending(item.run_id, item.request_id, 'deny')}
              >
                <X size={13} />
                <span>Deny</span>
              </button>
            </div>
          </div>
        {/each}

        {#each unreadCritical as alert (alert.id)}
          <button type="button" class="mc-attention-row mc-attention-row--btn" onclick={onOpenInbox}>
            <div class="mc-attention-info">
              <div class="mc-attention-top">
                <span class={`sev-badge sev-${alert.severity}`}>{alert.severity}</span>
                <strong>{alert.title}</strong>
                <span class="mono mc-muted">{formatRelativeTime(alert.created_at)}</span>
              </div>
            </div>
            <span class="mono mc-muted">Open Inbox →</span>
          </button>
        {/each}
      </div>
    </section>
  {/if}

  <!-- Live Runs -->
  {#if mission.activeRuns.length > 0}
    <section class="mc-panel" aria-label="Live runs">
      <div class="mc-panel-head">
        <div class="mc-panel-title">
          <Activity size={15} />
          <span>Live Runs ({mission.activeRuns.length})</span>
        </div>
      </div>

      <div class="mc-runs-list">
        {#each mission.activeRuns as run (run.run_id)}
          <div class="mc-run-row">
            <div class="mc-run-main">
              <div class="mc-run-top">
                <span class="layer-tag">{run.agent_id}</span>
                <span class="mono mc-status-chip">{run.status}</span>
                {#if run.current_tool}
                  <span class="mono mc-tool-chip">{run.current_tool}</span>
                {/if}
                <span class="mono mc-muted">{formatRelativeTime(run.started_at)}</span>
              </div>
              <div class="mc-run-prompt">{run.prompt_preview || 'Active turn'}</div>
            </div>
            <div class="mc-attention-btns">
              <button
                type="button"
                class="btn btn-sm"
                onclick={() => onOpenAgent(run.agent_id, run.session_id)}
              >
                Open
              </button>
              <button
                type="button"
                class="btn btn-ghost btn-sm"
                onclick={() => mission.stopActiveRun(run.run_id)}
              >
                <Square size={12} />
                <span>Stop</span>
              </button>
            </div>
          </div>
        {/each}
      </div>
    </section>
  {/if}

  <!-- Fleet Grid -->
  <section class="mc-panel" aria-label="Agent fleet grid">
    <div class="mc-panel-head">
      <div class="mc-panel-title">
        <span>Fleet ({mission.agents.length})</span>
      </div>
      <span class="mono mc-muted">
        {formatCompactTokens(mission.totalInputTokens + mission.totalOutputTokens)} total tokens
      </span>
    </div>

    <div class="mc-fleet-grid">
      {#each mission.agents as agent (agent.id)}
        {@const pct = contextPct(agent.context_tokens ?? 0, agent.context_limit || 1_000_000)}
        {@const tier = contextTier(pct)}
        <article class="mc-agent-card" class:mc-agent-card--busy={Boolean(agent.active_run)}>
          <div class="mc-card-top">
            <div class="mc-card-name-wrap">
              <span class="mc-dot" class:online={agent.online}></span>
              <div>
                <div class="mc-card-name">{agent.name}</div>
                <div class="mc-card-role">{agent.role}</div>
              </div>
            </div>
            {#if agent.active_run}
              <span class="mc-live-tag mono">
                {agent.active_run.current_tool ? agent.active_run.current_tool : 'Running'}
              </span>
            {:else}
              <span class="layer-tag">{agent.runtime_type}</span>
            {/if}
          </div>

          <div class="mc-card-meta mono">
            <span>{agent.model || '—'}</span>
            {#if (agent.estimated_cost_usd ?? 0) > 0}
              <span>${(agent.estimated_cost_usd ?? 0).toFixed(2)}</span>
            {/if}
          </div>

          <div class="mc-ctx-row">
            <div class="mc-ctx-top mono">
              <span>Context</span>
              <span>
                {formatCompactTokens(agent.context_tokens ?? 0)} / {formatCompactTokens(agent.context_limit || 1_000_000)} ({pct.toFixed(1)}%)
              </span>
            </div>
            <div class="gauge-track">
              <div class={`gauge-fill ${tier}`} style={`width: ${Math.max(2, pct)}%`}></div>
            </div>
          </div>

          <div class="mc-card-foot">
            <span class="mono mc-session-id" title={agent.active_session_id || ''}>
              {agent.active_session_id ? agent.active_session_id.slice(0, 18) : 'No active session'}
            </span>
            <button
              type="button"
              class="btn btn-sm"
              onclick={() => onOpenAgent(agent.id, agent.active_session_id || undefined)}
            >
              <MessageSquare size={12} />
              <span>Chat</span>
            </button>
          </div>
        </article>
      {/each}
    </div>
  </section>

  <!-- Activity Timeline -->
  <section class="mc-panel" aria-label="Live activity timeline">
    <div class="mc-panel-head">
      <div class="mc-panel-title">
        <Activity size={15} />
        <span>Activity Timeline</span>
      </div>
      <span class="mono mc-muted">Telegram + Web + Runs</span>
    </div>

    {#if mission.recentEvents.length === 0}
      <p class="mc-empty">No recent fleet events yet. New Telegram messages, runs, and alerts stream here live.</p>
    {:else}
      <div class="mc-timeline">
        {#each mission.recentEvents.slice(0, 25) as ev (ev.id)}
          <button
            type="button"
            class="mc-event-row"
            onclick={() => {
              if (ev.agent_id) {
                onOpenAgent(ev.agent_id, ev.session_id || undefined);
              } else if (ev.topic === 'inbox') {
                onOpenInbox();
              }
            }}
          >
            <span class="layer-tag">{ev.agent_id || ev.topic}</span>
            <span class="mc-event-desc">{describeEvent(ev)}</span>
            <span class="mono mc-muted">{formatRelativeTime(ev.ts)}</span>
          </button>
        {/each}
      </div>
    {/if}
  </section>
</section>

<style>
  .mc-root {
    max-width: 1240px;
    margin: 0 auto;
    padding: 20px 18px 36px;
    display: flex;
    flex-direction: column;
    gap: 16px;
  }

  .mc-header {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
  }

  .mc-title {
    font-size: 1.35rem;
    font-weight: 700;
    margin: 0;
  }

  .mc-sub {
    margin: 3px 0 0;
    font-size: 0.85rem;
    color: var(--text-secondary);
  }

  .mc-header-actions {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px;
  }

  .mc-pill {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    padding: 4px 10px;
    border-radius: 999px;
    font-size: 0.75rem;
    border: 1px solid var(--border-subtle);
    background: var(--bg-surface);
    color: var(--text-secondary);
  }

  .mc-pill--live {
    color: var(--accent-green, #22c55e);
    border-color: rgba(34, 197, 94, 0.35);
  }

  .mc-dot {
    width: 8px;
    height: 8px;
    border-radius: 50%;
    background: var(--text-muted);
    flex-shrink: 0;
  }

  .mc-dot.online {
    background: #22c55e;
    box-shadow: 0 0 8px rgba(34, 197, 94, 0.55);
  }

  .mc-panel {
    background: var(--bg-surface);
    border: 1px solid var(--border-subtle);
    border-radius: 14px;
    padding: 14px 16px;
    display: flex;
    flex-direction: column;
    gap: 12px;
  }

  .mc-panel--attention {
    border-color: rgba(245, 158, 11, 0.45);
    background: linear-gradient(180deg, rgba(245, 158, 11, 0.06), var(--bg-surface));
  }

  .mc-panel-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
  }

  .mc-panel-title {
    display: inline-flex;
    align-items: center;
    gap: 7px;
    font-weight: 600;
    font-size: 0.92rem;
  }

  .mc-muted {
    color: var(--text-muted);
    font-size: 0.74rem;
  }

  .mc-attention-list,
  .mc-runs-list,
  .mc-timeline {
    display: flex;
    flex-direction: column;
    gap: 8px;
  }

  .mc-attention-row,
  .mc-run-row {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    padding: 10px 12px;
    border-radius: 10px;
    border: 1px solid var(--border-subtle);
    background: var(--bg-elevated, var(--bg-canvas));
  }

  .mc-attention-row--btn {
    width: 100%;
    text-align: left;
    cursor: pointer;
    color: inherit;
  }

  .mc-attention-info,
  .mc-run-main {
    display: flex;
    flex-direction: column;
    gap: 4px;
    min-width: 0;
    flex: 1;
  }

  .mc-attention-top,
  .mc-run-top {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px;
    font-size: 0.84rem;
  }

  .mc-args {
    font-size: 0.74rem;
    color: var(--text-secondary);
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .mc-attention-btns {
    display: flex;
    align-items: center;
    gap: 6px;
  }

  .mc-status-chip,
  .mc-tool-chip,
  .mc-live-tag {
    font-size: 0.7rem;
    padding: 2px 7px;
    border-radius: 999px;
    background: rgba(99, 102, 241, 0.16);
    color: #a5b4fc;
  }

  .mc-run-prompt {
    font-size: 0.82rem;
    color: var(--text-secondary);
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .mc-fleet-grid {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(255px, 1fr));
    gap: 12px;
  }

  .mc-agent-card {
    background: var(--bg-elevated, var(--bg-canvas));
    border: 1px solid var(--border-subtle);
    border-radius: 12px;
    padding: 12px;
    display: flex;
    flex-direction: column;
    gap: 10px;
  }

  .mc-agent-card--busy {
    border-color: rgba(99, 102, 241, 0.55);
  }

  .mc-card-top {
    display: flex;
    align-items: flex-start;
    justify-content: space-between;
    gap: 8px;
  }

  .mc-card-name-wrap {
    display: flex;
    align-items: center;
    gap: 8px;
  }

  .mc-card-name {
    font-weight: 600;
    font-size: 0.92rem;
  }

  .mc-card-role {
    font-size: 0.74rem;
    color: var(--text-muted);
  }

  .mc-card-meta {
    display: flex;
    align-items: center;
    justify-content: space-between;
    font-size: 0.73rem;
    color: var(--text-secondary);
  }

  .mc-ctx-row {
    display: flex;
    flex-direction: column;
    gap: 4px;
  }

  .mc-ctx-top {
    display: flex;
    justify-content: space-between;
    font-size: 0.71rem;
    color: var(--text-muted);
  }

  .mc-card-foot {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    padding-top: 4px;
    border-top: 1px solid var(--border-subtle);
  }

  .mc-session-id {
    font-size: 0.72rem;
    color: var(--text-muted);
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .mc-event-row {
    display: grid;
    grid-template-columns: auto 1fr auto;
    align-items: center;
    gap: 10px;
    padding: 8px 10px;
    border-radius: 8px;
    border: 1px solid transparent;
    background: transparent;
    color: inherit;
    text-align: left;
    cursor: pointer;
    font-size: 0.82rem;
  }

  .mc-event-row:hover {
    background: var(--bg-elevated, rgba(255, 255, 255, 0.04));
    border-color: var(--border-subtle);
  }

  .mc-event-desc {
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
    color: var(--text-secondary);
  }

  .mc-empty {
    margin: 0;
    font-size: 0.82rem;
    color: var(--text-muted);
  }

  @media (max-width: 640px) {
    .mc-root {
      padding: 14px 12px 24px;
    }
    .mc-fleet-grid {
      grid-template-columns: 1fr;
    }
  }
</style>

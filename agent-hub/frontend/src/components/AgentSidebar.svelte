<script lang="ts">
  import { Archive, GitBranch, MessageSquarePlus, RefreshCw } from 'lucide-svelte';
  import type { ChatStore } from '../lib/stores/chat.svelte';

  interface Props {
    chat: ChatStore;
    onSelect?: () => void;
  }

  let { chat, onSelect }: Props = $props();

  function formatRuntimeLabel(runtime: string): string {
    if (runtime === 'ops_copilot') return 'OPS';
    if (runtime === 'c99') return 'C99';
    return 'HERMES';
  }

  function formatSessionPct(used: number, limit: number): number {
    if (!limit || limit <= 0) return 0;
    return Math.min(100, Math.round((used / limit) * 100));
  }

  async function handleSelectAgent(agentId: string): Promise<void> {
    await chat.selectAgent(agentId);
    onSelect?.();
  }

  async function handleSelectSession(sessionId: string): Promise<void> {
    await chat.selectSession(sessionId);
    onSelect?.();
  }

  async function handleCreateSession(): Promise<void> {
    await chat.createNewSession('');
    onSelect?.();
  }
</script>

<aside class="agent-sidebar" aria-label="Fleet agents and sessions">
  <section class="sidebar-section sidebar-section--agents" aria-label="Fleet agents">
    <div class="sidebar-heading">
      <span>Fleet ({chat.agents.length})</span>
      <button
        type="button"
        class="btn btn-ghost btn-sm"
        onclick={() => chat.loadAgents()}
        disabled={chat.loadingAgents}
        title="Refresh agents"
        aria-label="Refresh agents"
      >
        <RefreshCw size={13} />
      </button>
    </div>

    <div class="agent-list" role="listbox" aria-label="Agents">
      {#each chat.agents as agent (agent.id)}
        <button
          type="button"
          role="option"
          aria-selected={chat.activeAgentId === agent.id}
          class="agent-item"
          class:active={chat.activeAgentId === agent.id}
          onclick={() => handleSelectAgent(agent.id)}
        >
          <span
            class="status-dot"
            class:online={agent.online}
            class:offline={!agent.online}
            title={agent.online ? 'Online' : 'Offline'}
          ></span>
          <span class="agent-meta">
            <span class="agent-name-row">
              <span class="agent-name">{agent.name}</span>
              <span class={`runtime-badge ${agent.runtime_type}`}>
                {formatRuntimeLabel(agent.runtime_type)}
              </span>
            </span>
            <span class="agent-role">{agent.role}</span>
          </span>
        </button>
      {/each}

      {#if chat.agents.length === 0 && !chat.loadingAgents}
        <p style="margin: 8px 6px; font-size: 12px; color: var(--text-muted);">
          No agents available yet.
        </p>
      {/if}
    </div>
  </section>

  <section class="sidebar-section sidebar-section--sessions" aria-label="Agent sessions">
    <div class="sidebar-heading">
      <span>Sessions</span>
      <div style="display: flex; align-items: center; gap: 4px;">
        <button
          type="button"
          class="btn btn-ghost btn-sm"
          title={chat.includeArchivedSessions ? 'Hide archived sessions' : 'Show archived sessions'}
          aria-pressed={chat.includeArchivedSessions}
          onclick={() => chat.toggleArchivedSessions(!chat.includeArchivedSessions)}
        >
          <Archive size={13} />
        </button>
        <button
          type="button"
          class="btn btn-sm"
          onclick={handleCreateSession}
          disabled={!chat.activeAgentId || chat.loadingSession}
          title="Start new session"
        >
          <MessageSquarePlus size={13} />
          <span>New</span>
        </button>
      </div>
    </div>

    <div class="session-list" role="listbox" aria-label="Sessions">
      {#each chat.sessions as session (session.id)}
        {@const pct = formatSessionPct(session.usage.context_tokens, session.usage.context_limit)}
        <button
          type="button"
          role="option"
          aria-selected={chat.activeSession?.id === session.id}
          class="session-item"
          class:active={chat.activeSession?.id === session.id}
          onclick={() => handleSelectSession(session.id)}
        >
          <span class="session-title">
            {#if session.parent_session_id}
              <GitBranch size={11} style="display: inline; vertical-align: -1px; margin-right: 4px; color: var(--indigo);" />
            {/if}
            {session.title || session.id}
          </span>
          <span class="session-sub">
            <span style="display: inline-flex; align-items: center; gap: 5px;">
              {#if session.is_telegram_active}
                <span class="telegram-chip" title="Shared live with Telegram">TG Live</span>
              {:else if session.source === 'telegram'}
                <span class="source-chip">TG</span>
              {/if}
              <span>{session.message_count} turns</span>
            </span>
            <span style="display: inline-flex; align-items: center; gap: 5px;">
              {#if session.archived}
                <span class="archived-tag">archived</span>
              {/if}
              <span class="mono">{pct}%</span>
            </span>
          </span>
        </button>
      {/each}

      {#if chat.sessions.length === 0 && !chat.loadingSession}
        <p style="margin: 8px 6px; font-size: 12px; color: var(--text-muted);">
          No sessions for this agent.
        </p>
      {/if}
    </div>
  </section>
</aside>

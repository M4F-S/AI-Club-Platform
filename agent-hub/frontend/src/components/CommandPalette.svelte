<script lang="ts">
  import Search from 'lucide-svelte/icons/search';
  import X from 'lucide-svelte/icons/x';
  import type { HubClient } from '../lib/api/client';
  import type { AgentInfo, SearchResultItem } from '../lib/api/types';
  import { formatRelativeTime, type NavTab } from '../lib/stores/ops.svelte';

  interface Props {
    open: boolean;
    client: HubClient;
    agents: AgentInfo[];
    onClose: () => void;
    onSelectTab: (tab: NavTab) => void;
    onSelectAgent: (agentId: string, sessionId?: string) => void;
    onAction: (action: 'new_session' | 'handoff' | 'auto_resume' | 'refresh') => void;
  }

  let { open, client, agents, onClose, onSelectTab, onSelectAgent, onAction }: Props = $props();

  let query = $state('');
  let searching = $state(false);
  let searchResults = $state<SearchResultItem[]>([]);
  let inputEl: HTMLInputElement | null = $state(null);
  let debounceTimer: ReturnType<typeof setTimeout> | null = null;

  interface QuickCmd {
    id: string;
    label: string;
    hint: string;
    run: () => void;
  }

  let quickCommands = $derived.by((): QuickCmd[] => {
    const q = query.trim().toLowerCase();
    const list: QuickCmd[] = [
      { id: 'tab:mission', label: 'Mission Control', hint: 'Tab', run: () => onSelectTab('mission') },
      { id: 'tab:chats', label: 'Chats Workspace', hint: 'Tab', run: () => onSelectTab('chats') },
      { id: 'tab:inbox', label: 'Briefing Inbox', hint: 'Tab', run: () => onSelectTab('inbox') },
      { id: 'tab:vps', label: 'VPS Telemetry', hint: 'Tab', run: () => onSelectTab('vps') },
      { id: 'tab:crons', label: 'Cron Center', hint: 'Tab', run: () => onSelectTab('crons') },
      { id: 'tab:settings', label: 'Settings & Passkeys', hint: 'Tab', run: () => onSelectTab('settings') },
      { id: 'act:new', label: 'New Session (active agent)', hint: '/new', run: () => onAction('new_session') },
      { id: 'act:handoff', label: 'Create Handoff Brief', hint: '/handoff', run: () => onAction('handoff') },
      { id: 'act:resume', label: 'Auto-Resume with Handoff', hint: '/resume', run: () => onAction('auto_resume') },
      { id: 'act:refresh', label: 'Refresh Fleet Overview', hint: 'Action', run: () => onAction('refresh') },
      ...agents.map((a) => ({
        id: `agent:${a.id}`,
        label: `Open ${a.name} (${a.role})`,
        hint: a.online ? 'Online' : 'Offline',
        run: () => onSelectAgent(a.id),
      })),
    ];
    if (!q) return list.slice(0, 12);
    return list.filter(
      (item) => item.label.toLowerCase().includes(q) || item.hint.toLowerCase().includes(q),
    );
  });

  $effect(() => {
    if (open) {
      queueMicrotask(() => inputEl?.focus());
    } else {
      query = '';
      searchResults = [];
      searching = false;
    }
  });

  $effect(() => {
    const clean = query.trim();
    if (!open || clean.length < 2) {
      searchResults = [];
      searching = false;
      return;
    }
    if (debounceTimer) clearTimeout(debounceTimer);
    searching = true;
    debounceTimer = setTimeout(() => {
      void client
        .globalSearch(clean, { limit: 15 })
        .then((res) => {
          if (query.trim() === clean) {
            searchResults = res.results;
          }
        })
        .catch(() => {
          searchResults = [];
        })
        .finally(() => {
          if (query.trim() === clean) {
            searching = false;
          }
        });
    }, 240);
    return () => {
      if (debounceTimer) clearTimeout(debounceTimer);
    };
  });

  function runAndClose(fn: () => void): void {
    fn();
    onClose();
  }

  function handleKeydown(event: KeyboardEvent): void {
    if (event.key === 'Escape') {
      event.preventDefault();
      onClose();
    } else if (event.key === 'Enter' && quickCommands.length > 0 && searchResults.length === 0) {
      event.preventDefault();
      runAndClose(quickCommands[0].run);
    }
  }
</script>

{#if open}
  <!-- svelte-ignore a11y_no_noninteractive_element_interactions -->
  <div
    class="cmdk-backdrop"
    role="dialog"
    aria-modal="true"
    aria-label="Command palette and global search"
    tabindex="-1"
    onclick={(e) => {
      if (e.target === e.currentTarget) onClose();
    }}
    onkeydown={handleKeydown}
  >
    <div class="cmdk-modal">
      <div class="cmdk-input-row">
        <Search size={16} />
        <input
          bind:this={inputEl}
          type="text"
          class="cmdk-input"
          placeholder="Jump to agent, tab, command, or search across all logs & handoffs…"
          bind:value={query}
        />
        <button type="button" class="btn btn-ghost btn-icon" onclick={onClose} aria-label="Close">
          <X size={15} />
        </button>
      </div>

      <div class="cmdk-body">
        {#if quickCommands.length > 0}
          <div class="cmdk-section-label">Quick Navigation &amp; Commands</div>
          {#each quickCommands as item (item.id)}
            <button type="button" class="cmdk-item" onclick={() => runAndClose(item.run)}>
              <span>{item.label}</span>
              <span class="mono cmdk-hint">{item.hint}</span>
            </button>
          {/each}
        {/if}

        {#if query.trim().length >= 2}
          <div class="cmdk-section-label">
            Cross-Fleet Search {searching ? '(searching…)' : `(${searchResults.length})`}
          </div>
          {#if !searching && searchResults.length === 0}
            <div class="cmdk-empty">No matching messages, handoffs, or alerts.</div>
          {:else}
            {#each searchResults as hit, idx (`${hit.kind}-${hit.agent_id}-${hit.session_id}-${idx}`)}
              <button
                type="button"
                class="cmdk-search-hit"
                onclick={() =>
                  runAndClose(() => {
                    if (hit.kind === 'inbox') {
                      onSelectTab('inbox');
                    } else if (hit.agent_id) {
                      onSelectAgent(hit.agent_id, hit.session_id || undefined);
                    }
                  })
                }
              >
                <div class="cmdk-hit-top">
                  <span class="layer-tag">{hit.agent_id || hit.kind}</span>
                  <span class="cmdk-hit-title">{hit.title}</span>
                  <span class="mono cmdk-hint">{formatRelativeTime(hit.timestamp)}</span>
                </div>
                <div class="cmdk-hit-snippet">{hit.snippet}</div>
              </button>
            {/each}
          {/if}
        {/if}
      </div>
    </div>
  </div>
{/if}

<style>
  .cmdk-backdrop {
    position: fixed;
    inset: 0;
    z-index: 120;
    background: rgba(5, 8, 16, 0.72);
    backdrop-filter: blur(4px);
    display: flex;
    align-items: flex-start;
    justify-content: center;
    padding: 10vh 16px 24px;
  }

  .cmdk-modal {
    width: 100%;
    max-width: 620px;
    max-height: 74vh;
    background: var(--bg-surface);
    border: 1px solid var(--border-subtle);
    border-radius: 14px;
    box-shadow: 0 24px 60px rgba(0, 0, 0, 0.55);
    display: flex;
    flex-direction: column;
    overflow: hidden;
  }

  .cmdk-input-row {
    display: flex;
    align-items: center;
    gap: 10px;
    padding: 12px 14px;
    border-bottom: 1px solid var(--border-subtle);
    color: var(--text-secondary);
  }

  .cmdk-input {
    flex: 1;
    background: transparent;
    border: none;
    outline: none;
    color: var(--text-primary);
    font-size: 0.94rem;
  }

  .cmdk-body {
    overflow-y: auto;
    padding: 8px;
    display: flex;
    flex-direction: column;
    gap: 4px;
  }

  .cmdk-section-label {
    font-size: 0.71rem;
    text-transform: uppercase;
    letter-spacing: 0.06em;
    color: var(--text-muted);
    padding: 8px 8px 4px;
  }

  .cmdk-item,
  .cmdk-search-hit {
    width: 100%;
    border: 1px solid transparent;
    background: transparent;
    color: var(--text-primary);
    border-radius: 8px;
    padding: 8px 10px;
    cursor: pointer;
    text-align: left;
  }

  .cmdk-item {
    display: flex;
    align-items: center;
    justify-content: space-between;
    font-size: 0.86rem;
  }

  .cmdk-item:hover,
  .cmdk-search-hit:hover {
    background: var(--bg-elevated, rgba(255, 255, 255, 0.05));
    border-color: var(--border-subtle);
  }

  .cmdk-hint {
    font-size: 0.72rem;
    color: var(--text-muted);
  }

  .cmdk-search-hit {
    display: flex;
    flex-direction: column;
    gap: 4px;
  }

  .cmdk-hit-top {
    display: flex;
    align-items: center;
    gap: 8px;
    font-size: 0.82rem;
  }

  .cmdk-hit-title {
    flex: 1;
    font-weight: 500;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .cmdk-hit-snippet {
    font-size: 0.78rem;
    color: var(--text-secondary);
    line-height: 1.35;
  }

  .cmdk-empty {
    padding: 10px;
    font-size: 0.82rem;
    color: var(--text-muted);
  }
</style>

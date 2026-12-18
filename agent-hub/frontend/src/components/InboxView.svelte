<script lang="ts">
  import Check from 'lucide-svelte/icons/check';
  import Inbox from 'lucide-svelte/icons/inbox';
  import RefreshCw from 'lucide-svelte/icons/refresh-cw';
  import type { InboxItem, InboxSeverity } from '../lib/api/types';
  import { renderSafeMarkdown } from '../lib/markdown';
  import { formatRelativeTime, formatTimestamp, type OpsStore } from '../lib/stores/ops.svelte';

  interface Props {
    ops: OpsStore;
    onOpenLink?: (linkUrl: string) => void;
  }

  let { ops, onOpenLink }: Props = $props();

  const SEVERITY_TABS: ReadonlyArray<{ id: 'all' | InboxSeverity; label: string }> = [
    { id: 'all', label: 'All' },
    { id: 'critical', label: 'Critical' },
    { id: 'warning', label: 'Warning' },
    { id: 'info', label: 'Info' },
  ];

  let selected = $derived(ops.selectedInboxItem);
  let safeBodyHtml = $derived(selected ? renderSafeMarkdown(selected.body) : '');

  function handleSelect(item: InboxItem): void {
    ops.selectInboxItem(item.id);
  }
</script>

<section class="ops-view ops-view--inbox" aria-label="Proactive Briefing Inbox">
  <header class="ops-view-header">
    <div>
      <h2 class="ops-view-title">
        <Inbox size={18} />
        <span>Briefing Inbox</span>
        {#if ops.unreadCount > 0}
          <span class="unread-badge mono">{ops.unreadCount} unread</span>
        {/if}
      </h2>
      <p class="ops-view-subtitle">
        Proactive cron digests, context rotation notices, and fleet alerts
      </p>
    </div>

    <div class="ops-header-actions">
      <button
        type="button"
        class="filter-pill"
        class:active={ops.inboxUnreadOnly}
        onclick={() => (ops.inboxUnreadOnly = !ops.inboxUnreadOnly)}
      >
        <span>Unread only</span>
      </button>

      <button
        type="button"
        class="btn btn-sm"
        onclick={() => ops.loadInbox()}
        disabled={ops.loadingInbox}
      >
        <RefreshCw size={13} />
        <span>{ops.loadingInbox ? 'Syncing…' : 'Refresh'}</span>
      </button>
    </div>
  </header>

  <div class="pill-group" role="tablist" aria-label="Severity filter">
    {#each SEVERITY_TABS as tab (tab.id)}
      <button
        type="button"
        role="tab"
        aria-selected={ops.inboxSeverityFilter === tab.id}
        class="filter-pill"
        class:active={ops.inboxSeverityFilter === tab.id}
        onclick={() => (ops.inboxSeverityFilter = tab.id)}
      >
        {tab.label}
      </button>
    {/each}
  </div>

  {#if ops.inboxError}
    <div class="alert-banner" role="alert">
      <span>{ops.inboxError}</span>
      <button type="button" class="btn btn-ghost btn-sm" onclick={() => (ops.inboxError = null)}>
        ×
      </button>
    </div>
  {/if}

  <div class="inbox-split">
    <div class="inbox-list" role="listbox" aria-label="Briefing items">
      {#each ops.filteredInbox as item (item.id)}
        <button
          type="button"
          role="option"
          aria-selected={selected?.id === item.id}
          class="inbox-row"
          class:active={selected?.id === item.id}
          class:unread={!item.is_read}
          onclick={() => handleSelect(item)}
        >
          <div class="inbox-row-top">
            <span class={`severity-chip ${item.severity}`}>
              <span>{item.severity}</span>
            </span>

            <span class="inbox-row-meta mono">
              {item.owner} · {formatRelativeTime(item.created_at)}
            </span>
          </div>

          <div class="inbox-row-title">
            {#if !item.is_read}
              <span class="unread-dot" aria-label="Unread"></span>
            {/if}
            <span>{item.title}</span>
          </div>
        </button>
      {/each}

      {#if ops.filteredInbox.length === 0 && !ops.loadingInbox}
        <div class="empty-ops-state">
          <Inbox size={26} />
          <p>No briefing items match your current filter.</p>
        </div>
      {/if}
    </div>

    <article class="ops-card inbox-reader" aria-label="Selected briefing reader">
      {#if selected}
        <header class="inbox-reader-head">
          <div>
            <div class="inbox-reader-badges">
              <span class={`severity-chip ${selected.severity}`}>{selected.severity}</span>
              <span class="owner-tag mono">{selected.owner}</span>
              <span class="layer-tag">{selected.source_layer}</span>
            </div>
            <h3 class="inbox-reader-title">{selected.title}</h3>
            <div class="mono inbox-reader-time">
              Received {formatTimestamp(selected.created_at)}
            </div>
          </div>

          <div class="inbox-reader-actions">
            {#if !selected.is_read}
              <button
                type="button"
                class="btn btn-primary btn-sm"
                disabled={ops.markingReadId === selected.id}
                onclick={() => ops.markRead(selected.id)}
              >
                <Check size={14} />
                <span>{ops.markingReadId === selected.id ? 'Marking…' : 'Mark Read'}</span>
              </button>
            {:else}
              <span class="state-pill healthy">Read</span>
            {/if}

            {#if selected.link_url && onOpenLink}
              <button
                type="button"
                class="btn btn-sm"
                onclick={() => onOpenLink(selected.link_url)}
              >
                <span>Open Target →</span>
              </button>
            {/if}
          </div>
        </header>

        <div class="inbox-reader-body markdown-prose">
          <!-- eslint-disable-next-line svelte/no-at-html-tags -->
          {@html safeBodyHtml}
        </div>
      {:else}
        <div class="empty-ops-state">
          <Inbox size={28} />
          <p>Select a briefing from the list to read its sanitized Markdown report.</p>
        </div>
      {/if}
    </article>
  </div>
</section>

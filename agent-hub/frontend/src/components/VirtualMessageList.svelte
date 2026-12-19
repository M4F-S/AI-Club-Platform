<script lang="ts">
  import {
    ArrowDown,
    Brain,
    ChevronDown,
    ChevronRight,
    File as FileIcon,
    Wrench,
  } from 'lucide-svelte';
  import { tick } from 'svelte';
  import type { HubClient } from '../lib/api/client';
  import type { ApprovalChoice, AttachmentRef } from '../lib/api/types';
  import { renderSafeMarkdown } from '../lib/markdown';
  import {
    resolveImagePreviewUrl,
    resolvePlayableMediaUrl,
    resolveVideoPosterUrl,
    type ChatMessage,
    type PendingApproval,
  } from '../lib/stores/chat.svelte';
  import ApprovalCard from './ApprovalCard.svelte';

  const WINDOW_STEP = 40;

  interface Props {
    client: HubClient;
    sessionId: string | null;
    agentName: string;
    messages: ChatMessage[];
    pendingApproval: PendingApproval | null;
    loading?: boolean;
    onRespondApproval: (choice: ApprovalChoice, totpCode?: string) => Promise<void>;
  }

  let {
    client,
    sessionId,
    agentName,
    messages,
    pendingApproval,
    loading = false,
    onRespondApproval,
  }: Props = $props();

  let scrollerEl: HTMLDivElement | undefined = $state();
  let visibleCount = $state(WINDOW_STEP);
  let pinnedToBottom = $state(true);
  let expandedThinking = $state<Record<string, boolean>>({});
  let expandedTools = $state<Record<string, boolean>>({});

  // Reset window size when switching sessions
  $effect(() => {
    void sessionId;
    visibleCount = WINDOW_STEP;
    pinnedToBottom = true;
  });

  let hiddenCount = $derived(Math.max(0, messages.length - visibleCount));
  let visibleMessages = $derived(
    hiddenCount > 0 ? messages.slice(messages.length - visibleCount) : messages,
  );

  // Auto-scroll when pinned near bottom and content grows
  $effect(() => {
    const last = messages[messages.length - 1];
    const trackKey = `${messages.length}:${last?.content.length ?? 0}:${last?.thinking.length ?? 0}:${last?.toolCalls.length ?? 0}:${pendingApproval?.request_id ?? ''}`;
    void trackKey;

    if (pinnedToBottom && scrollerEl) {
      void tick().then(() => {
        if (scrollerEl && pinnedToBottom) {
          scrollerEl.scrollTop = scrollerEl.scrollHeight;
        }
      });
    }
  });

  function handleScroll(): void {
    if (!scrollerEl) return;
    const distanceFromBottom =
      scrollerEl.scrollHeight - scrollerEl.scrollTop - scrollerEl.clientHeight;
    pinnedToBottom = distanceFromBottom < 80;
  }

  function jumpToLatest(): void {
    if (!scrollerEl) return;
    pinnedToBottom = true;
    scrollerEl.scrollTo({ top: scrollerEl.scrollHeight, behavior: 'smooth' });
  }

  async function loadEarlier(): Promise<void> {
    if (!scrollerEl) {
      visibleCount += WINDOW_STEP;
      return;
    }
    const prevHeight = scrollerEl.scrollHeight;
    const prevTop = scrollerEl.scrollTop;
    visibleCount += WINDOW_STEP;
    await tick();
    const delta = scrollerEl.scrollHeight - prevHeight;
    scrollerEl.scrollTop = prevTop + delta;
  }

  function toggleThinking(msgId: string): void {
    expandedThinking = { ...expandedThinking, [msgId]: !expandedThinking[msgId] };
  }

  function toggleTool(toolId: string): void {
    expandedTools = { ...expandedTools, [toolId]: !expandedTools[toolId] };
  }

  function formatTime(tsSec: number): string {
    if (!tsSec) return '';
    try {
      return new Date(tsSec * 1000).toLocaleTimeString([], {
        hour: '2-digit',
        minute: '2-digit',
      });
    } catch {
      return '';
    }
  }

  function formatJson(value: unknown): string {
    if (typeof value === 'string') return value;
    try {
      return JSON.stringify(value, null, 2);
    } catch {
      return String(value ?? '');
    }
  }

  function getUploadPreviewUrl(att: AttachmentRef): string {
    return client.getUploadPreviewUrl(att.upload_id);
  }

  function getUploadMediaUrl(att: AttachmentRef): string {
    return client.getUploadMediaUrl(att.upload_id);
  }

  /**
   * Svelte action: idempotently attaches a 1-click Copy button to every `<pre>`
   * code block inside sanitized markdown without altering untrusted HTML strings.
   */
  function enhanceCodeBlocks(node: HTMLElement, _htmlVersion: string) {
    const decorate = () => {
      const blocks = node.querySelectorAll('pre');
      for (const pre of blocks) {
        if (pre.querySelector('.code-copy-btn')) continue;
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'code-copy-btn';
        btn.textContent = 'Copy';
        btn.setAttribute('aria-label', 'Copy code block');
        btn.addEventListener('click', async () => {
          const codeEl = pre.querySelector('code');
          let text = '';
          if (codeEl) {
            text = codeEl.textContent ?? '';
          } else {
            const clone = pre.cloneNode(true) as HTMLElement;
            clone.querySelectorAll('.code-copy-btn').forEach((el) => el.remove());
            text = clone.textContent ?? '';
          }
          try {
            await navigator.clipboard.writeText(text);
            btn.textContent = 'Copied';
            setTimeout(() => {
              btn.textContent = 'Copy';
            }, 1600);
          } catch {
            btn.textContent = 'Failed';
            setTimeout(() => {
              btn.textContent = 'Copy';
            }, 1600);
          }
        });
        pre.appendChild(btn);
      }
    };

    decorate();
    return {
      update() {
        decorate();
      },
    };
  }
</script>

<div class="message-list-shell">
  <div
    class="message-scroller"
    bind:this={scrollerEl}
    onscroll={handleScroll}
    role="log"
    aria-live="polite"
    aria-relevant="additions text"
  >
    <div class="message-inner">
      {#if hiddenCount > 0}
        <div class="load-earlier-bar">
          <button type="button" class="btn btn-sm" onclick={loadEarlier}>
            Load earlier turns ({hiddenCount} hidden)
          </button>
        </div>
      {/if}

      {#if loading && messages.length === 0}
        <div class="empty-chat-state">
          <p>Loading session transcript…</p>
        </div>
      {:else if messages.length === 0}
        <div class="empty-chat-state">
          <h3>Ready with {agentName}</h3>
          <p style="margin: 0; font-size: 13px;">
            Send a prompt, drop images/video/audio/files, or hold the mic to speak.
          </p>
        </div>
      {:else}
        {#each visibleMessages as msg (msg.id)}
          {@const safeMarkdownHtml = msg.role === 'user' ? '' : renderSafeMarkdown(msg.content)}
          <article class={`message-row ${msg.role}`}>
            <div class="message-bubble">
              <header class="message-header">
                <span class="message-role-label">
                  {msg.role === 'user'
                    ? 'You'
                    : msg.role === 'assistant'
                      ? agentName
                      : msg.toolName || msg.role}
                </span>
                <span class="mono">{formatTime(msg.timestamp)}</span>
              </header>

              {#if msg.thinking}
                <div class="collapsible-card">
                  <button
                    type="button"
                    class="collapsible-summary"
                    aria-expanded={Boolean(expandedThinking[msg.id])}
                    onclick={() => toggleThinking(msg.id)}
                  >
                    <span style="display: inline-flex; align-items: center; gap: 6px;">
                      <Brain size={13} />
                      <span>Reasoning ({msg.thinking.length} chars)</span>
                    </span>
                    {#if expandedThinking[msg.id]}
                      <ChevronDown size={14} />
                    {:else}
                      <ChevronRight size={14} />
                    {/if}
                  </button>
                  {#if expandedThinking[msg.id]}
                    <div class="collapsible-body">{msg.thinking}</div>
                  {/if}
                </div>
              {/if}

              {#if msg.toolCalls.length > 0}
                <div style="display: flex; flex-direction: column; gap: 6px;">
                  {#each msg.toolCalls as tool (tool.id)}
                    <div class="collapsible-card">
                      <button
                        type="button"
                        class="collapsible-summary"
                        aria-expanded={Boolean(expandedTools[tool.id])}
                        onclick={() => toggleTool(tool.id)}
                      >
                        <span style="display: inline-flex; align-items: center; gap: 6px;">
                          <Wrench size={13} />
                          <span class="mono">{tool.name}</span>
                          <span class={`tool-status-badge ${tool.status}`}>
                            {tool.status}
                          </span>
                          {#if tool.durationMs !== undefined}
                            <span class="mono" style="font-size: 11px; color: var(--text-muted);">
                              {tool.durationMs}ms
                            </span>
                          {/if}
                        </span>
                        {#if expandedTools[tool.id]}
                          <ChevronDown size={14} />
                        {:else}
                          <ChevronRight size={14} />
                        {/if}
                      </button>

                      {#if expandedTools[tool.id]}
                        <div class="collapsible-body">
                          <div>Args: {formatJson(tool.args)}</div>
                          {#if tool.result !== undefined}
                            <div style="margin-top: 6px; color: var(--text-primary);">
                              Result: {formatJson(tool.result)}
                            </div>
                          {/if}
                          {#if tool.error}
                            <div style="margin-top: 6px; color: #fda4af;">
                              Error: {tool.error}
                            </div>
                          {/if}
                        </div>
                      {/if}
                    </div>
                  {/each}
                </div>
              {/if}

              {#if msg.attachments.length > 0}
                <div class="message-attachments">
                  {#each msg.attachments as att (att.upload_id)}
                    {@const previewUrl = getUploadPreviewUrl(att)}
                    {@const mediaUrl = getUploadMediaUrl(att)}
                    <div class="media-card">
                      {#if att.kind === 'image' || att.mime_type.startsWith('image/')}
                        <img
                          src={resolveImagePreviewUrl(att, previewUrl)}
                          alt={att.filename}
                          loading="lazy"
                        />
                      {:else if att.kind === 'video' || att.mime_type.startsWith('video/')}
                        <!-- svelte-ignore a11y_media_has_caption -->
                        <video
                          controls
                          preload="metadata"
                          src={resolvePlayableMediaUrl(att, mediaUrl)}
                          poster={resolveVideoPosterUrl(att, previewUrl)}
                        ></video>
                      {:else if att.kind === 'audio' || att.mime_type.startsWith('audio/')}
                        <audio
                          controls
                          preload="metadata"
                          src={resolvePlayableMediaUrl(att, previewUrl)}
                        ></audio>
                      {:else}
                        <div
                          style="padding: 8px 10px; display: flex; align-items: center; gap: 6px; font-size: 12px;"
                        >
                          <FileIcon size={14} />
                          <span class="mono">{att.filename}</span>
                        </div>
                      {/if}
                      <div class="media-caption" title={att.agent_visible_path || att.filename}>
                        {att.filename}
                      </div>
                    </div>
                  {/each}
                </div>
              {/if}

              {#if msg.role === 'user'}
                {#if msg.content}
                  <p class="user-text">{msg.content}</p>
                {/if}
              {:else}
                {#if msg.content}
                  <div class="markdown-prose" use:enhanceCodeBlocks={safeMarkdownHtml}>
                    <!-- eslint-disable-next-line svelte/no-at-html-tags -->
                    {@html safeMarkdownHtml}
                    {#if msg.streaming}
                      <span class="streaming-cursor" aria-hidden="true"></span>
                    {/if}
                  </div>
                {:else if msg.streaming}
                  <div style="font-size: 13px; color: var(--text-secondary);">
                    Thinking<span class="streaming-cursor" aria-hidden="true"></span>
                  </div>
                {/if}
              {/if}

              {#if msg.error}
                <div class="alert-banner" role="alert" style="margin-top: 4px;">
                  <span>{msg.error}</span>
                </div>
              {/if}
            </div>
          </article>
        {/each}
      {/if}

      {#if pendingApproval}
        <ApprovalCard approval={pendingApproval} onRespond={onRespondApproval} />
      {/if}
    </div>
  </div>

  {#if !pinnedToBottom && messages.length > 0}
    <button
      type="button"
      class="btn btn-sm jump-latest-btn"
      onclick={jumpToLatest}
      aria-label="Jump to latest message"
    >
      <ArrowDown size={14} />
      <span>Jump to latest</span>
    </button>
  {/if}
</div>

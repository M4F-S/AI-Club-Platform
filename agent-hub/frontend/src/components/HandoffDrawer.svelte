<script lang="ts">
  import { Check, Copy, Download, Eye, FileEdit, PlusCircle, Save, X } from 'lucide-svelte';
  import type { HandoffRecord } from '../lib/api/types';
  import { renderSafeMarkdown } from '../lib/markdown';
  import { getHandoffSaveLabel } from '../lib/stores/chat.svelte';

  interface Props {
    record: HandoffRecord;
    onSave: (handoffId: string, markdown: string) => Promise<void> | Promise<unknown>;
    onStartBlankSession: () => Promise<void> | Promise<unknown>;
    onClose: () => void;
  }

  let { record, onSave, onStartBlankSession, onClose }: Props = $props();

  let activeTab = $state<'preview' | 'edit'>('preview');
  let draftMarkdown = $state('');
  let lastRecordId = $state('');
  let saving = $state(false);
  let savedNotice = $state(false);
  let copied = $state(false);

  $effect(() => {
    draftMarkdown = record.markdown;
    if (record.id !== lastRecordId) {
      lastRecordId = record.id;
      savedNotice = false;
    }
  });

  $effect(() => {
    function handleKeydown(event: KeyboardEvent): void {
      if (event.key === 'Escape') {
        onClose();
      }
    }
    window.addEventListener('keydown', handleKeydown);
    return () => window.removeEventListener('keydown', handleKeydown);
  });

  let isDirty = $derived(draftMarkdown !== record.markdown);
  let safeHtml = $derived(renderSafeMarkdown(draftMarkdown));

  async function handleSave(): Promise<void> {
    saving = true;
    savedNotice = false;
    try {
      const updated = await onSave(record.id, draftMarkdown);
      if (updated) {
        savedNotice = true;
      }
    } catch {
      savedNotice = false;
    } finally {
      saving = false;
    }
  }

  async function handleCopy(): Promise<void> {
    try {
      await navigator.clipboard.writeText(draftMarkdown);
      copied = true;
      setTimeout(() => {
        copied = false;
      }, 1800);
    } catch {
      // Clipboard API unavailable.
    }
  }

  function handleDownload(): void {
    const blob = new Blob([draftMarkdown], { type: 'text/markdown;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = `handoff-${record.id}.md`;
    document.body.appendChild(link);
    link.click();
    link.remove();
    URL.revokeObjectURL(url);
  }

  async function handleStartBlank(): Promise<void> {
    await onStartBlankSession();
    onClose();
  }

  function handleBackdropClick(event: MouseEvent): void {
    if (event.target === event.currentTarget) {
      onClose();
    }
  }
</script>

<!-- svelte-ignore a11y_no_noninteractive_element_interactions -->
<div
  class="drawer-backdrop"
  role="dialog"
  aria-modal="true"
  aria-labelledby="handoff-drawer-title"
  tabindex="-1"
  onclick={handleBackdropClick}
  onkeydown={(e) => {
    if (e.key === 'Escape') onClose();
  }}
>
  <section class="handoff-drawer">
    <header class="drawer-header">
      <div>
        <h2 id="handoff-drawer-title" style="margin: 0; font-size: 16px;">
          Session Handoff Brief
        </h2>
        <div class="mono" style="font-size: 11.5px; color: var(--text-secondary);">
          {record.id} · mode: {record.mode}
        </div>
      </div>

      <button
        type="button"
        class="btn btn-ghost btn-icon"
        onclick={onClose}
        aria-label="Close handoff drawer"
      >
        <X size={18} />
      </button>
    </header>

    <div class="drawer-meta mono">
      <span title={record.file_path}>Path: {record.file_path}</span>
      {#if record.sha256}
        <span title={record.sha256}>SHA-256: {record.sha256.slice(0, 12)}…</span>
      {/if}
    </div>

    <div class="drawer-tabs" role="tablist">
      <button
        type="button"
        role="tab"
        aria-selected={activeTab === 'preview'}
        class="drawer-tab"
        class:active={activeTab === 'preview'}
        onclick={() => (activeTab = 'preview')}
      >
        <Eye size={13} style="display: inline; vertical-align: -2px; margin-right: 5px;" />
        Rendered Preview
      </button>
      <button
        type="button"
        role="tab"
        aria-selected={activeTab === 'edit'}
        class="drawer-tab"
        class:active={activeTab === 'edit'}
        onclick={() => (activeTab = 'edit')}
      >
        <FileEdit size={13} style="display: inline; vertical-align: -2px; margin-right: 5px;" />
        Edit Markdown{isDirty ? ' •' : ''}
      </button>
    </div>

    <div class="drawer-body">
      {#if activeTab === 'preview'}
        <article class="markdown-prose">
          <!-- eslint-disable-next-line svelte/no-at-html-tags -->
          {@html safeHtml}
        </article>
      {:else}
        <label class="sr-only" for="handoff-markdown-editor">Handoff Markdown</label>
        <textarea
          id="handoff-markdown-editor"
          class="drawer-editor"
          bind:value={draftMarkdown}
          spellcheck={false}
        ></textarea>
      {/if}
    </div>

    <footer class="drawer-footer">
      <div class="drawer-footer-group">
        <button
          type="button"
          class="btn btn-primary btn-sm"
          disabled={saving || !isDirty}
          onclick={handleSave}
        >
          <Save size={14} />
          <span>{getHandoffSaveLabel(saving, savedNotice, isDirty)}</span>
        </button>

        <button type="button" class="btn btn-sm" onclick={handleCopy}>
          {#if copied}
            <Check size={14} />
            <span>Copied</span>
          {:else}
            <Copy size={14} />
            <span>Copy</span>
          {/if}
        </button>

        <button type="button" class="btn btn-sm" onclick={handleDownload}>
          <Download size={14} />
          <span>Download .md</span>
        </button>
      </div>

      <button type="button" class="btn btn-indigo btn-sm" onclick={handleStartBlank}>
        <PlusCircle size={14} />
        <span>Start Blank Session</span>
      </button>
    </footer>
  </section>
</div>

<script lang="ts">
  import { Check, Mic, Paperclip, RotateCcw, Send, Square, Trash2, X } from 'lucide-svelte';
  import { untrack } from 'svelte';
  import type { HubClient } from '../lib/api/client';
  import type { AttachmentRef } from '../lib/api/types';
  import { getPlatform, type AudioRecordingHandle } from '../lib/platform';
  import { canSubmitComposer } from '../lib/stores/chat.svelte';

  interface UploadItem {
    localId: string;
    file: Blob;
    filename: string;
    progress: number;
    status: 'uploading' | 'ready' | 'error';
    attachment?: AttachmentRef;
    error?: string;
    abortController?: AbortController;
  }

  interface Props {
    client: HubClient;
    agentId: string | null;
    isStreaming: boolean;
    disabled?: boolean;
    onSend: (prompt: string, attachments: AttachmentRef[]) => Promise<void>;
    onStop: () => Promise<void>;
  }

  let { client, agentId, isStreaming, disabled = false, onSend, onStop }: Props = $props();

  let prompt = $state('');
  let textareaEl: HTMLTextAreaElement | undefined = $state();
  let fileInputEl: HTMLInputElement | undefined = $state();
  let uploads = $state<UploadItem[]>([]);
  let isDragging = $state(false);
  let dragDepth = $state(0);

  // Voice recording state
  let voiceMode = $state<'transcribe' | 'voice_note'>('transcribe');
  let recordingHandle = $state<AudioRecordingHandle | null>(null);
  let recordingSeconds = $state(0);
  let processingVoice = $state(false);
  let voiceError = $state<string | null>(null);
  let recordTimer: ReturnType<typeof setInterval> | null = null;
  let localUploadSeq = 1;

  const RING_RADIUS = 8;
  const RING_CIRCUMFERENCE = 2 * Math.PI * RING_RADIUS;

  let readyAttachments = $derived(
    uploads
      .filter((u): u is UploadItem & { attachment: AttachmentRef } => u.status === 'ready' && Boolean(u.attachment))
      .map((u) => u.attachment),
  );
  let hasUploading = $derived(uploads.some((u) => u.status === 'uploading'));
  let canSend = $derived(
    canSubmitComposer({
      disabled,
      isStreaming,
      hasUploading,
      processingVoice,
      hasAgent: Boolean(agentId),
      prompt,
      readyAttachmentCount: readyAttachments.length,
    }),
  );

  let lastAgentId: string | null | undefined = undefined;
  $effect(() => {
    const currentAgent = agentId;
    if (lastAgentId !== undefined && lastAgentId !== currentAgent) {
      untrack(() => {
        for (const item of uploads) {
          item.abortController?.abort();
        }
        uploads = [];
      });
    }
    lastAgentId = currentAgent;
  });

  $effect(() => {
    return () => {
      if (recordTimer) {
        clearInterval(recordTimer);
        recordTimer = null;
      }
      recordingHandle?.cancel();
      for (const item of uploads) {
        item.abortController?.abort();
      }
    };
  });

  function resizeTextarea(): void {
    if (!textareaEl) return;
    textareaEl.style.height = 'auto';
    textareaEl.style.height = `${Math.min(180, textareaEl.scrollHeight)}px`;
  }

  function formatDuration(sec: number): string {
    const mins = Math.floor(sec / 60);
    const rem = sec % 60;
    return `${String(mins).padStart(2, '0')}:${String(rem).padStart(2, '0')}`;
  }

  async function queueFiles(fileList: FileList | File[]): Promise<void> {
    if (!agentId) return;
    const files = Array.from(fileList);
    for (const file of files) {
      await uploadBlob(file, file.name);
    }
  }

  async function uploadBlob(blob: Blob, filename: string): Promise<AttachmentRef | null> {
    const targetAgentId = agentId;
    if (!targetAgentId) return null;
    const localId = `upl-local-${localUploadSeq++}`;
    const controller = new AbortController();

    uploads = [
      ...uploads,
      {
        localId,
        file: blob,
        filename,
        progress: 0,
        status: 'uploading',
        abortController: controller,
      },
    ];

    try {
      const attachment = await client.uploadFileChunked(targetAgentId, blob, filename, {
        mimeType: blob.type || undefined,
        signal: controller.signal,
        onProgress: (p) => {
          if (controller.signal.aborted || agentId !== targetAgentId) return;
          uploads = uploads.map((u) =>
            u.localId === localId ? { ...u, progress: p.percent } : u,
          );
        },
      });
      if (controller.signal.aborted || agentId !== targetAgentId) {
        uploads = uploads.filter((u) => u.localId !== localId);
        return null;
      }
      uploads = uploads.map((u) =>
        u.localId === localId
          ? { ...u, progress: 100, status: 'ready', attachment, abortController: undefined }
          : u,
      );
      return attachment;
    } catch (err) {
      if (controller.signal.aborted || agentId !== targetAgentId) {
        uploads = uploads.filter((u) => u.localId !== localId);
        return null;
      }
      const message = err instanceof Error ? err.message : 'Upload failed';
      uploads = uploads.map((u) =>
        u.localId === localId
          ? { ...u, status: 'error', error: message, abortController: undefined }
          : u,
      );
      return null;
    }
  }

  function removeUpload(localId: string): void {
    const found = uploads.find((u) => u.localId === localId);
    found?.abortController?.abort();
    uploads = uploads.filter((u) => u.localId !== localId);
  }

  async function retryUpload(localId: string): Promise<void> {
    const found = uploads.find((u) => u.localId === localId);
    if (!found) return;
    uploads = uploads.filter((u) => u.localId !== localId);
    await uploadBlob(found.file, found.filename);
  }

  async function handleFilePickerChange(event: Event): Promise<void> {
    const input = event.currentTarget as HTMLInputElement;
    if (input.files && input.files.length > 0) {
      await queueFiles(input.files);
      input.value = '';
    }
  }

  function handleDragEnter(event: DragEvent): void {
    event.preventDefault();
    dragDepth += 1;
    isDragging = true;
  }

  function handleDragOver(event: DragEvent): void {
    event.preventDefault();
  }

  function handleDragLeave(event: DragEvent): void {
    event.preventDefault();
    dragDepth = Math.max(0, dragDepth - 1);
    if (dragDepth === 0) {
      isDragging = false;
    }
  }

  async function handleDrop(event: DragEvent): Promise<void> {
    event.preventDefault();
    dragDepth = 0;
    isDragging = false;
    if (event.dataTransfer?.files && event.dataTransfer.files.length > 0) {
      await queueFiles(event.dataTransfer.files);
    }
  }

  async function startVoiceRecording(): Promise<void> {
    if (recordingHandle || processingVoice || !agentId) return;
    voiceError = null;
    try {
      const platform = getPlatform();
      await platform.hapticTap('light');
      const handle = await platform.recordAudio({
        mimeType: platform.getSupportedAudioMime(),
      });
      recordingHandle = handle;
      recordingSeconds = 0;
      recordTimer = setInterval(() => {
        recordingSeconds = Math.floor((Date.now() - handle.startedAt) / 1000);
      }, 250);
    } catch (err) {
      voiceError = err instanceof Error ? err.message : 'Microphone unavailable.';
    }
  }

  function cancelVoiceRecording(): void {
    if (recordTimer) {
      clearInterval(recordTimer);
      recordTimer = null;
    }
    recordingHandle?.cancel();
    recordingHandle = null;
    recordingSeconds = 0;
  }

  async function finishVoiceRecording(): Promise<void> {
    const handle = recordingHandle;
    if (!handle) return;
    if (recordTimer) {
      clearInterval(recordTimer);
      recordTimer = null;
    }
    recordingHandle = null;
    processingVoice = true;
    voiceError = null;

    try {
      const platform = getPlatform();
      await platform.hapticTap('medium');
      const recorded = await handle.stop();

      if (voiceMode === 'transcribe') {
        const res = await client.transcribeVoice(
          recorded.blob,
          recorded.filename,
          agentId ?? undefined,
        );
        const transcript = (res.transcript ?? '').trim();
        if (transcript) {
          prompt = prompt.trim() ? `${prompt.trim()} ${transcript}` : transcript;
          queueMicrotask(resizeTextarea);
        }
      } else {
        const uploaded = await uploadBlob(recorded.blob, recorded.filename);
        if (uploaded && prompt.trim() === '' && uploads.every((u) => u.status === 'ready')) {
          processingVoice = false;
          await submitPrompt(true);
        }
      }
    } catch (err) {
      voiceError = err instanceof Error ? err.message : 'Voice processing failed.';
    } finally {
      processingVoice = false;
      recordingSeconds = 0;
    }
  }

  async function submitPrompt(bypassVoiceLock = false): Promise<void> {
    const allowed = canSubmitComposer({
      disabled,
      isStreaming,
      hasUploading,
      processingVoice: bypassVoiceLock ? false : processingVoice,
      hasAgent: Boolean(agentId),
      prompt,
      readyAttachmentCount: readyAttachments.length,
    });
    if (!allowed) return;
    const textToSend = prompt.trim();
    const attachmentsToSend = [...readyAttachments];
    prompt = '';
    uploads = uploads.filter((u) => u.status !== 'ready');
    if (textareaEl) {
      textareaEl.style.height = 'auto';
    }
    await getPlatform().hapticTap('light');
    await onSend(textToSend, attachmentsToSend);
  }

  async function handleSubmit(): Promise<void> {
    await submitPrompt(false);
  }

  function handleKeydown(event: KeyboardEvent): void {
    if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      void handleSubmit();
    }
  }
</script>

<div
  class="composer-wrap"
  class:dragging={isDragging}
  role="region"
  aria-label="Message composer"
  ondragenter={handleDragEnter}
  ondragover={handleDragOver}
  ondragleave={handleDragLeave}
  ondrop={handleDrop}
>
  <div class="composer-inner">
    {#if voiceError}
      <div class="alert-banner" role="alert">
        <span>{voiceError}</span>
        <button
          type="button"
          class="btn btn-ghost btn-sm"
          onclick={() => (voiceError = null)}
          aria-label="Dismiss voice error"
        >
          <X size={13} />
        </button>
      </div>
    {/if}

    {#if uploads.length > 0}
      <div class="upload-queue" aria-label="Attached files">
        {#each uploads as item (item.localId)}
          {@const dashOffset = RING_CIRCUMFERENCE * (1 - item.progress / 100)}
          <div class="upload-chip" class:error={item.status === 'error'}>
            {#if item.status === 'uploading'}
              <svg class="progress-ring" viewBox="0 0 22 22" aria-label={`${item.progress}% uploaded`}>
                <circle
                  cx="11"
                  cy="11"
                  r={RING_RADIUS}
                  fill="none"
                  stroke="rgba(148,163,184,0.22)"
                  stroke-width="2.5"
                />
                <circle
                  cx="11"
                  cy="11"
                  r={RING_RADIUS}
                  fill="none"
                  stroke="var(--accent)"
                  stroke-width="2.5"
                  stroke-dasharray={RING_CIRCUMFERENCE}
                  stroke-dashoffset={dashOffset}
                  stroke-linecap="round"
                />
              </svg>
            {:else if item.status === 'ready'}
              <Check size={14} style="color: var(--tier-green); flex-shrink: 0;" />
            {:else}
              <button
                type="button"
                class="btn btn-ghost btn-sm"
                style="padding: 2px; min-height: 22px;"
                onclick={() => retryUpload(item.localId)}
                title={item.error || 'Retry upload'}
                aria-label={`Retry ${item.filename}`}
              >
                <RotateCcw size={13} />
              </button>
            {/if}

            <span class="upload-chip-name" title={item.error || item.filename}>
              {item.filename}
            </span>

            {#if item.status === 'uploading'}
              <span class="mono" style="font-size: 10.5px; color: var(--text-muted);">
                {item.progress}%
              </span>
            {/if}

            <button
              type="button"
              class="btn btn-ghost btn-sm"
              style="padding: 2px; min-height: 22px;"
              onclick={() => removeUpload(item.localId)}
              aria-label={`Remove ${item.filename}`}
            >
              <X size={13} />
            </button>
          </div>
        {/each}
      </div>
    {/if}

    {#if recordingHandle}
      <div class="voice-bar" role="status" aria-live="polite">
        <div class="voice-live-left">
          <div class="waveform-bars" aria-hidden="true">
            <span></span><span></span><span></span><span></span><span></span>
          </div>
          <span class="mono" style="font-weight: 700; color: #fda4af;">
            REC {formatDuration(recordingSeconds)}
          </span>
        </div>

        <div style="display: flex; align-items: center; gap: 8px; flex-wrap: wrap;">
          <div class="voice-mode-toggle" role="radiogroup" aria-label="Voice delivery mode">
            <button
              type="button"
              role="radio"
              aria-checked={voiceMode === 'transcribe'}
              class="voice-mode-btn"
              class:active={voiceMode === 'transcribe'}
              onclick={() => (voiceMode = 'transcribe')}
            >
              Transcribe to text
            </button>
            <button
              type="button"
              role="radio"
              aria-checked={voiceMode === 'voice_note'}
              class="voice-mode-btn"
              class:active={voiceMode === 'voice_note'}
              onclick={() => (voiceMode = 'voice_note')}
            >
              Send voice note
            </button>
          </div>

          <button
            type="button"
            class="btn btn-ghost btn-sm"
            onclick={cancelVoiceRecording}
            aria-label="Cancel voice recording"
          >
            <Trash2 size={14} />
            <span>Cancel</span>
          </button>

          <button
            type="button"
            class="btn btn-primary btn-sm"
            onclick={finishVoiceRecording}
          >
            <Check size={14} />
            <span>{voiceMode === 'transcribe' ? 'Transcribe' : 'Send Voice'}</span>
          </button>
        </div>
      </div>
    {/if}

    <div class="composer-box">
      <input
        bind:this={fileInputEl}
        type="file"
        multiple
        accept="image/*,video/*,audio/*,*/*"
        class="sr-only"
        onchange={handleFilePickerChange}
      />

      <button
        type="button"
        class="btn btn-ghost btn-icon"
        onclick={() => fileInputEl?.click()}
        disabled={disabled || !agentId}
        title="Attach files, images, video, or audio"
        aria-label="Attach files"
      >
        <Paperclip size={18} />
      </button>

      <textarea
        bind:this={textareaEl}
        class="composer-textarea"
        rows={1}
        placeholder={
          processingVoice
            ? 'Processing voice audio…'
            : 'Message agent… (Enter to send, Shift+Enter for newline)'
        }
        bind:value={prompt}
        oninput={resizeTextarea}
        onkeydown={handleKeydown}
        disabled={disabled || !agentId}
        aria-label="Message prompt"
      ></textarea>

      <div class="composer-controls">
        {#if !recordingHandle}
          <button
            type="button"
            class="btn btn-ghost btn-icon"
            onclick={startVoiceRecording}
            disabled={disabled || !agentId || processingVoice}
            title={`Voice input (${voiceMode === 'transcribe' ? 'Transcribe to text' : 'Send voice note'})`}
            aria-label="Start voice recording"
          >
            <Mic size={18} />
          </button>
        {/if}

        {#if isStreaming}
          <button
            type="button"
            class="btn btn-danger btn-icon"
            onclick={onStop}
            title="Stop active run"
            aria-label="Stop active run"
          >
            <Square size={15} />
          </button>
        {:else}
          <button
            type="button"
            class="btn btn-primary btn-icon"
            disabled={!canSend}
            onclick={handleSubmit}
            title="Send message"
            aria-label="Send message"
          >
            <Send size={16} />
          </button>
        {/if}
      </div>
    </div>

    <div class="composer-meta-row">
      <span>Drag &amp; drop multimodal files (5 MiB resumable chunks)</span>
      <div class="voice-mode-toggle" role="radiogroup" aria-label="Default mic mode">
        <button
          type="button"
          role="radio"
          aria-checked={voiceMode === 'transcribe'}
          class="voice-mode-btn"
          class:active={voiceMode === 'transcribe'}
          onclick={() => (voiceMode = 'transcribe')}
        >
          Transcribe to text
        </button>
        <button
          type="button"
          role="radio"
          aria-checked={voiceMode === 'voice_note'}
          class="voice-mode-btn"
          class:active={voiceMode === 'voice_note'}
          onclick={() => (voiceMode = 'voice_note')}
        >
          Send voice note
        </button>
      </div>
    </div>
  </div>
</div>

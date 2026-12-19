<script lang="ts">
  import { PanelLeft, RefreshCw, X } from 'lucide-svelte';
  import type { ChatStore } from '../lib/stores/chat.svelte';
  import Composer from './Composer.svelte';
  import HandoffDrawer from './HandoffDrawer.svelte';
  import HandoffToolbar from './HandoffToolbar.svelte';
  import VirtualMessageList from './VirtualMessageList.svelte';

  interface Props {
    chat: ChatStore;
    showSidebarToggle?: boolean;
    onToggleSidebar?: () => void;
  }

  let { chat, showSidebarToggle = false, onToggleSidebar }: Props = $props();

  // Keep --kb-offset synchronized with mobile soft keyboard via visualViewport
  $effect(() => {
    if (typeof window === 'undefined' || !window.visualViewport) return;
    const vv = window.visualViewport;

    const updateKeyboardOffset = () => {
      const keyboardHeight = Math.max(
        0,
        Math.round(window.innerHeight - vv.height - vv.offsetTop),
      );
      document.documentElement.style.setProperty('--kb-offset', `${keyboardHeight}px`);
    };

    updateKeyboardOffset();
    vv.addEventListener('resize', updateKeyboardOffset);
    vv.addEventListener('scroll', updateKeyboardOffset);

    return () => {
      vv.removeEventListener('resize', updateKeyboardOffset);
      vv.removeEventListener('scroll', updateKeyboardOffset);
      document.documentElement.style.setProperty('--kb-offset', '0px');
    };
  });

  // Live 10-second background sync when viewing a Telegram-shared session so messages sent
  // from Telegram appear automatically without refreshing the page.
  $effect(() => {
    const isTg = Boolean(chat.activeSession?.is_telegram_active);
    const sid = chat.activeSession?.id;
    if (!isTg || !sid) return;
    const timer = setInterval(() => {
      void chat.syncActiveSession(true);
    }, 10_000);
    return () => clearInterval(timer);
  });
</script>

<section class="chat-pane" aria-label="Agent chat workspace">
  <header class="chat-header">
    <div class="chat-header-top">
      <div class="chat-agent-identity">
        {#if showSidebarToggle && onToggleSidebar}
          <button
            type="button"
            class="btn btn-ghost btn-icon"
            onclick={onToggleSidebar}
            aria-label="Toggle agents sidebar"
          >
            <PanelLeft size={18} />
          </button>
        {/if}

        <span
          class="status-dot"
          class:online={Boolean(chat.activeAgent?.online)}
          class:offline={chat.activeAgent ? !chat.activeAgent.online : false}
        ></span>

        <div class="chat-agent-titles">
          <div class="chat-agent-name">
            <span>{chat.activeAgent?.name ?? 'Select an Agent'}</span>
            {#if chat.activeAgent}
              <span class={`runtime-badge ${chat.activeAgent.runtime_type}`}>
                {chat.activeAgent.model}
              </span>
            {/if}
            {#if chat.activeSession?.is_telegram_active}
              <span class="telegram-sync-badge" title="Shared conversation log with Telegram — switches seamlessly">
                <span class="telegram-pulse-dot" aria-hidden="true"></span>
                <span>Telegram Synced</span>
              </span>
              <button
                type="button"
                class="btn btn-ghost btn-sm sync-btn"
                onclick={() => chat.syncActiveSession(false)}
                disabled={chat.syncingSession || chat.isStreaming}
                title="Pull latest Telegram messages now"
                aria-label="Sync Telegram messages"
              >
                <RefreshCw size={12} class={chat.syncingSession ? 'spin-icon' : ''} />
              </button>
            {/if}
          </div>
          <div class="chat-session-label">
            {#if chat.activeSession}
              {chat.activeSession.title || chat.activeSession.id}
            {:else if chat.activeAgent}
              {chat.activeAgent.role}
            {:else}
              Fleet command workspace
            {/if}
          </div>
        </div>
      </div>

      <HandoffToolbar {chat} />
    </div>

    {#if chat.error}
      <div class="alert-banner" role="alert">
        <span>{chat.error}</span>
        <button
          type="button"
          class="btn btn-ghost btn-sm"
          onclick={() => chat.clearError()}
          aria-label="Dismiss error"
        >
          <X size={13} />
        </button>
      </div>
    {/if}
  </header>

  <VirtualMessageList
    client={chat.client}
    sessionId={chat.activeSession?.id ?? null}
    agentName={chat.activeAgent?.name ?? 'Agent'}
    messages={chat.messages}
    pendingApproval={chat.pendingApproval}
    loading={chat.loadingSession}
    onRespondApproval={(choice, totp) => chat.respondApproval(choice, totp)}
  />

  <Composer
    client={chat.client}
    agentId={chat.activeAgentId}
    isStreaming={chat.isStreaming}
    disabled={chat.loadingSession || Boolean(chat.handoffProgress?.active)}
    onSend={(text, attachments) => chat.sendTurn(text, attachments)}
    onStop={() => chat.stopActiveRun()}
  />

  {#if chat.handoffDrawerRecord}
    <HandoffDrawer
      record={chat.handoffDrawerRecord}
      onSave={(id, md) => chat.saveHandoffEdits(id, md)}
      onStartBlankSession={() => chat.createNewSession('')}
      onClose={() => chat.closeHandoffDrawer()}
    />
  {/if}
</section>

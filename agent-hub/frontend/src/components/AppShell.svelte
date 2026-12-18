<script lang="ts">
  import { untrack } from 'svelte';
  import CalendarClock from 'lucide-svelte/icons/calendar-clock';
  import Inbox from 'lucide-svelte/icons/inbox';
  import LogOut from 'lucide-svelte/icons/log-out';
  import MessageSquare from 'lucide-svelte/icons/message-square';
  import PanelLeft from 'lucide-svelte/icons/panel-left';
  import Server from 'lucide-svelte/icons/server';
  import Settings from 'lucide-svelte/icons/settings';
  import Shield from 'lucide-svelte/icons/shield';
  import Sparkles from 'lucide-svelte/icons/sparkles';
  import X from 'lucide-svelte/icons/x';
  import type { AuthStore } from '../lib/stores/auth.svelte';
  import type { ChatStore } from '../lib/stores/chat.svelte';
  import {
    formatBytes,
    formatRelativeTime,
    parseDeepLink,
    type DeepLinkTarget,
    type NavTab,
    type OpsStore,
  } from '../lib/stores/ops.svelte';
  import AgentSidebar from './AgentSidebar.svelte';
  import ChatPane from './ChatPane.svelte';
  import CronView from './CronView.svelte';
  import InboxView from './InboxView.svelte';
  import SettingsView from './SettingsView.svelte';
  import VpsView from './VpsView.svelte';

  interface Props {
    auth: AuthStore;
    chat: ChatStore;
    ops: OpsStore;
    onLogout: () => Promise<void> | void;
  }

  let { auth, chat, ops, onLogout }: Props = $props();

  let activeTab = $state<NavTab>('chats');
  let mobileSidebarOpen = $state(false);
  let rightRailOpen = $state(true);

  const NAV_ITEMS: ReadonlyArray<{ id: NavTab; label: string }> = [
    { id: 'chats', label: 'Chats' },
    { id: 'inbox', label: 'Inbox' },
    { id: 'vps', label: 'VPS' },
    { id: 'crons', label: 'Crons' },
    { id: 'settings', label: 'Settings' },
  ];

  async function applyDeepLink(target: DeepLinkTarget | null): Promise<void> {
    if (!target) return;
    activeTab = target.tab;
    mobileSidebarOpen = false;
    if (target.tab === 'chats' && target.agentId) {
      if (chat.agents.length === 0) {
        await chat.loadAgents();
      }
      await chat.selectAgent(target.agentId);
      if (target.sessionId) {
        await chat.selectSession(target.sessionId);
      }
    }
  }

  // Deep-link initial tab/session (e.g. from Service Worker notification click)
  $effect(() => {
    if (typeof window === 'undefined') return;
    const initial = parseDeepLink(
      `${window.location.pathname}${window.location.search}`,
      window.location.origin,
    );
    if (initial) {
      untrack(() => {
        void applyDeepLink(initial);
      });
    }

    const onPopState = () => {
      const next = parseDeepLink(
        `${window.location.pathname}${window.location.search}`,
        window.location.origin,
      );
      if (next) void applyDeepLink(next);
    };
    window.addEventListener('popstate', onPopState);
    return () => window.removeEventListener('popstate', onPopState);
  });

  // Sync mobile soft keyboard offset globally via visualViewport
  $effect(() => {
    if (typeof window === 'undefined' || !window.visualViewport) return;
    const vv = window.visualViewport;
    const updateOffset = () => {
      const kb = Math.max(0, Math.round(window.innerHeight - vv.height - vv.offsetTop));
      document.documentElement.style.setProperty('--kb-offset', `${kb}px`);
    };
    updateOffset();
    vv.addEventListener('resize', updateOffset);
    vv.addEventListener('scroll', updateOffset);
    return () => {
      vv.removeEventListener('resize', updateOffset);
      vv.removeEventListener('scroll', updateOffset);
      document.documentElement.style.setProperty('--kb-offset', '0px');
    };
  });

  // Boot initial data & background polling strictly keyed on auth.authenticated
  $effect(() => {
    if (!auth.authenticated) return;
    untrack(() => {
      void chat.loadAgents();
      void ops.loadVpsMetrics();
      void ops.loadInbox();
      void ops.loadCrons();
      ops.startPolling(15_000);
    });
    return () => {
      ops.stopPolling();
    };
  });

  function selectTab(tab: NavTab): void {
    activeTab = tab;
    mobileSidebarOpen = false;
    if (tab === 'vps' && !ops.metrics) {
      void ops.loadVpsMetrics();
    } else if (tab === 'crons' && ops.crons.length === 0) {
      void ops.loadCrons();
    } else if (tab === 'inbox') {
      void ops.loadInbox();
    }
    if (typeof window !== 'undefined' && typeof window.history?.replaceState === 'function') {
      const url = new URL(window.location.href);
      url.pathname = '/';
      url.searchParams.set('tab', tab);
      url.searchParams.delete('agent');
      url.searchParams.delete('session');
      window.history.replaceState({}, '', url.toString());
    }
  }

  async function handleInboxLink(linkUrl: string): Promise<void> {
    const parsed = parseDeepLink(linkUrl);
    if (parsed) {
      selectTab(parsed.tab);
      await applyDeepLink(parsed);
      return;
    }
    selectTab('chats');
  }
</script>

{#snippet navIcon(id: NavTab, size: number)}
  {#if id === 'chats'}
    <MessageSquare {size} />
  {:else if id === 'inbox'}
    <Inbox {size} />
  {:else if id === 'vps'}
    <Server {size} />
  {:else if id === 'crons'}
    <CalendarClock {size} />
  {:else}
    <Settings {size} />
  {/if}
{/snippet}

<div class="app-shell">
  <header class="shell-topbar">
    <div class="topbar-left">
      <div class="topbar-brand">
        <span class="topbar-logo" aria-hidden="true">
          <Shield size={15} />
        </span>
        <span class="topbar-title">Sovereign Hub</span>
      </div>

      <nav class="desktop-nav" aria-label="Primary navigation">
        {#each NAV_ITEMS as item (item.id)}
          <button
            type="button"
            class="desktop-nav-btn"
            class:active={activeTab === item.id}
            aria-current={activeTab === item.id ? 'page' : undefined}
            onclick={() => selectTab(item.id)}
          >
            {@render navIcon(item.id, 14)}
            <span>{item.label}</span>
            {#if item.id === 'inbox' && ops.unreadCount > 0}
              <span class="nav-badge mono" aria-label={`${ops.unreadCount} unread`}>
                {ops.unreadCount > 99 ? '99+' : ops.unreadCount}
              </span>
            {/if}
          </button>
        {/each}
      </nav>
    </div>

    <div class="topbar-right">
      {#if ops.metrics}
        <button
          type="button"
          class="vps-mini-pills"
          onclick={() => selectTab('vps')}
          title="Open VPS Telemetry"
          aria-label="Live VPS telemetry summary"
        >
          <span class={`mini-pill ${ops.cpuTier} mono`}>
            CPU {ops.metrics.cpu_pct.toFixed(0)}%
          </span>
          <span class={`mini-pill mini-pill--secondary ${ops.memTier} mono`}>
            RAM {formatBytes(ops.metrics.mem_used_bytes)}
          </span>
          <span class={`mini-pill mini-pill--secondary ${ops.diskTier} mono`}>
            SSD {ops.metrics.disk_pct.toFixed(0)}%
          </span>
        </button>
      {/if}

      {#if auth.demoMode}
        <span class="demo-pill" title="Running with deterministic offline demo data">
          <Sparkles size={11} />
          <span>Demo</span>
        </span>
      {/if}

      {#if activeTab === 'chats'}
        <button
          type="button"
          class="btn btn-ghost btn-icon rail-toggle-btn"
          onclick={() => (rightRailOpen = !rightRailOpen)}
          title={rightRailOpen ? 'Hide telemetry & handoff rail' : 'Show telemetry & handoff rail'}
          aria-label={rightRailOpen ? 'Hide right inspector' : 'Show right inspector'}
        >
          <PanelLeft size={16} />
        </button>
      {/if}

      <button
        type="button"
        class="btn btn-ghost btn-sm topbar-logout"
        onclick={onLogout}
        title="Sign out"
        aria-label="Sign out"
      >
        <LogOut size={14} />
        <span class="logout-label">Sign out</span>
      </button>
    </div>
  </header>

  <main class="shell-body">
    {#if activeTab === 'chats'}
      <div class="cockpit-layout" class:rail-collapsed={!rightRailOpen}>
        <!-- Desktop persistent left sidebar -->
        <div class="cockpit-left">
          <AgentSidebar {chat} />
        </div>

        <!-- Mobile slide-over agent/session drawer -->
        {#if mobileSidebarOpen}
          <!-- svelte-ignore a11y_no_noninteractive_element_interactions -->
          <div
            class="mobile-drawer-backdrop"
            role="dialog"
            aria-modal="true"
            aria-label="Agents and sessions drawer"
            tabindex="-1"
            onclick={(e) => {
              if (e.target === e.currentTarget) mobileSidebarOpen = false;
            }}
            onkeydown={(e) => {
              if (e.key === 'Escape') mobileSidebarOpen = false;
            }}
          >
            <div class="mobile-drawer-panel">
              <div class="mobile-drawer-close">
                <span class="mono" style="font-size: 12px; color: var(--text-secondary);">
                  Fleet &amp; Sessions
                </span>
                <button
                  type="button"
                  class="btn btn-ghost btn-icon"
                  onclick={() => (mobileSidebarOpen = false)}
                  aria-label="Close fleet drawer"
                >
                  <X size={16} />
                </button>
              </div>
              <AgentSidebar {chat} onSelect={() => (mobileSidebarOpen = false)} />
            </div>
          </div>
        {/if}

        <!-- Center ChatPane -->
        <div class="cockpit-center">
          <ChatPane
            {chat}
            showSidebarToggle={true}
            onToggleSidebar={() => (mobileSidebarOpen = !mobileSidebarOpen)}
          />
        </div>

        <!-- Collapsible Desktop Right Rail (>=1024px): Live VPS mini-gauges + Handoff history -->
        {#if rightRailOpen}
          <aside class="cockpit-rail" aria-label="Telemetry and handoff inspector">
            <section class="rail-section">
              <div class="rail-heading">
                <span>Live VPS</span>
                <button
                  type="button"
                  class="btn btn-ghost btn-sm"
                  onclick={() => selectTab('vps')}
                >
                  Details
                </button>
              </div>

              {#if ops.metrics}
                <div class="rail-gauges">
                  <div class="rail-gauge-row">
                    <div class="rail-gauge-top">
                      <span>CPU</span>
                      <span class="mono">{ops.metrics.cpu_pct.toFixed(1)}%</span>
                    </div>
                    <div class="gauge-track">
                      <div
                        class={`gauge-fill ${ops.cpuTier}`}
                        style={`width: ${Math.min(100, ops.metrics.cpu_pct)}%`}
                      ></div>
                    </div>
                  </div>

                  <div class="rail-gauge-row">
                    <div class="rail-gauge-top">
                      <span>RAM</span>
                      <span class="mono">{ops.memPct.toFixed(0)}%</span>
                    </div>
                    <div class="gauge-track">
                      <div
                        class={`gauge-fill ${ops.memTier}`}
                        style={`width: ${Math.min(100, ops.memPct)}%`}
                      ></div>
                    </div>
                  </div>

                  <div class="rail-gauge-row">
                    <div class="rail-gauge-top">
                      <span>Root SSD</span>
                      <span class="mono">{ops.metrics.disk_pct.toFixed(1)}%</span>
                    </div>
                    <div class="gauge-track">
                      <div
                        class={`gauge-fill ${ops.diskTier}`}
                        style={`width: ${Math.min(100, ops.metrics.disk_pct)}%`}
                      ></div>
                    </div>
                  </div>

                  <div class="rail-load mono">
                    Load {ops.metrics.load1.toFixed(2)} / {ops.metrics.load5.toFixed(2)} / {ops.metrics.load15.toFixed(2)}
                  </div>
                </div>
              {:else}
                <p class="rail-empty">Loading telemetry…</p>
              {/if}
            </section>

            <section class="rail-section rail-section--grow">
              <div class="rail-heading">
                <span>Handoff History ({chat.handoffHistory.length})</span>
              </div>

              {#if chat.handoffHistory.length > 0}
                <div class="rail-handoff-list">
                  {#each chat.handoffHistory as record (record.id)}
                    <button
                      type="button"
                      class="rail-handoff-item"
                      onclick={() => chat.openHandoffRecord(record)}
                    >
                      <div class="rail-handoff-top">
                        <span class="mono">{record.id}</span>
                        <span class="layer-tag">{record.mode}</span>
                      </div>
                      <div class="rail-handoff-sub mono">
                        {formatRelativeTime(record.created_at)}
                        {#if record.target_session_id}
                          · → {record.target_session_id.slice(0, 12)}
                        {/if}
                      </div>
                    </button>
                  {/each}
                </div>
              {:else}
                <p class="rail-empty">
                  No handoffs yet for {chat.activeAgent?.name ?? 'this agent'}. Use the toolbar
                  above to synthesize a handoff brief.
                </p>
              {/if}
            </section>
          </aside>
        {/if}
      </div>
    {:else if activeTab === 'inbox'}
      <div class="ops-workspace-scroll">
        <InboxView {ops} onOpenLink={handleInboxLink} />
      </div>
    {:else if activeTab === 'vps'}
      <div class="ops-workspace-scroll">
        <VpsView {ops} {auth} />
      </div>
    {:else if activeTab === 'crons'}
      <div class="ops-workspace-scroll">
        <CronView {ops} {auth} />
      </div>
    {:else}
      <div class="ops-workspace-scroll">
        <SettingsView {auth} {ops} {onLogout} />
      </div>
    {/if}
  </main>

  <!-- Native-style Mobile Bottom Navigation (<768px) -->
  <nav class="mobile-bottom-nav" aria-label="Mobile navigation">
    {#each NAV_ITEMS as item (item.id)}
      <button
        type="button"
        class="mobile-nav-btn"
        class:active={activeTab === item.id}
        aria-current={activeTab === item.id ? 'page' : undefined}
        onclick={() => selectTab(item.id)}
      >
        <span class="mobile-nav-icon-wrap">
          {@render navIcon(item.id, 18)}
          {#if item.id === 'inbox' && ops.unreadCount > 0}
            <span class="mobile-nav-badge mono">
              {ops.unreadCount > 99 ? '99+' : ops.unreadCount}
            </span>
          {/if}
        </span>
        <span class="mobile-nav-label">{item.label}</span>
      </button>
    {/each}
  </nav>
</div>

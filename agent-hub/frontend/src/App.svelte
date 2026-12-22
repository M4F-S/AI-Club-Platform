<script lang="ts">
  import Shield from 'lucide-svelte/icons/shield';
  import AppShell from './components/AppShell.svelte';
  import LoginView from './components/LoginView.svelte';
  import { HubClient } from './lib/api/client';
  import { AuthStore } from './lib/stores/auth.svelte';
  import { ChatStore } from './lib/stores/chat.svelte';
  import { MissionStore } from './lib/stores/mission.svelte';
  import { OpsStore } from './lib/stores/ops.svelte';

  const client = new HubClient();
  const auth = new AuthStore(client);
  const chat = new ChatStore(client);
  const ops = new OpsStore(client);
  const mission = new MissionStore(client, chat, ops);

  $effect(() => {
    void auth.checkSession();
    if (
      typeof navigator !== 'undefined' &&
      'serviceWorker' in navigator &&
      typeof window !== 'undefined' &&
      window.location.protocol !== 'file:'
    ) {
      navigator.serviceWorker.register('/sw.js', { scope: '/' }).catch(() => {
        // Ignore service worker registration errors in dev/sandboxed contexts.
      });
    }
    return () => {
      mission.disconnectStream();
      chat.destroy();
      ops.stopPolling();
    };
  });

  async function handleLogout(): Promise<void> {
    mission.reset();
    chat.destroy();
    ops.reset();
    await auth.logout();
  }
</script>

{#if auth.initializing}
  <main class="boot-screen" aria-busy="true">
    <div class="boot-card">
      <div class="login-logo" aria-hidden="true">
        <Shield size={22} />
      </div>
      <div class="boot-title">Sovereign Agent Hub</div>
      <div class="boot-sub mono">Verifying encrypted session…</div>
    </div>
  </main>
{:else if !auth.authenticated}
  <LoginView {auth} />
{:else}
  <AppShell {auth} {chat} {ops} {mission} onLogout={handleLogout} />
{/if}

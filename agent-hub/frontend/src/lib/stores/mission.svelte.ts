import type { HubClient } from '../api/client';
import type {
  ActiveRunSummary,
  AgentSpendEntry,
  ApprovalChoice,
  HubEvent,
  MissionAgentCard,
  MissionPendingApproval,
  VpsMetricsSnapshot,
} from '../api/types';
import type { ChatStore } from './chat.svelte';
import type { OpsStore } from './ops.svelte';

export class MissionStore {
  readonly client: HubClient;
  readonly chat: ChatStore;
  readonly ops: OpsStore;

  agents = $state<MissionAgentCard[]>([]);
  activeRuns = $state<ActiveRunSummary[]>([]);
  pendingApprovals = $state<MissionPendingApproval[]>([]);
  recentEvents = $state<HubEvent[]>([]);
  totalCostUsd = $state<number>(0);
  totalInputTokens = $state<number>(0);
  totalOutputTokens = $state<number>(0);
  spendByAgent = $state<AgentSpendEntry[]>([]);

  loading = $state<boolean>(false);
  streamConnected = $state<boolean>(false);
  error = $state<string | null>(null);
  lastEventId = $state<number>(0);

  private streamAbort: AbortController | null = null;
  private refreshTimer: ReturnType<typeof setTimeout> | null = null;

  onlineCount = $derived(this.agents.filter((a) => a.online).length);

  get needsAttentionCount(): number {
    return (
      this.pendingApprovals.length +
      this.ops.inboxItems.filter((i) => !i.is_read && i.severity === 'critical').length
    );
  }

  constructor(client: HubClient, chat: ChatStore, ops: OpsStore) {
    this.client = client;
    this.chat = chat;
    this.ops = ops;
  }

  async loadOverview(): Promise<void> {
    this.loading = true;
    this.error = null;
    try {
      const ov = await this.client.getMissionOverview();
      this.agents = ov.agents;
      this.activeRuns = ov.active_runs;
      this.pendingApprovals = ov.pending_approvals;
      this.recentEvents = ov.recent_events;
      this.totalCostUsd = ov.spend.total_cost_usd;
      this.totalInputTokens = ov.spend.total_input_tokens;
      this.totalOutputTokens = ov.spend.total_output_tokens;
      this.spendByAgent = ov.spend.by_agent;
      if (ov.recent_events.length > 0) {
        const maxId = Math.max(...ov.recent_events.map((e) => e.id));
        if (maxId > this.lastEventId) this.lastEventId = maxId;
      }
    } catch (err) {
      this.error = err instanceof Error ? err.message : 'Failed to load Mission Control overview.';
    } finally {
      this.loading = false;
    }
  }

  private scheduleOverviewRefresh(): void {
    if (this.refreshTimer) return;
    this.refreshTimer = setTimeout(() => {
      this.refreshTimer = null;
      void this.loadOverview();
    }, 300);
  }

  connectStream(): void {
    this.disconnectStream();
    if (this.client.isDemoMode()) return;

    const controller = new AbortController();
    this.streamAbort = controller;
    this.streamConnected = true;

    void this.client
      .streamHubEvents(
        (ev) => {
          this.streamConnected = true;
          if (ev.id > this.lastEventId) {
            this.lastEventId = ev.id;
          }
          this.handleEvent(ev);
        },
        {
          topics: ['agent:*', 'approvals', 'inbox', 'runs', 'vps'],
          afterId: this.lastEventId,
          signal: controller.signal,
          onOpen: () => {
            this.streamConnected = true;
          },
          onError: () => {
            this.streamConnected = false;
          },
        },
      )
      .catch(() => {
        this.streamConnected = false;
      });
  }

  private handleEvent(ev: HubEvent): void {
    // 1. Live VPS metrics push (retires client polling!)
    if (ev.topic === 'vps' && ev.kind === 'metrics.updated') {
      const snap = ev.payload as unknown as VpsMetricsSnapshot;
      if (snap && typeof snap.cpu_pct === 'number') {
        this.ops.metrics = snap;
      }
      return;
    }

    // Prepend non-metrics events to the live Activity Timeline (capped at 50)
    if (!this.recentEvents.some((e) => e.id === ev.id)) {
      this.recentEvents = [ev, ...this.recentEvents].slice(0, 50);
    }

    // 2. Live Telegram/CLI channel message sync (< 3s latency, zero polling!)
    if (ev.kind === 'channel.message' && ev.agent_id) {
      if (
        this.chat.activeAgentId === ev.agent_id &&
        this.chat.activeSession?.id === ev.session_id &&
        !this.chat.isStreaming
      ) {
        void this.chat.selectSession(ev.session_id);
      }
      this.scheduleOverviewRefresh();
      return;
    }

    // 3. Live Inbox push
    if (ev.topic === 'inbox') {
      void this.ops.loadInbox();
      return;
    }

    // 4. Live Runs & Approvals push
    if (ev.topic === 'runs' || ev.topic === 'approvals') {
      this.scheduleOverviewRefresh();
    }
  }

  async approvePending(
    runId: string,
    requestId: string,
    choice: ApprovalChoice,
  ): Promise<boolean> {
    try {
      await this.client.submitApproval(runId, requestId, choice);
      this.pendingApprovals = this.pendingApprovals.filter(
        (p) => !(p.run_id === runId && p.request_id === requestId),
      );
      this.scheduleOverviewRefresh();
      return true;
    } catch (err) {
      this.error = err instanceof Error ? err.message : 'Approval failed.';
      return false;
    }
  }

  async stopActiveRun(runId: string): Promise<void> {
    try {
      await this.client.stopRun(runId);
      this.scheduleOverviewRefresh();
    } catch (err) {
      this.error = err instanceof Error ? err.message : 'Failed to stop run.';
    }
  }

  disconnectStream(): void {
    if (this.streamAbort) {
      this.streamAbort.abort();
      this.streamAbort = null;
    }
    if (this.refreshTimer) {
      clearTimeout(this.refreshTimer);
      this.refreshTimer = null;
    }
    this.streamConnected = false;
  }

  reset(): void {
    this.disconnectStream();
    this.agents = [];
    this.activeRuns = [];
    this.pendingApprovals = [];
    this.recentEvents = [];
    this.totalCostUsd = 0;
    this.totalInputTokens = 0;
    this.totalOutputTokens = 0;
    this.spendByAgent = [];
    this.lastEventId = 0;
    this.error = null;
  }
}

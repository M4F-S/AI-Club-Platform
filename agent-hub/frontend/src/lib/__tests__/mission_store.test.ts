import { describe, expect, it, vi } from 'vitest';
import type { HubClient } from '../api/client';
import type { HubEvent, MissionOverviewResponse } from '../api/types';
import { ChatStore } from '../stores/chat.svelte';
import { MissionStore } from '../stores/mission.svelte';
import { OpsStore } from '../stores/ops.svelte';

function makeOverview(): MissionOverviewResponse {
  return {
    agents: [
      {
        id: 'toy',
        name: 'Toy',
        role: 'Main VPS Ops',
        runtime_type: 'hermes',
        context_limit: 1_000_000,
        online: true,
        model: 'deepseek-v4.1-flash',
        active_session_id: 'tg-1',
        context_tokens: 150_000,
        pid: 123,
        version: '0.21.6',
        detail: '',
        active_run: null,
        estimated_cost_usd: 0.42,
      },
    ],
    active_runs: [
      {
        run_id: 'run-1',
        agent_id: 'toy',
        session_id: 'tg-1',
        status: 'running',
        prompt_preview: 'check disk',
        current_tool: 'bash',
        started_at: 1700000000,
        pending_approval_count: 1,
      },
    ],
    pending_approvals: [
      {
        run_id: 'run-1',
        agent_id: 'toy',
        session_id: 'tg-1',
        request_id: 'req-1',
        tool: 'bash',
        args: { cmd: 'df -h' },
        requires_step_up: false,
        created_at: 1700000005,
      },
    ],
    recent_events: [
      {
        id: 10,
        ts: 1700000010,
        topic: 'agent:toy',
        agent_id: 'toy',
        session_id: 'tg-1',
        run_id: '',
        kind: 'channel.message',
        payload: { preview: 'Hello from Telegram', source: 'telegram' },
      },
    ],
    spend: {
      total_cost_usd: 0.42,
      total_input_tokens: 120_000,
      total_output_tokens: 30_000,
      by_agent: [],
    },
  };
}

describe('MissionStore', () => {
  it('loads overview, approves pending items, and processes live SSE events', async () => {
    let capturedHandler: ((ev: HubEvent) => void) | null = null;
    const mockClient = {
      isDemoMode: () => false,
      getMissionOverview: vi.fn(async () => makeOverview()),
      submitApproval: vi.fn(async () => ({ ok: true })),
      stopRun: vi.fn(async () => ({ ok: true })),
      streamHubEvents: vi.fn(async (onEvent: (ev: HubEvent) => void) => {
        capturedHandler = onEvent;
      }),
      listAgents: vi.fn(async () => []),
      getInbox: vi.fn(async () => ({ items: [], unread_count: 0 })),
    } as unknown as HubClient;

    const chat = new ChatStore(mockClient);
    const ops = new OpsStore(mockClient);
    const mission = new MissionStore(mockClient, chat, ops);

    await mission.loadOverview();
    expect(mission.onlineCount).toBe(1);
    expect(mission.activeRuns).toHaveLength(1);
    expect(mission.pendingApprovals).toHaveLength(1);
    expect(mission.totalCostUsd).toBeCloseTo(0.42);
    expect(mission.lastEventId).toBe(10);

    const ok = await mission.approvePending('run-1', 'req-1', 'once');
    expect(ok).toBe(true);
    expect(mission.pendingApprovals).toHaveLength(0);

    mission.connectStream();
    expect(capturedHandler).not.toBeNull();

    // Live VPS metrics push updates ops.metrics directly
    capturedHandler!({
      id: 11,
      ts: 1700000011,
      topic: 'vps',
      agent_id: '',
      session_id: '',
      run_id: '',
      kind: 'metrics.updated',
      payload: {
        recorded_at: 1700000011,
        cpu_pct: 23.4,
        load1: 0.5,
        load5: 0.4,
        load15: 0.3,
        mem_used_bytes: 1000,
        mem_total_bytes: 2000,
        swap_used_bytes: 0,
        swap_total_bytes: 0,
        disk_used_bytes: 500,
        disk_free_bytes: 500,
        disk_pct: 50,
        agents_up: 8,
        containers_up: 30,
        units: [],
      },
    });
    expect(ops.metrics?.cpu_pct).toBeCloseTo(23.4);
    expect(mission.lastEventId).toBe(11);

    mission.disconnectStream();
  });
});

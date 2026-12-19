import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { HubClient } from '../api/client';
import type {
  AgentInfo,
  ApprovalChoice,
  AttachmentRef,
  HandoffPhaseEvent,
  HandoffRecord,
  RunEvent,
  SessionDetail,
  SessionSummary,
  TokenUsage,
} from '../api/types';
import { AuthStore } from '../stores/auth.svelte';
import {
  ChatStore,
  canSubmitComposer,
  getHandoffSaveLabel,
  resolveImagePreviewUrl,
  resolvePlayableMediaUrl,
  resolveVideoPosterUrl,
} from '../stores/chat.svelte';

function makeUsage(
  contextTokens: number,
  contextLimit = 100_000,
  inputTokens = contextTokens,
  outputTokens = 1_000,
  cachedTokens = 5_000,
  reasoningTokens = 200,
  estimatedCostUsd = 0.012,
): TokenUsage {
  return {
    context_tokens: contextTokens,
    context_limit: contextLimit,
    input_tokens: inputTokens,
    output_tokens: outputTokens,
    cached_tokens: cachedTokens,
    reasoning_tokens: reasoningTokens,
    estimated_cost_usd: estimatedCostUsd,
  };
}

function makeAgent(id = 'toy'): AgentInfo {
  return {
    id,
    name: 'Toy',
    role: 'Main VPS Ops',
    runtime_type: 'hermes',
    context_limit: 100_000,
    online: true,
    pid: 1234,
    model: 'deepseek-v4-flash',
    version: '0.9.4',
    active_session_id: 'sess-1',
    detail: 'online',
  };
}

function makeSession(
  id = 'sess-1',
  agentId = 'toy',
  parentSessionId: string | null = null,
  usage: TokenUsage = makeUsage(10_000),
): SessionSummary {
  return {
    id,
    agent_id: agentId,
    title: `Session ${id}`,
    parent_session_id: parentSessionId,
    updated_at: 1_766_095_200,
    message_count: 2,
    archived: false,
    usage,
  };
}

function createMockClient() {
  const client = new HubClient({ demoMode: true });
  return client;
}

describe('ChatStore', () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it('coalesces 200 rapid text.delta chunks arriving within 10ms into batched flushes without losing a single character', async () => {
    const client = createMockClient();
    const agent = makeAgent('toy');
    const session = makeSession('sess-1', 'toy');

    vi.spyOn(client, 'listAgents').mockResolvedValue([agent]);
    vi.spyOn(client, 'listSessions').mockResolvedValue([session]);
    vi.spyOn(client, 'getSessionDetail').mockResolvedValue({
      agent_id: 'toy',
      session_id: 'sess-1',
      session,
      usage: session.usage,
      transcript: [],
    } satisfies SessionDetail);
    vi.spyOn(client, 'startRun').mockResolvedValue({
      run_id: 'run-burst-1',
      agent_id: 'toy',
      session_id: 'sess-1',
      status: 'running',
    });

    const chunks = Array.from({ length: 200 }, (_, i) => `[${String(i).padStart(3, '0')}]`);
    const expectedText = chunks.join('');

    let streamEntered!: () => void;
    const waitForStreamEntry = new Promise<void>((resolve) => {
      streamEntered = resolve;
    });
    let releaseComplete!: () => void;
    const waitForComplete = new Promise<void>((resolve) => {
      releaseComplete = resolve;
    });

    vi.spyOn(client, 'streamRunEvents').mockImplementation(async (_runId, onEvent) => {
      onEvent({ seq: 1, event: 'run.started', data: { run_id: 'run-burst-1' } });
      // Deliver 200 rapid chunks within 10ms window
      for (let i = 0; i < chunks.length; i++) {
        onEvent({
          seq: i + 2,
          event: 'text.delta',
          data: { delta: chunks[i] },
        });
        if (i % 40 === 39) {
          vi.advanceTimersByTime(2);
        }
      }
      streamEntered();
      await waitForComplete;
      onEvent({ seq: 999, event: 'run.completed', data: { status: 'completed' } });
    });

    const store = new ChatStore(client, { batchIntervalMs: 50 });
    await store.loadAgents();

    const turnPromise = store.sendTurn('Stream 200 chunks fast');
    await waitForStreamEntry;

    // Immediately after the 10ms burst, tokens should be buffered and not yet flushed 200 times
    expect(store.batchStats.deltaEvents).toBe(200);
    expect(store.batchStats.flushes).toBeLessThan(5);

    // Advance past the 50ms batch window + rAF frame
    vi.advanceTimersByTime(70);

    const assistantMid = store.messages.find((m) => m.role === 'assistant');
    expect(assistantMid?.content).toBe(expectedText);
    expect(store.batchStats.flushes).toBeGreaterThanOrEqual(1);
    expect(store.batchStats.flushes).toBeLessThanOrEqual(3);

    releaseComplete();
    await turnPromise;

    const assistantFinal = store.messages.find((m) => m.role === 'assistant');
    expect(assistantFinal?.content).toBe(expectedText);
    expect(assistantFinal?.streaming).toBe(false);
    expect(store.activeRunStatus).toBe('idle');
    store.destroy();
  });

  it('updates tokenUsage.pct and warning tier (<60 green, 60..80 amber, >80 red) on usage.updated', async () => {
    const client = createMockClient();
    const agent = makeAgent('toy');
    const session = makeSession('sess-1', 'toy', null, makeUsage(20_000, 100_000));

    vi.spyOn(client, 'listAgents').mockResolvedValue([agent]);
    vi.spyOn(client, 'listSessions').mockResolvedValue([session]);
    vi.spyOn(client, 'getSessionDetail').mockResolvedValue({
      agent_id: 'toy',
      session_id: 'sess-1',
      session,
      usage: session.usage,
      transcript: [],
    });
    vi.spyOn(client, 'startRun').mockResolvedValue({
      run_id: 'run-usage',
      agent_id: 'toy',
      session_id: 'sess-1',
      status: 'running',
    });

    let emitEvent!: (ev: RunEvent) => void;
    let streamReady!: () => void;
    const waitForStreamReady = new Promise<void>((resolve) => {
      streamReady = resolve;
    });
    let finishStream!: () => void;
    const streamDone = new Promise<void>((resolve) => {
      finishStream = resolve;
    });

    vi.spyOn(client, 'streamRunEvents').mockImplementation(async (_runId, onEvent) => {
      emitEvent = onEvent;
      onEvent({ seq: 1, event: 'run.started', data: { run_id: 'run-usage' } });
      streamReady();
      await streamDone;
    });

    const store = new ChatStore(client);
    await store.loadAgents();

    expect(store.tokenUsage.pct).toBe(20);
    expect(store.tokenUsage.tier).toBe('green');

    const turnPromise = store.sendTurn('Check context tiers');
    await waitForStreamReady;

    // < 60% -> green
    emitEvent({
      seq: 2,
      event: 'usage.updated',
      data: makeUsage(45_000, 100_000, 40_000, 5_000, 20_000, 400, 0.03) as unknown as Record<
        string,
        unknown
      >,
    });
    expect(store.tokenUsage.pct).toBe(45);
    expect(store.tokenUsage.tier).toBe('green');
    expect(store.tokenUsage.cache_hit_pct).toBe(50);

    // 60..80% -> amber
    emitEvent({
      seq: 3,
      event: 'usage.updated',
      data: makeUsage(72_000, 100_000, 62_000, 10_000, 31_000, 800, 0.06) as unknown as Record<
        string,
        unknown
      >,
    });
    expect(store.tokenUsage.pct).toBe(72);
    expect(store.tokenUsage.tier).toBe('amber');

    // > 80% -> red
    emitEvent({
      seq: 4,
      event: 'usage.updated',
      data: makeUsage(86_500, 100_000, 74_000, 12_500, 37_000, 1200, 0.095) as unknown as Record<
        string,
        unknown
      >,
    });
    expect(store.tokenUsage.pct).toBe(86.5);
    expect(store.tokenUsage.tier).toBe('red');
    expect(store.tokenUsage.estimated_cost_usd).toBeCloseTo(0.095, 4);

    emitEvent({ seq: 5, event: 'run.completed', data: { status: 'completed' } });
    finishStream();
    await turnPromise;
    store.destroy();
  });

  it('triggerManualHandoff populates handoffDrawerRecord while keeping activeSession.id unchanged', async () => {
    const client = createMockClient();
    const agent = makeAgent('toy');
    const session = makeSession('sess-manual-1', 'toy');

    const handoffRecord: HandoffRecord = {
      id: 'hof_manual_99',
      handoff_id: 'hof_manual_99',
      agent_id: 'toy',
      source_session_id: 'sess-manual-1',
      target_session_id: '',
      mode: 'manual',
      file_path: '/opt/data/handoffs/hof_manual_99.md',
      sha256: 'abc123def456',
      markdown: '# 1. Active Objective\n- Keep shipping safely.',
      created_at: 1_766_095_300,
    };

    vi.spyOn(client, 'listAgents').mockResolvedValue([agent]);
    vi.spyOn(client, 'listSessions').mockResolvedValue([session]);
    vi.spyOn(client, 'getSessionDetail').mockResolvedValue({
      agent_id: 'toy',
      session_id: 'sess-manual-1',
      session,
      usage: session.usage,
      transcript: [],
    });
    const createSpy = vi.spyOn(client, 'createHandoff').mockResolvedValue(handoffRecord);
    const updateSpy = vi.spyOn(client, 'updateHandoff').mockResolvedValue({
      ...handoffRecord,
      markdown: '# 1. Active Objective\n- Updated brief.',
    });

    const store = new ChatStore(client);
    await store.loadAgents();
    expect(store.activeSession?.id).toBe('sess-manual-1');

    const result = await store.triggerManualHandoff();

    expect(createSpy).toHaveBeenCalledWith('toy', 'sess-manual-1');
    expect(result?.id).toBe('hof_manual_99');
    expect(store.handoffDrawerRecord?.id).toBe('hof_manual_99');
    expect(store.activeSession?.id).toBe('sess-manual-1');

    const saved = await store.saveHandoffEdits(
      'hof_manual_99',
      '# 1. Active Objective\n- Updated brief.',
    );
    expect(updateSpy).toHaveBeenCalledWith(
      'hof_manual_99',
      '# 1. Active Objective\n- Updated brief.',
    );
    expect(saved?.markdown).toContain('Updated brief.');
    expect(store.handoffDrawerRecord?.markdown).toContain('Updated brief.');
    store.destroy();
  });

  it('triggerAutoResumeHandoff transitions through phases 1..4, switches to new_session_id preserving parent_session_id, resets token gauge, and streams Turn-1 readiness', async () => {
    const client = createMockClient();
    const agent = makeAgent('toy');
    const parentSession = makeSession('sess-parent-1', 'toy', null, makeUsage(88_000, 100_000));
    const childSession = makeSession(
      'sess-child-2',
      'toy',
      'sess-parent-1',
      makeUsage(0, 100_000, 0, 0, 0, 0, 0),
    );

    vi.spyOn(client, 'listAgents').mockResolvedValue([agent]);
    const listSessionsSpy = vi
      .spyOn(client, 'listSessions')
      .mockResolvedValueOnce([parentSession])
      .mockResolvedValueOnce([childSession]);

    vi.spyOn(client, 'getSessionDetail').mockImplementation(async (_agentId, sid) => {
      const target = sid === 'sess-child-2' ? childSession : parentSession;
      return {
        agent_id: 'toy',
        session_id: sid,
        session: target,
        usage: target.usage,
        transcript: [],
      };
    });

    const observedPhases: number[] = [];

    vi.spyOn(client, 'autoResumeHandoff').mockImplementation(
      async (_agentId, _sessionId, onPhase) => {
        const events: HandoffPhaseEvent[] = [
          {
            event: 'handoff.phase',
            phase: 1,
            total_phases: 4,
            label: 'Synthesizing 5-section handoff brief',
            status: 'running',
            handoff_id: 'hof_auto_2',
          },
          {
            event: 'handoff.phase',
            phase: 2,
            total_phases: 4,
            label: 'Writing durable handoff artifact to disk',
            status: 'running',
            handoff_id: 'hof_auto_2',
          },
          {
            event: 'handoff.phase',
            phase: 3,
            total_phases: 4,
            label: 'Archiving source session & creating fresh session',
            status: 'running',
            handoff_id: 'hof_auto_2',
            new_session_id: 'sess-child-2',
            parent_session_id: 'sess-parent-1',
          },
          {
            event: 'handoff.phase',
            phase: 4,
            total_phases: 4,
            label: 'Seeding fresh session with handoff brief',
            status: 'running',
            handoff_id: 'hof_auto_2',
            new_session_id: 'sess-child-2',
            parent_session_id: 'sess-parent-1',
          },
          {
            event: 'handoff.completed',
            phase: 4,
            total_phases: 4,
            status: 'completed',
            handoff_id: 'hof_auto_2',
            agent_id: 'toy',
            source_session_id: 'sess-parent-1',
            new_session_id: 'sess-child-2',
            parent_session_id: 'sess-parent-1',
            seed_run_id: 'run-seed-2',
          },
        ];

        for (const ev of events) {
          onPhase(ev);
          if (ev.event === 'handoff.phase' && typeof ev.phase === 'number') {
            observedPhases.push(ev.phase);
          }
        }
        return events[events.length - 1];
      },
    );

    const streamSpy = vi
      .spyOn(client, 'streamRunEvents')
      .mockImplementation(async (runId, onEvent) => {
        expect(runId).toBe('run-seed-2');
        onEvent({ seq: 1, event: 'run.started', data: { run_id: runId } });
        onEvent({
          seq: 2,
          event: 'text.delta',
          data: { delta: 'Readiness confirmed from handoff hof_auto_2.' },
        });
        onEvent({
          seq: 3,
          event: 'usage.updated',
          data: makeUsage(4_200, 100_000, 3_600, 600, 0, 0, 0.003) as unknown as Record<
            string,
            unknown
          >,
        });
        onEvent({ seq: 4, event: 'run.completed', data: { status: 'completed' } });
      });

    const store = new ChatStore(client);
    await store.loadAgents();

    expect(store.activeSession?.id).toBe('sess-parent-1');
    expect(store.tokenUsage.pct).toBe(88);
    expect(store.tokenUsage.tier).toBe('red');

    await store.triggerAutoResumeHandoff();

    expect(observedPhases).toEqual([1, 2, 3, 4]);
    expect(listSessionsSpy).toHaveBeenCalledTimes(2);
    expect(store.activeSession?.id).toBe('sess-child-2');
    expect(store.activeSession?.parent_session_id).toBe('sess-parent-1');
    expect(store.handoffProgress?.phase).toBe(4);
    expect(store.handoffProgress?.status).toBe('completed');
    // Token gauge reset from 88% red down to the fresh Turn-1 usage (4.2% green)
    expect(store.tokenUsage.pct).toBe(4.2);
    expect(store.tokenUsage.tier).toBe('green');
    expect(streamSpy).toHaveBeenCalledTimes(1);
    const readinessMsg = store.messages.find((m) => m.role === 'assistant');
    expect(readinessMsg?.content).toContain('Readiness confirmed from handoff hof_auto_2.');
    store.destroy();
  });

  it('surfaces pendingApproval on approval.requested and clears it + resumes streaming on respondApproval("once")', async () => {
    const client = createMockClient();
    const agent = makeAgent('ops');
    const session = makeSession('sess-ops-1', 'ops');

    vi.spyOn(client, 'listAgents').mockResolvedValue([agent]);
    vi.spyOn(client, 'listSessions').mockResolvedValue([session]);
    vi.spyOn(client, 'getSessionDetail').mockResolvedValue({
      agent_id: 'ops',
      session_id: 'sess-ops-1',
      session,
      usage: session.usage,
      transcript: [],
    });
    vi.spyOn(client, 'startRun').mockResolvedValue({
      run_id: 'run-hitl-1',
      agent_id: 'ops',
      session_id: 'sess-ops-1',
      status: 'running',
    });

    let resumeAfterApproval!: () => void;
    const approvalGate = new Promise<void>((resolve) => {
      resumeAfterApproval = resolve;
    });

    const stepUpSpy = vi.spyOn(client, 'stepUp').mockResolvedValue({
      ok: true,
      last_mfa_at: 1_766_095_500,
      expires_in: 900,
    });
    const submitApprovalSpy = vi
      .spyOn(client, 'submitApproval')
      .mockImplementation(async (runId: string, requestId: string, choice: ApprovalChoice) => {
        resumeAfterApproval();
        return { ok: true, run_id: runId, request_id: requestId, choice };
      });

    vi.spyOn(client, 'streamRunEvents').mockImplementation(async (_runId, onEvent) => {
      onEvent({ seq: 1, event: 'run.started', data: { run_id: 'run-hitl-1' } });
      onEvent({
        seq: 2,
        event: 'text.delta',
        data: { delta: 'Requesting permission to restart container. ' },
      });
      onEvent({
        seq: 3,
        event: 'approval.requested',
        data: {
          run_id: 'run-hitl-1',
          request_id: 'req-approve-42',
          tool: 'restart_agent',
          args: { agent_id: 'toy' },
          requires_step_up: true,
          timeout_s: 120,
        },
      });
      await approvalGate;
      onEvent({
        seq: 4,
        event: 'tool.completed',
        data: { tool: 'restart_agent', ok: true, result: { restarted: true } },
      });
      onEvent({
        seq: 5,
        event: 'text.delta',
        data: { delta: 'Container restarted cleanly.' },
      });
      onEvent({ seq: 6, event: 'run.completed', data: { status: 'completed' } });
    });

    const store = new ChatStore(client);
    await store.loadAgents();

    const turnPromise = store.sendTurn('Restart Toy container');
    await Promise.resolve();
    await Promise.resolve();

    expect(store.activeRunStatus).toBe('awaiting_approval');
    expect(store.pendingApproval).toMatchObject({
      run_id: 'run-hitl-1',
      request_id: 'req-approve-42',
      tool: 'restart_agent',
      requires_step_up: true,
    });

    await store.respondApproval('once', '654321');

    expect(stepUpSpy).toHaveBeenCalledWith('654321');
    expect(submitApprovalSpy).toHaveBeenCalledWith('run-hitl-1', 'req-approve-42', 'once');
    expect(store.pendingApproval).toBeNull();

    await turnPromise;

    expect(store.activeRunStatus).toBe('idle');
    const assistant = store.messages.find((m) => m.role === 'assistant');
    expect(assistant?.content).toBe(
      'Requesting permission to restart container. Container restarted cleanly.',
    );
    expect(assistant?.toolCalls.some((t) => t.name === 'restart_agent' && t.status === 'completed')).toBe(
      true,
    );
    store.destroy();
  });

  it('stopActiveRun flushes buffered tokens, stops backend run, and clears pendingApproval', async () => {
    const client = createMockClient();
    const agent = makeAgent('toy');
    const session = makeSession('sess-stop-1', 'toy');

    vi.spyOn(client, 'listAgents').mockResolvedValue([agent]);
    vi.spyOn(client, 'listSessions').mockResolvedValue([session]);
    vi.spyOn(client, 'getSessionDetail').mockResolvedValue({
      agent_id: 'toy',
      session_id: 'sess-stop-1',
      session,
      usage: session.usage,
      transcript: [],
    });
    vi.spyOn(client, 'startRun').mockResolvedValue({
      run_id: 'run-stop-1',
      agent_id: 'toy',
      session_id: 'sess-stop-1',
      status: 'running',
    });
    const stopSpy = vi.spyOn(client, 'stopRun').mockResolvedValue({
      ok: true,
      run_id: 'run-stop-1',
      status: 'cancelled',
    });

    let streamEntered!: () => void;
    const waitEntry = new Promise<void>((resolve) => {
      streamEntered = resolve;
    });

    vi.spyOn(client, 'streamRunEvents').mockImplementation(async (_runId, onEvent, options) => {
      onEvent({ seq: 1, event: 'run.started', data: { run_id: 'run-stop-1' } });
      onEvent({ seq: 2, event: 'text.delta', data: { delta: 'Partial output before stop' } });
      streamEntered();
      await new Promise<void>((resolve) => {
        options?.signal?.addEventListener('abort', () => resolve(), { once: true });
      });
    });

    const store = new ChatStore(client);
    await store.loadAgents();

    const turnPromise = store.sendTurn('Long task');
    await waitEntry;

    await store.stopActiveRun();
    await turnPromise;

    expect(stopSpy).toHaveBeenCalledWith('run-stop-1');
    expect(store.activeRunStatus).toBe('idle');
    expect(store.pendingApproval).toBeNull();
    const assistant = store.messages.find((m) => m.role === 'assistant');
    expect(assistant?.content).toBe('Partial output before stop');
    expect(assistant?.streaming).toBe(false);
    store.destroy();
  });

  it('aborted Stream A rejection and stale events never clobber an active Stream B', async () => {
    const client = createMockClient();
    const agent = makeAgent('toy');
    const session = makeSession('sess-race-1', 'toy');

    vi.spyOn(client, 'listAgents').mockResolvedValue([agent]);
    vi.spyOn(client, 'listSessions').mockResolvedValue([session]);
    vi.spyOn(client, 'getSessionDetail').mockResolvedValue({
      agent_id: 'toy',
      session_id: 'sess-race-1',
      session,
      usage: session.usage,
      transcript: [],
    });

    let emitA!: (ev: RunEvent) => void;
    let rejectA!: (err: Error) => void;
    let enteredA!: () => void;
    const waitA = new Promise<void>((resolve) => {
      enteredA = resolve;
    });

    let emitB!: (ev: RunEvent) => void;
    let finishB!: () => void;
    let enteredB!: () => void;
    const waitB = new Promise<void>((resolve) => {
      enteredB = resolve;
    });
    const streamBDone = new Promise<void>((resolve) => {
      finishB = resolve;
    });

    vi.spyOn(client, 'startRun')
      .mockResolvedValueOnce({
        run_id: 'run-A',
        agent_id: 'toy',
        session_id: 'sess-race-1',
        status: 'running',
      })
      .mockResolvedValueOnce({
        run_id: 'run-B',
        agent_id: 'toy',
        session_id: 'sess-race-1',
        status: 'running',
      });
    vi.spyOn(client, 'stopRun').mockResolvedValue({
      ok: true,
      run_id: 'run-A',
      status: 'cancelled',
    });

    vi.spyOn(client, 'streamRunEvents').mockImplementation(async (runId, onEvent) => {
      if (runId === 'run-A') {
        emitA = onEvent;
        onEvent({ seq: 1, event: 'run.started', data: { run_id: 'run-A' } });
        enteredA();
        await new Promise<void>((_resolve, reject) => {
          rejectA = reject;
        });
        return;
      }
      emitB = onEvent;
      onEvent({ seq: 1, event: 'run.started', data: { run_id: 'run-B' } });
      enteredB();
      await streamBDone;
    });

    const store = new ChatStore(client);
    await store.loadAgents();

    // Start Stream A, then stop it and immediately start Stream B before A rejects
    const turnA = store.sendTurn('First prompt');
    await waitA;

    await store.stopActiveRun();
    const turnB = store.sendTurn('Second prompt');
    await waitB;

    expect(store.activeRunId).toBe('run-B');
    expect(store.activeRunStatus).toBe('streaming');

    // Now stale Stream A fires a late event AND rejects with an error
    emitA({ seq: 2, event: 'text.delta', data: { delta: 'STALE_A_LEAK' } });
    emitA({ seq: 3, event: 'run.failed', data: { error: 'stale A exploded' } });
    rejectA(new Error('network abort on stale stream A'));
    await turnA;

    // Active Stream B must remain completely unharmed
    expect(store.activeRunId).toBe('run-B');
    expect(store.activeRunStatus).toBe('streaming');
    expect(store.error).toBeNull();

    emitB({ seq: 2, event: 'text.delta', data: { delta: 'Clean output from B' } });
    emitB({ seq: 3, event: 'run.completed', data: { status: 'completed' } });
    finishB();
    await turnB;

    expect(store.activeRunStatus).toBe('idle');
    expect(store.error).toBeNull();
    const assistantContents = store.messages
      .filter((m) => m.role === 'assistant')
      .map((m) => m.content);
    expect(assistantContents.join(' ')).not.toContain('STALE_A_LEAK');
    expect(assistantContents[assistantContents.length - 1]).toBe('Clean output from B');
    store.destroy();
  });

  it('out-of-order selectAgent responses do not overwrite a newer selection', async () => {
    const client = createMockClient();
    const agentA = makeAgent('toy');
    const agentB: AgentInfo = { ...makeAgent('belya'), name: 'Belya', active_session_id: 'sess-b' };
    const sessA = makeSession('sess-a', 'toy');
    const sessB = makeSession('sess-b', 'belya');

    vi.spyOn(client, 'listAgents').mockResolvedValue([agentA, agentB]);

    let resolveAgentASessions!: (sessions: SessionSummary[]) => void;
    const agentASessionsPromise = new Promise<SessionSummary[]>((resolve) => {
      resolveAgentASessions = resolve;
    });

    vi.spyOn(client, 'listSessions').mockImplementation(async (agentId) => {
      if (agentId === 'toy') return agentASessionsPromise;
      return [sessB];
    });
    vi.spyOn(client, 'getSessionDetail').mockImplementation(async (agentId, sid) => ({
      agent_id: agentId,
      session_id: sid,
      session: agentId === 'belya' ? sessB : sessA,
      usage: (agentId === 'belya' ? sessB : sessA).usage,
      transcript: [
        {
          role: 'assistant',
          content: `Transcript for ${agentId}`,
          tool_name: null,
          token_count: 10,
          timestamp: 1_766_095_200,
        },
      ],
    }));

    const store = new ChatStore(client);
    store.agents = [agentA, agentB];

    const selectAPromise = store.selectAgent('toy');
    const selectBPromise = store.selectAgent('belya');

    await selectBPromise;
    expect(store.activeAgentId).toBe('belya');
    expect(store.activeSession?.id).toBe('sess-b');
    expect(store.messages[0]?.content).toBe('Transcript for belya');

    // Now the slow response for 'toy' finally arrives
    resolveAgentASessions([sessA]);
    await selectAPromise;

    // Selection must remain on 'belya'
    expect(store.activeAgentId).toBe('belya');
    expect(store.activeSession?.id).toBe('sess-b');
    expect(store.messages[0]?.content).toBe('Transcript for belya');
    store.destroy();
  });

  it('pure UI helpers enforce playable media URLs, voice note submit gating, and handoff save label state', () => {
    const videoAtt: AttachmentRef = {
      upload_id: 'upl_vid_1',
      kind: 'video',
      filename: 'clip.mp4',
      mime_type: 'video/mp4',
      agent_visible_path: '/opt/data/uploads/clip.mp4',
      transcript: '',
      extracted_text: '',
      image_data_urls: ['data:image/jpeg;base64,thumb'],
      thumbnail_url: '/api/uploads/upl_vid_1/thumb.jpg',
    };
    const audioAtt: AttachmentRef = {
      ...videoAtt,
      upload_id: 'upl_aud_1',
      kind: 'audio',
      filename: 'note.webm',
      mime_type: 'audio/webm',
    };
    const mediaVid = '/api/uploads/upl_vid_1/preview?raw=1';
    const previewVid = '/api/uploads/upl_vid_1/preview';
    const previewAud = '/api/uploads/upl_aud_1/preview';

    // Video playback src uses raw=1 media URL while poster uses preview thumbnail URL
    expect(resolvePlayableMediaUrl(videoAtt, mediaVid)).toBe(mediaVid);
    expect(resolvePlayableMediaUrl(audioAtt, previewAud)).toBe(previewAud);
    expect(resolveVideoPosterUrl(videoAtt)).toBe('/api/uploads/upl_vid_1/thumb.jpg');
    expect(
      resolveVideoPosterUrl({ ...videoAtt, thumbnail_url: '', image_data_urls: [] }, previewVid),
    ).toBe(previewVid);
    expect(resolveImagePreviewUrl(videoAtt, previewVid)).toBe('/api/uploads/upl_vid_1/thumb.jpg');

    // Voice note submit is gated while processingVoice=true, and succeeds once processingVoice=false
    expect(
      canSubmitComposer({
        disabled: false,
        isStreaming: false,
        hasUploading: false,
        processingVoice: true,
        hasAgent: true,
        prompt: '',
        readyAttachmentCount: 1,
      }),
    ).toBe(false);
    expect(
      canSubmitComposer({
        disabled: false,
        isStreaming: false,
        hasUploading: false,
        processingVoice: false,
        hasAgent: true,
        prompt: '',
        readyAttachmentCount: 1,
      }),
    ).toBe(true);

    // HandoffDrawer save label never claims "Saved" on failed save or after subsequent edits
    expect(getHandoffSaveLabel(true, false, true)).toBe('Saving…');
    expect(getHandoffSaveLabel(false, false, true)).toBe('Save Edits');
    expect(getHandoffSaveLabel(false, true, false)).toBe('Saved');
    expect(getHandoffSaveLabel(false, true, true)).toBe('Save Edits');
  });

  it('AuthStore enters offline demo mode and tracks authentication cleanly', async () => {
    const client = new HubClient({ demoMode: false });
    const auth = new AuthStore(client);

    expect(auth.authenticated).toBe(false);
    await auth.enterDemoMode();

    expect(auth.authenticated).toBe(true);
    expect(auth.demoMode).toBe(true);
    expect(client.isDemoMode()).toBe(true);
    expect(auth.user?.username).toBe('demo-operator');

    await auth.logout();
    expect(auth.authenticated).toBe(false);
    expect(auth.demoMode).toBe(false);
    expect(client.isDemoMode()).toBe(false);
  });
});

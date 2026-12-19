import {
  HubApiError,
  type AgentInfo,
  type AgentRestartResponse,
  type ApprovalChoice,
  type ApprovalDecisionResponse,
  type AttachmentRef,
  type CronAction,
  type CronJob,
  type CronJobOutput,
  type CronLayer,
  type CronListResponse,
  type DevicesResponse,
  type HandoffPhaseEvent,
  type HandoffRecord,
  type InboxItem,
  type InboxListResponse,
  type InboxSeverity,
  type LoginRequest,
  type LoginResponse,
  type MeResponse,
  type RunEvent,
  type RunStatus,
  type SessionDetail,
  type SessionSummary,
  type StartRunRequest,
  type StartRunResponse,
  type StepUpResponse,
  type StopRunResponse,
  type TokenUsage,
  type TranscriptTurn,
  type UploadChunkedOptions,
  type VapidPublicKeyResponse,
  type VoiceTranscribeResponse,
  type VpsMetricsHistoryResponse,
  type VpsMetricsSnapshot,
} from './types';

interface DemoRunRecord {
  runId: string;
  agentId: string;
  sessionId: string;
  prompt: string;
  status: string;
  stopped: boolean;
  approvalChoice: ApprovalChoice | null;
}

const DEMO_NOW = 1_766_095_200; // Deterministic baseline timestamp (UTC seconds)

function makeUsage(
  contextTokens: number,
  inputTokens: number,
  outputTokens: number,
  cachedTokens: number,
  estimatedCostUsd: number,
  contextLimit = 1_000_000,
): TokenUsage {
  return {
    context_tokens: contextTokens,
    context_limit: contextLimit,
    input_tokens: inputTokens,
    output_tokens: outputTokens,
    cached_tokens: cachedTokens,
    reasoning_tokens: Math.round(outputTokens * 0.25),
    estimated_cost_usd: estimatedCostUsd,
  };
}

function buildDemoHandoffMarkdown(agentName: string, sessionTitle: string): string {
  return [
    '# 1. Active Objective',
    `- Maintain healthy multi-agent operations for **${agentName}** during "${sessionTitle}".`,
    '',
    '# 2. Verified Completed Work & Current State',
    '- Verified container health checks, SQLite WAL checkpoints, and cron execution logs.',
    '- All 8 fleet agents report online with nominal latency (< 45 ms).',
    '',
    '# 3. Key Decisions & Rejected Approaches',
    '- Kept resumable 5 MiB chunked uploads instead of base64 payloads to protect mobile RAM.',
    '- Rejected unfiltered systemd polling in favor of bounded 60-second snapshots.',
    '',
    '# 4. Known Pitfalls, Credentials/Paths & Open Blockers',
    '- Never expose raw API tokens in logs; keep `[REDACTED]` scrubbing enabled.',
    '- Staging directory remains scoped to `/opt/data/uploads/` inside container mounts.',
    '',
    '# 5. Immediate Next Actions',
    '- Confirm the next scheduled morning briefing lands in the Inbox cleanly.',
    '- Monitor context utilization and trigger Auto-Resume above 80% capacity.',
  ].join('\n');
}

export class DemoTransport {
  private readonly agents: AgentInfo[];
  private readonly sessionsByAgent = new Map<string, SessionSummary[]>();
  private readonly transcriptsByKey = new Map<string, TranscriptTurn[]>();
  private readonly handoffs: HandoffRecord[] = [];
  private readonly crons: CronJob[];
  private readonly inbox: InboxItem[];
  private readonly runs = new Map<string, DemoRunRecord>();
  private seqCounter = 1;
  private lastMfaAt = DEMO_NOW;

  constructor() {
    this.agents = [
      {
        id: 'toy',
        name: 'Toy',
        role: 'Main VPS Ops',
        runtime_type: 'hermes',
        context_limit: 1_000_000,
        online: true,
        pid: 4102,
        model: 'deepseek-v4.1-flash',
        version: '0.21.6',
        active_session_id: 'demo-toy-ops-1',
        detail: 'Demo Mode · Ready',
      },
      {
        id: 'old',
        name: 'Old',
        role: 'Personal Assistant',
        runtime_type: 'hermes',
        context_limit: 1_000_000,
        online: true,
        pid: 4118,
        model: 'deepseek-v4.1-flash',
        version: '0.21.6',
        active_session_id: 'demo-old-daily-1',
        detail: 'Demo Mode · Ready',
      },
      {
        id: 'coin',
        name: 'Coin / Moh',
        role: 'Dev & Trading',
        runtime_type: 'hermes',
        context_limit: 1_000_000,
        online: true,
        pid: 4144,
        model: 'deepseek-v4.1-flash',
        version: '0.21.6',
        active_session_id: 'demo-coin-strat-1',
        detail: 'Demo Mode · Ready',
      },
      {
        id: 'candy',
        name: 'Candy',
        role: 'Marketing',
        runtime_type: 'hermes',
        context_limit: 1_000_000,
        online: true,
        pid: 4170,
        model: 'deepseek-v4.1-flash',
        version: '0.21.6',
        active_session_id: 'demo-candy-camp-1',
        detail: 'Demo Mode · Ready',
      },
      {
        id: 'pencil',
        name: 'Pencil',
        role: 'Pentest',
        runtime_type: 'hermes',
        context_limit: 1_000_000,
        online: true,
        pid: 4195,
        model: 'deepseek-v4.1-flash',
        version: '0.21.6',
        active_session_id: 'demo-pencil-audit-1',
        detail: 'Demo Mode · Ready',
      },
      {
        id: 'belya',
        name: 'Belya',
        role: 'Sovereign C99',
        runtime_type: 'c99',
        context_limit: 128_000,
        online: true,
        pid: 2210,
        model: 'deepseek-v4.1-flash',
        version: 'belya-c99',
        active_session_id: 'demo-belya-main-1',
        detail: 'Demo Mode · Unix socket healthy',
      },
      {
        id: 'almaz',
        name: 'Almaz',
        role: 'Sovereign C99',
        runtime_type: 'c99',
        context_limit: 128_000,
        online: true,
        pid: 2298,
        model: 'deepseek-v4.1-flash',
        version: 'almaz-c99',
        active_session_id: 'demo-almaz-main-1',
        detail: 'Demo Mode · Unix socket healthy',
      },
      {
        id: 'ops',
        name: 'Ops Copilot',
        role: 'Infrastructure & Fleet Ops',
        runtime_type: 'ops_copilot',
        context_limit: 1_000_000,
        online: true,
        pid: 1804,
        model: 'deepseek-v4.1-flash',
        version: 'hub-1.0.0',
        active_session_id: 'demo-ops-fleet-1',
        detail: 'Demo Mode · Telemetry active',
      },
    ];

    const seedSessions: Array<[string, SessionSummary, TranscriptTurn[]]> = [
      [
        'toy',
        {
          id: 'demo-toy-ops-1',
          agent_id: 'toy',
          title: 'VPS Nightly Hardening & Disk Audit',
          parent_session_id: null,
          updated_at: DEMO_NOW - 120,
          message_count: 14,
          archived: false,
          source: 'telegram',
          is_telegram_active: true,
          usage: makeUsage(820_000, 640_000, 180_000, 390_000, 0.142, 1_000_000),
        },
        [
          {
            role: 'user',
            content: 'Summarize VPS disk usage and check if any container restarted overnight.',
            tool_name: null,
            token_count: 18,
            timestamp: DEMO_NOW - 600,
          },
          {
            role: 'assistant',
            content:
              '### VPS Health Summary\n- Root volume is at **48.2%** (`96.4 GiB` / `200 GiB`).\n- All 5 Hermes containers and 2 C99 systemd services have **0 unexpected restarts** in the last 24 hours.\n- Context usage is at **82%** — ready for 1-click Auto-Resume Handoff whenever you want a fresh window.',
            tool_name: null,
            token_count: 74,
            timestamp: DEMO_NOW - 585,
          },
        ],
      ],
      [
        'old',
        {
          id: 'demo-old-daily-1',
          agent_id: 'old',
          title: 'Daily Briefing & Calendar Triage',
          parent_session_id: null,
          updated_at: DEMO_NOW - 900,
          message_count: 6,
          archived: false,
          usage: makeUsage(24_120, 19_200, 4_920, 9_600, 0.019),
        },
        [
          {
            role: 'assistant',
            content: 'Morning digest ready: 3 action items prioritized, 0 urgent conflicts.',
            tool_name: null,
            token_count: 16,
            timestamp: DEMO_NOW - 900,
          },
        ],
      ],
      [
        'coin',
        {
          id: 'demo-coin-strat-1',
          agent_id: 'coin',
          title: 'Backtest Pipeline & Volatility Watch',
          parent_session_id: null,
          updated_at: DEMO_NOW - 1800,
          message_count: 10,
          archived: false,
          usage: makeUsage(51_200, 39_800, 11_400, 22_000, 0.041),
        },
        [
          {
            role: 'assistant',
            content: 'Walk-forward validation completed with Sharpe `1.84` on paper ledger.',
            tool_name: null,
            token_count: 18,
            timestamp: DEMO_NOW - 1800,
          },
        ],
      ],
      [
        'candy',
        {
          id: 'demo-candy-camp-1',
          agent_id: 'candy',
          title: 'Launch Copy & Community Calendar',
          parent_session_id: null,
          updated_at: DEMO_NOW - 2400,
          message_count: 8,
          archived: false,
          usage: makeUsage(18_400, 14_200, 4_200, 6_400, 0.015),
        },
        [
          {
            role: 'assistant',
            content: 'Drafted 3 release announcements and event schedule cards for review.',
            tool_name: null,
            token_count: 17,
            timestamp: DEMO_NOW - 2400,
          },
        ],
      ],
      [
        'pencil',
        {
          id: 'demo-pencil-audit-1',
          agent_id: 'pencil',
          title: 'Reverse-Proxy & TLS Header Audit',
          parent_session_id: null,
          updated_at: DEMO_NOW - 3200,
          message_count: 12,
          archived: false,
          usage: makeUsage(67_800, 52_100, 15_700, 31_000, 0.056),
        },
        [
          {
            role: 'assistant',
            content:
              'Verified `Strict-Transport-Security`, `X-Content-Type-Options: nosniff`, and CSP `script-src \'self\'`. Zero critical findings.',
            tool_name: null,
            token_count: 26,
            timestamp: DEMO_NOW - 3200,
          },
        ],
      ],
      [
        'belya',
        {
          id: 'demo-belya-main-1',
          agent_id: 'belya',
          title: 'C99 Sovereign Memory & Socket Mesh',
          parent_session_id: null,
          updated_at: DEMO_NOW - 600,
          message_count: 9,
          archived: false,
          usage: makeUsage(34_560, 26_100, 8_460, 14_000, 0.028),
        },
        [
          {
            role: 'assistant',
            content: 'C99 bridge socket active over `/run/agent-mesh/belya-chat.sock` (0 dropped frames).',
            tool_name: null,
            token_count: 21,
            timestamp: DEMO_NOW - 600,
          },
        ],
      ],
      [
        'almaz',
        {
          id: 'demo-almaz-main-1',
          agent_id: 'almaz',
          title: 'Autonomous Watchdog & Journal Sync',
          parent_session_id: null,
          updated_at: DEMO_NOW - 780,
          message_count: 7,
          archived: false,
          usage: makeUsage(29_400, 22_000, 7_400, 11_200, 0.022),
        },
        [
          {
            role: 'assistant',
            content: 'Almaz watchdog cycle green; SQLite journal synchronized.',
            tool_name: null,
            token_count: 14,
            timestamp: DEMO_NOW - 780,
          },
        ],
      ],
      [
        'ops',
        {
          id: 'demo-ops-fleet-1',
          agent_id: 'ops',
          title: 'Fleet Telemetry & Cron Triage',
          parent_session_id: null,
          updated_at: DEMO_NOW - 60,
          message_count: 5,
          archived: false,
          usage: makeUsage(15_800, 12_100, 3_700, 5_100, 0.012),
        },
        [
          {
            role: 'assistant',
            content: 'Ops Copilot ready. Ask me about CPU/RAM spikes, cron failures, or fleet restarts.',
            tool_name: null,
            token_count: 20,
            timestamp: DEMO_NOW - 60,
          },
        ],
      ],
    ];

    for (const [agentId, summary, turns] of seedSessions) {
      this.sessionsByAgent.set(agentId, [summary]);
      this.transcriptsByKey.set(`${agentId}:${summary.id}`, turns);
    }

    this.handoffs.push({
      id: 'hof_demo_001',
      handoff_id: 'hof_demo_001',
      agent_id: 'toy',
      source_session_id: 'demo-toy-ops-1',
      target_session_id: '',
      mode: 'manual',
      file_path: '/opt/data/handoffs/hof_demo_001.md',
      sha256: '4a7f2b8c9d1e0f3a4b5c6d7e8f9a0b1c2d3e4f5a6b7c8d9e0f1a2b3c4d5e6f70',
      markdown: buildDemoHandoffMarkdown('Toy', 'VPS Nightly Hardening & Disk Audit'),
      created_at: DEMO_NOW - 300,
    });

    this.crons = [
      {
        id: 'hermes:toy:nightly-health',
        layer: 'hermes',
        owner: 'toy',
        name: 'Nightly Fleet Health Briefing',
        schedule_expr: '0 6 * * *',
        human_schedule: 'Daily at 06:00 UTC',
        command_or_prompt: 'Audit Docker containers, disk usage, and report anomalies.',
        enabled: true,
        last_run_at: DEMO_NOW - 7200,
        next_run_at: DEMO_NOW + 79200,
        last_status: 'ok',
        last_output_preview: 'All 8 agents online. Disk at 48.2%. Zero failed units.',
        controllable: true,
        raw_job_id: 'nightly-health',
      },
      {
        id: 'c99:belya:memory-compact',
        layer: 'c99',
        owner: 'belya',
        name: 'SQLite Memory Compaction',
        schedule_expr: '30 3 * * *',
        human_schedule: 'Daily at 03:30 UTC',
        command_or_prompt: 'PRAGMA wal_checkpoint(TRUNCATE); compact episodic summaries.',
        enabled: true,
        last_run_at: DEMO_NOW - 14400,
        next_run_at: DEMO_NOW + 72000,
        last_status: 'ok',
        last_output_preview: 'Compacted 142 episodic rows; freed 6.4 MiB.',
        controllable: false,
        raw_job_id: 'memory-compact',
      },
      {
        id: 'systemd:certbot-renew.timer',
        layer: 'systemd',
        owner: 'systemd',
        name: 'certbot-renew.timer',
        schedule_expr: '*-*-* 04:15:00',
        human_schedule: 'Daily at 04:15 UTC',
        command_or_prompt: 'systemctl start certbot-renew.service',
        enabled: true,
        last_run_at: DEMO_NOW - 11000,
        next_run_at: DEMO_NOW + 75400,
        last_status: 'ok',
        last_output_preview: 'Certificates valid for 64 more days.',
        controllable: false,
        raw_job_id: 'certbot-renew.timer',
      },
      {
        id: 'host_cron:root:backup-db',
        layer: 'host_cron',
        owner: 'root',
        name: 'Encrypted SQLite Offsite Backup',
        schedule_expr: '0 */6 * * *',
        human_schedule: 'Every 6 hours',
        command_or_prompt: '/usr/local/bin/backup-agent-hub.sh --verify',
        enabled: true,
        last_run_at: DEMO_NOW - 3600,
        next_run_at: DEMO_NOW + 18000,
        last_status: 'ok',
        last_output_preview: 'Snapshot verified (SHA-256 matched).',
        controllable: false,
        raw_job_id: 'backup-db',
      },
    ];

    this.inbox = [
      {
        id: 1,
        source_dedup_key: 'demo:briefing:toy:morning',
        source_layer: 'hermes',
        owner: 'toy',
        severity: 'info',
        title: 'Morning Fleet Briefing — All 8 Agents Nominal',
        body: 'CPU avg **18.4%**, memory **46%**, root disk **48.2%**. Zero crash loops across Hermes and C99 services.',
        link_url: '/agents/toy',
        is_read: false,
        pushed_at: DEMO_NOW - 1800,
        created_at: DEMO_NOW - 1800,
      },
      {
        id: 2,
        source_dedup_key: 'demo:context:toy:high',
        source_layer: 'ops',
        owner: 'toy',
        severity: 'warning',
        title: 'Toy Context Window at 82% — Handoff Recommended',
        body: 'Session `demo-toy-ops-1` is using **104,960 / 128,000** tokens. Trigger **Auto-Resume Handoff** to rotate cleanly.',
        link_url: '/agents/toy/sessions/demo-toy-ops-1',
        is_read: false,
        pushed_at: DEMO_NOW - 300,
        created_at: DEMO_NOW - 300,
      },
    ];
  }

  async login(req: LoginRequest): Promise<LoginResponse> {
    const authMode = req.client_type === 'native' ? 'bearer' : 'cookie';
    return {
      authenticated: true,
      auth_mode: authMode,
      session_id: 'demo-session-01',
      user_id: 1,
      username: req.username || 'demo-operator',
      csrf_token: authMode === 'cookie' ? 'demo-csrf-token' : undefined,
      access_token: authMode === 'bearer' ? 'demo-bearer-token' : undefined,
      token_type: authMode === 'bearer' ? 'Bearer' : undefined,
      expires_at: DEMO_NOW + 14 * 86_400,
    };
  }

  async me(): Promise<MeResponse> {
    return {
      user_id: 1,
      username: 'demo-operator',
      auth_mode: 'cookie',
      session_id: 'demo-session-01',
      csrf_token: 'demo-csrf-token',
      last_mfa_at: this.lastMfaAt,
      step_up_valid: true,
    };
  }

  async stepUp(): Promise<StepUpResponse> {
    this.lastMfaAt = Math.floor(Date.now() / 1000);
    return { ok: true, last_mfa_at: this.lastMfaAt, expires_in: 900 };
  }

  async listDevices(): Promise<DevicesResponse> {
    return {
      devices: [
        {
          session_id: 'demo-session-01',
          auth_mode: 'cookie',
          device_name: 'Demo Workstation Browser',
          ip_address: '127.0.0.1',
          last_seen_at: DEMO_NOW,
          expires_at: DEMO_NOW + 14 * 86_400,
          created_at: DEMO_NOW - 3600,
          is_current: true,
        },
      ],
    };
  }

  async listAgents(): Promise<AgentInfo[]> {
    return this.agents.map((a) => ({ ...a }));
  }

  async listSessions(agentId: string, includeArchived = false): Promise<SessionSummary[]> {
    const list = this.sessionsByAgent.get(agentId);
    if (!list) {
      throw new HubApiError(404, `Unknown agent: ${agentId}`);
    }
    return list
      .filter((s) => includeArchived || !s.archived)
      .map((s) => ({ ...s, usage: { ...s.usage } }));
  }

  async createSession(
    agentId: string,
    title = '',
    parentSessionId: string | null = null,
  ): Promise<SessionSummary> {
    const list = this.sessionsByAgent.get(agentId);
    if (!list) {
      throw new HubApiError(404, `Unknown agent: ${agentId}`);
    }
    const id = `demo-${agentId}-${this.seqCounter++}`;
    const summary: SessionSummary = {
      id,
      agent_id: agentId,
      title: title.trim() || `New ${agentId} Session`,
      parent_session_id: parentSessionId,
      updated_at: Math.floor(Date.now() / 1000),
      message_count: 0,
      archived: false,
      usage: makeUsage(0, 0, 0, 0, 0),
    };
    list.unshift(summary);
    this.transcriptsByKey.set(`${agentId}:${id}`, []);
    return { ...summary, usage: { ...summary.usage } };
  }

  async getSessionDetail(agentId: string, sessionId: string): Promise<SessionDetail> {
    const list = this.sessionsByAgent.get(agentId);
    if (!list) {
      throw new HubApiError(404, `Unknown agent: ${agentId}`);
    }
    const session = list.find((s) => s.id === sessionId) ?? null;
    const transcript = this.transcriptsByKey.get(`${agentId}:${sessionId}`) ?? [];
    return {
      agent_id: agentId,
      session_id: sessionId,
      session: session ? { ...session, usage: { ...session.usage } } : null,
      usage: session ? { ...session.usage } : makeUsage(0, 0, 0, 0, 0),
      transcript: transcript.map((t) => ({ ...t })),
    };
  }

  async startRun(
    agentId: string,
    sessionId: string,
    req: StartRunRequest,
  ): Promise<StartRunResponse> {
    if (!this.sessionsByAgent.has(agentId)) {
      throw new HubApiError(404, `Unknown agent: ${agentId}`);
    }
    const runId = `demo-run-${this.seqCounter++}`;
    const prompt = (req.prompt ?? '').trim();
    this.runs.set(runId, {
      runId,
      agentId,
      sessionId,
      prompt,
      status: 'running',
      stopped: false,
      approvalChoice: null,
    });

    const key = `${agentId}:${sessionId}`;
    const turns = this.transcriptsByKey.get(key) ?? [];
    turns.push({
      role: 'user',
      content: prompt || '(attachment)',
      tool_name: null,
      token_count: Math.max(4, Math.ceil(prompt.length / 4)),
      timestamp: Math.floor(Date.now() / 1000),
    });
    this.transcriptsByKey.set(key, turns);

    return { run_id: runId, agent_id: agentId, session_id: sessionId, status: 'running' };
  }

  async getRun(runId: string): Promise<RunStatus> {
    const run = this.runs.get(runId);
    if (!run) {
      throw new HubApiError(404, `Run not found: ${runId}`);
    }
    return {
      run_id: run.runId,
      agent_id: run.agentId,
      session_id: run.sessionId,
      status: run.status,
      last_seq: 6,
    };
  }

  async streamRunEvents(
    runId: string,
    onEvent: (ev: RunEvent) => void,
    signal?: AbortSignal,
  ): Promise<void> {
    const run = this.runs.get(runId);
    if (!run) {
      throw new HubApiError(404, `Run not found: ${runId}`);
    }
    const agent = this.agents.find((a) => a.id === run.agentId);
    const agentName = agent?.name ?? run.agentId;
    const contextLimit = agent?.context_limit ?? 1_000_000;
    const isHandoffSeed = run.prompt.startsWith('Confirm readiness from handoff ');
    const reply = isHandoffSeed
      ? [
          `**Handoff Readiness Confirmed (${agentName} · Demo Mode)**`,
          `- **Active Objective:** Continue multi-agent VPS operations cleanly from the synthesized 5-section handoff brief.`,
          `- **Verified State & Constraints:** Prior session archived non-destructively; secret redaction and 5 MiB chunked staging active.`,
          `- **Next Action Ready:** Standing by for your confirmation before executing any mutating commands.`,
        ].join('\n')
      : `**[Demo Mode · ${agentName}]** Processed request: _"${run.prompt || 'attachment'}"_. All local checks passed cleanly.`;
    const usageEventPayload = isHandoffSeed
      ? makeUsage(1_850, 1_520, 330, 0, 0.0004, contextLimit)
      : makeUsage(32_000, 24_000, 8_000, 12_000, 0.024, contextLimit);

    const events: RunEvent[] = [
      { seq: 1, event: 'run.started', data: { run_id: runId, agent_id: run.agentId } },
      {
        seq: 2,
        event: 'thinking.delta',
        data: { delta: isHandoffSeed ? `Reading 5-section handoff brief for ${agentName}...` : `Inspecting ${agentName} offline state...` },
      },
      {
        seq: 3,
        event: 'tool.started',
        data: { tool_name: isHandoffSeed ? 'read_handoff_brief' : 'fleet_status_check', args: { agent_id: run.agentId } },
      },
      {
        seq: 4,
        event: 'tool.completed',
        data: { tool_name: isHandoffSeed ? 'read_handoff_brief' : 'fleet_status_check', ok: true, duration_ms: 14 },
      },
      { seq: 5, event: 'text.delta', data: { delta: reply } },
      {
        seq: 6,
        event: 'usage.updated',
        data: usageEventPayload as unknown as Record<string, unknown>,
      },
      { seq: 7, event: 'run.completed', data: { run_id: runId, status: 'completed' } },
    ];

    for (const ev of events) {
      if (signal?.aborted || run.stopped) {
        run.status = 'cancelled';
        return;
      }
      onEvent(ev);
    }

    run.status = 'completed';
    const key = `${run.agentId}:${run.sessionId}`;
    const turns = this.transcriptsByKey.get(key) ?? [];
    turns.push({
      role: 'assistant',
      content: reply,
      tool_name: null,
      token_count: 28,
      timestamp: Math.floor(Date.now() / 1000),
    });
    this.transcriptsByKey.set(key, turns);

    const session = this.sessionsByAgent.get(run.agentId)?.find((s) => s.id === run.sessionId);
    if (session) {
      session.message_count = turns.length;
      session.usage.context_tokens += 48;
      session.usage.output_tokens += 28;
      session.updated_at = Math.floor(Date.now() / 1000);
    }
  }

  async submitApproval(
    runId: string,
    requestId: string,
    choice: ApprovalChoice,
  ): Promise<ApprovalDecisionResponse> {
    const run = this.runs.get(runId);
    if (run) {
      run.approvalChoice = choice;
    }
    return { ok: true, run_id: runId, request_id: requestId, choice };
  }

  async stopRun(runId: string): Promise<StopRunResponse> {
    const run = this.runs.get(runId);
    if (run) {
      run.stopped = true;
      run.status = 'cancelled';
    }
    return { ok: true, run_id: runId, status: 'cancelled' };
  }

  async uploadFileChunked(
    agentId: string,
    file: Blob,
    filename: string,
    options?: UploadChunkedOptions,
  ): Promise<AttachmentRef> {
    const uploadId = `demo-upl-${this.seqCounter++}`;
    options?.onProgress?.({
      uploadId,
      loaded: file.size,
      total: file.size,
      percent: 100,
      chunkIndex: 1,
    });
    const mime = options?.mimeType || file.type || 'application/octet-stream';
    const kind = mime.startsWith('image/')
      ? 'image'
      : mime.startsWith('video/')
        ? 'video'
        : mime.startsWith('audio/')
          ? 'audio'
          : 'file';
    return {
      upload_id: uploadId,
      kind,
      filename,
      mime_type: mime,
      agent_visible_path: `/opt/data/uploads/${agentId}/${filename}`,
      transcript: '',
      extracted_text: '',
      image_data_urls: [],
      thumbnail_url: '',
    };
  }

  async transcribeVoice(): Promise<VoiceTranscribeResponse> {
    return {
      transcript: 'Demo voice transcript: check fleet metrics and summarize unread briefings.',
      duration_seconds: 3.2,
      model: 'google/gemini-3.8-flash (demo)',
    };
  }

  private createHandoffRecord(
    agentId: string,
    sessionId: string,
    mode: 'manual' | 'auto_resume',
  ): HandoffRecord {
    const agent = this.agents.find((a) => a.id === agentId);
    const session = this.sessionsByAgent.get(agentId)?.find((s) => s.id === sessionId);
    const id = `hof_demo_${this.seqCounter++}`;
    const record: HandoffRecord = {
      id,
      handoff_id: id,
      agent_id: agentId,
      source_session_id: sessionId,
      target_session_id: '',
      mode,
      file_path: `/opt/data/handoffs/${id}.md`,
      sha256: 'e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855',
      markdown: buildDemoHandoffMarkdown(agent?.name ?? agentId, session?.title ?? sessionId),
      created_at: Math.floor(Date.now() / 1000),
    };
    this.handoffs.unshift(record);
    return record;
  }

  async createHandoff(agentId: string, sessionId: string): Promise<HandoffRecord> {
    const record = this.createHandoffRecord(agentId, sessionId, 'manual');
    return { ...record };
  }

  async autoResumeHandoff(
    agentId: string,
    sessionId: string,
    onPhase: (ev: HandoffPhaseEvent) => void,
  ): Promise<HandoffPhaseEvent> {
    const record = this.createHandoffRecord(agentId, sessionId, 'auto_resume');

    const phase1: HandoffPhaseEvent = {
      event: 'handoff.phase',
      phase: 1,
      total_phases: 4,
      label: 'Synthesizing 5-section handoff brief',
      status: 'running',
      handoff_id: record.id,
    };
    const phase2: HandoffPhaseEvent = {
      event: 'handoff.phase',
      phase: 2,
      total_phases: 4,
      label: 'Writing durable handoff artifact to disk',
      status: 'running',
      handoff_id: record.id,
      file_path: record.file_path,
      sha256: record.sha256,
    };

    onPhase(phase1);
    onPhase(phase2);

    const child = await this.createSession(agentId, `Resumed from ${sessionId}`, sessionId);
    const source = this.sessionsByAgent.get(agentId)?.find((s) => s.id === sessionId);
    if (source) {
      source.archived = true;
    }
    record.target_session_id = child.id;

    const phase3: HandoffPhaseEvent = {
      event: 'handoff.phase',
      phase: 3,
      total_phases: 4,
      label: 'Archiving previous session and creating fresh linked session',
      status: 'running',
      handoff_id: record.id,
      new_session_id: child.id,
      parent_session_id: sessionId,
    };
    onPhase(phase3);

    const seedRun = await this.startRun(agentId, child.id, {
      prompt: `Confirm readiness from handoff ${record.id}`,
    });

    const phase4: HandoffPhaseEvent = {
      event: 'handoff.phase',
      phase: 4,
      total_phases: 4,
      label: 'Seeding fresh session with handoff brief',
      status: 'running',
      handoff_id: record.id,
      new_session_id: child.id,
      parent_session_id: sessionId,
    };
    onPhase(phase4);

    const completed: HandoffPhaseEvent = {
      event: 'handoff.completed',
      phase: 4,
      total_phases: 4,
      status: 'completed',
      handoff_id: record.id,
      agent_id: agentId,
      source_session_id: sessionId,
      new_session_id: child.id,
      seed_run_id: seedRun.run_id,
      file_path: record.file_path,
      sha256: record.sha256,
    };
    onPhase(completed);
    return completed;
  }

  async listHandoffs(agentId: string, limit = 50): Promise<HandoffRecord[]> {
    return this.handoffs
      .filter((h) => h.agent_id === agentId)
      .slice(0, limit)
      .map((h) => ({ ...h }));
  }

  async getHandoff(handoffId: string): Promise<HandoffRecord> {
    const found = this.handoffs.find((h) => h.id === handoffId);
    if (!found) {
      throw new HubApiError(404, `Handoff not found: ${handoffId}`);
    }
    return { ...found };
  }

  async updateHandoff(handoffId: string, markdown: string): Promise<HandoffRecord> {
    const found = this.handoffs.find((h) => h.id === handoffId);
    if (!found) {
      throw new HubApiError(404, `Handoff not found: ${handoffId}`);
    }
    found.markdown = markdown;
    return { ...found };
  }

  async getVpsMetrics(): Promise<VpsMetricsSnapshot> {
    return {
      recorded_at: DEMO_NOW,
      cpu_pct: 18.4,
      load1: 0.62,
      load5: 0.58,
      load15: 0.51,
      mem_used_bytes: 7_381_975_040,
      mem_total_bytes: 16_106_127_360,
      swap_used_bytes: 134_217_728,
      swap_total_bytes: 4_294_967_296,
      disk_used_bytes: 103_508_710_400,
      disk_free_bytes: 111_239_654_400,
      disk_pct: 48.2,
      agents_up: 8,
      containers_up: 5,
      units: [
        {
          name: 'hermes-toy',
          kind: 'docker',
          active_state: 'running',
          sub_state: 'healthy',
          pid: 4102,
          memory_bytes: 412_000_000,
          cpu_pct: 3.1,
          healthy: true,
          detail: 'Up 14 days',
        },
        {
          name: 'belya.service',
          kind: 'systemd',
          active_state: 'active',
          sub_state: 'running',
          pid: 2210,
          memory_bytes: 94_000_000,
          cpu_pct: 1.2,
          healthy: true,
          detail: 'Sovereign C99 daemon',
        },
        {
          name: 'almaz.service',
          kind: 'systemd',
          active_state: 'active',
          sub_state: 'running',
          pid: 2298,
          memory_bytes: 88_000_000,
          cpu_pct: 0.9,
          healthy: true,
          detail: 'Sovereign C99 daemon',
        },
        {
          name: 'agent-hub.service',
          kind: 'systemd',
          active_state: 'active',
          sub_state: 'running',
          pid: 1804,
          memory_bytes: 126_000_000,
          cpu_pct: 1.4,
          healthy: true,
          detail: 'FastAPI Hub API',
        },
      ],
    };
  }

  async getVpsMetricsHistory(hours = 24): Promise<VpsMetricsHistoryResponse> {
    const points = Array.from({ length: 12 }, (_, idx) => ({
      recorded_at: DEMO_NOW - (11 - idx) * 1800,
      cpu_pct: Number((14 + (idx % 5) * 2.1).toFixed(1)),
      load1: Number((0.45 + (idx % 4) * 0.09).toFixed(2)),
      load5: 0.55,
      load15: 0.5,
      mem_used_bytes: 7_200_000_000 + idx * 18_000_000,
      mem_total_bytes: 16_106_127_360,
      swap_used_bytes: 134_217_728,
      swap_total_bytes: 4_294_967_296,
      disk_used_bytes: 103_508_710_400,
      disk_free_bytes: 111_239_654_400,
      disk_pct: 48.2,
      agents_up: 8,
      containers_up: 5,
    }));
    return { hours, points };
  }

  async restartAgent(agentId: string): Promise<AgentRestartResponse> {
    return {
      agent_id: agentId,
      target: agentId,
      runtime: agentId === 'belya' || agentId === 'almaz' ? 'systemd' : 'docker',
      restarted: true,
      detail: 'Simulated restart in Demo Mode',
    };
  }

  async getCrons(filters?: { layer?: CronLayer; owner?: string }): Promise<CronListResponse> {
    const counts = {
      total: this.crons.length,
      hermes: this.crons.filter((j) => j.layer === 'hermes').length,
      c99: this.crons.filter((j) => j.layer === 'c99').length,
      systemd: this.crons.filter((j) => j.layer === 'systemd').length,
      host_cron: this.crons.filter((j) => j.layer === 'host_cron').length,
    };
    let jobs = this.crons;
    if (filters?.layer) {
      jobs = jobs.filter((j) => j.layer === filters.layer);
    }
    if (filters?.owner) {
      jobs = jobs.filter((j) => j.owner === filters.owner);
    }
    return { jobs: jobs.map((j) => ({ ...j })), counts };
  }

  async getCronOutput(jobUid: string): Promise<CronJobOutput> {
    const job = this.crons.find((j) => j.id === jobUid);
    if (!job) {
      throw new HubApiError(404, `Cron job not found: ${jobUid}`);
    }
    return {
      job_uid: job.id,
      layer: job.layer,
      owner: job.owner,
      job_id: job.raw_job_id,
      content: `[Demo Output] ${job.name}\n${job.last_output_preview}`,
      files: [],
      executions: [
        {
          started_at: job.last_run_at ? job.last_run_at - 4 : null,
          finished_at: job.last_run_at,
          status: job.last_status,
          summary: job.last_output_preview,
        },
      ],
    };
  }

  async controlHermesCron(
    agentId: string,
    jobId: string,
    action: CronAction,
  ): Promise<Record<string, unknown>> {
    const uid = `hermes:${agentId}:${jobId}`;
    const job = this.crons.find((j) => j.id === uid);
    if (job) {
      if (action === 'pause') job.enabled = false;
      if (action === 'resume') job.enabled = true;
      if (action === 'run') job.last_run_at = Math.floor(Date.now() / 1000);
    }
    return { ok: true, agent_id: agentId, job_id: jobId, action };
  }

  async getInbox(filters?: {
    unreadOnly?: boolean;
    severity?: InboxSeverity;
    limit?: number;
    offset?: number;
  }): Promise<InboxListResponse> {
    const unreadCount = this.inbox.filter((i) => !i.is_read).length;
    let items = this.inbox;
    if (filters?.unreadOnly) {
      items = items.filter((i) => !i.is_read);
    }
    if (filters?.severity) {
      items = items.filter((i) => i.severity === filters.severity);
    }
    const offset = filters?.offset ?? 0;
    const limit = filters?.limit ?? 50;
    return {
      items: items.slice(offset, offset + limit).map((i) => ({ ...i })),
      unread_count: unreadCount,
    };
  }

  async markInboxRead(itemId: number): Promise<InboxItem> {
    const item = this.inbox.find((i) => i.id === itemId);
    if (!item) {
      throw new HubApiError(404, `Inbox item ${itemId} not found`);
    }
    item.is_read = true;
    return { ...item };
  }

  async getVapidPublicKey(): Promise<VapidPublicKeyResponse> {
    return { public_key: '', configured: false };
  }
}

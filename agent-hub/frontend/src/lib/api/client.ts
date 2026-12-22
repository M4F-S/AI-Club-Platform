import { getPlatform, type PlatformAdapter } from '../platform';
import type { DemoTransport } from './demoTransport';
import { streamSse } from './sse';
import {
  HubApiError,
  type AgentInfo,
  type AgentRestartResponse,
  type ApprovalChoice,
  type ApprovalDecisionResponse,
  type AttachmentRef,
  type CronAction,
  type CronJobOutput,
  type CronLayer,
  type CronListResponse,
  type DevicesResponse,
  type HandoffPhaseEvent,
  type HandoffRecord,
  type HubEvent,
  type InboxItem,
  type InboxListResponse,
  type InboxSeverity,
  type LoginRequest,
  type LoginResponse,
  type MeResponse,
  type MissionOverviewResponse,
  type PasskeyOptionsResponse,
  type PasskeyVerifyResponse,
  type PushSubscribeRequest,
  type PushSubscriptionResponse,
  type RunEvent,
  type RunStatus,
  type SearchResponse,
  type SessionDetail,
  type SessionSummary,
  type StartRunRequest,
  type StartRunResponse,
  type StepUpResponse,
  type StopRunResponse,
  type UploadChunkedOptions,
  type VapidPublicKeyResponse,
  type VoiceTranscribeResponse,
  type VpsMetricsHistoryResponse,
  type VpsMetricsSnapshot,
} from './types';
import { uploadFileChunked } from './uploader';

export interface HubClientOptions {
  baseUrl?: string;
  platform?: PlatformAdapter;
  fetchImpl?: typeof fetch;
  demoMode?: boolean;
}

export interface StreamRunOptions {
  afterSeq?: number;
  signal?: AbortSignal;
  reconnect?: boolean;
  maxReconnectAttempts?: number;
  onError?: (err: Error, attempt: number) => void;
  onReconnect?: (attempt: number, lastEventId: string | undefined) => void;
}

function normalizeBaseUrl(url: string): string {
  return url.trim().replace(/\/+$/, '');
}

function safeJsonParse(raw: string): Record<string, unknown> {
  if (!raw.trim()) return {};
  try {
    const parsed: unknown = JSON.parse(raw);
    return parsed && typeof parsed === 'object' && !Array.isArray(parsed)
      ? (parsed as Record<string, unknown>)
      : { value: parsed };
  } catch {
    return { raw };
  }
}

export class HubClient {
  private baseUrl: string;
  private demoMode: boolean;
  private csrfToken: string | null = null;
  private readonly platform: PlatformAdapter;
  private readonly fetchImpl: typeof fetch;
  private demoPromise: Promise<DemoTransport> | null = null;

  constructor(options: HubClientOptions = {}) {
    this.baseUrl = normalizeBaseUrl(options.baseUrl ?? '');
    this.platform = options.platform ?? getPlatform();
    this.fetchImpl = options.fetchImpl ?? globalThis.fetch.bind(globalThis);
    this.demoMode = Boolean(options.demoMode);
  }

  private getDemo(): Promise<DemoTransport> {
    if (!this.demoPromise) {
      this.demoPromise = import('./demoTransport').then((mod) => new mod.DemoTransport());
    }
    return this.demoPromise;
  }

  setBaseUrl(url: string): void {
    this.baseUrl = normalizeBaseUrl(url);
  }

  getBaseUrl(): string {
    return this.baseUrl;
  }

  enableDemoMode(enabled = true): void {
    this.demoMode = enabled;
  }

  isDemoMode(): boolean {
    return this.demoMode;
  }

  getPlatform(): PlatformAdapter {
    return this.platform;
  }

  getCsrfToken(): string | null {
    return this.csrfToken;
  }

  setCsrfToken(token: string | null): void {
    this.csrfToken = token;
  }

  private getCredentialsMode(): RequestCredentials {
    return this.platform.isNative ? 'omit' : 'include';
  }

  private async buildAuthHeaders(mutating: boolean): Promise<Record<string, string>> {
    const headers: Record<string, string> = {};
    if (this.platform.isNative) {
      const token = await this.platform.tokenStore.getToken();
      if (token) {
        headers.Authorization = `Bearer ${token}`;
      }
      return headers;
    }
    if (mutating && this.csrfToken) {
      headers['X-CSRF-Token'] = this.csrfToken;
    }
    return headers;
  }

  private async requestJson<T>(
    method: 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE',
    path: string,
    body?: unknown,
    signal?: AbortSignal,
  ): Promise<T> {
    const mutating = method !== 'GET';
    const authHeaders = await this.buildAuthHeaders(mutating);
    const headers: Record<string, string> = {
      Accept: 'application/json',
      ...authHeaders,
    };
    let serializedBody: string | undefined;
    if (body !== undefined) {
      headers['Content-Type'] = 'application/json';
      serializedBody = JSON.stringify(body);
    }

    const response = await this.fetchImpl(`${this.baseUrl}${path}`, {
      method,
      headers,
      body: serializedBody,
      credentials: this.getCredentialsMode(),
      signal,
    });

    if (!response.ok) {
      let detail = response.statusText || 'Request failed';
      try {
        const text = await response.text();
        if (text) {
          try {
            const parsed = JSON.parse(text) as { detail?: unknown };
            detail = typeof parsed.detail === 'string' ? parsed.detail : text.slice(0, 500);
          } catch {
            detail = text.slice(0, 500);
          }
        }
      } catch {
        // Keep statusText fallback.
      }
      const retryHeader = response.headers.get('Retry-After');
      const retryAfter = retryHeader ? Number.parseInt(retryHeader, 10) : undefined;
      throw new HubApiError(
        response.status,
        detail,
        Number.isFinite(retryAfter) ? retryAfter : undefined,
      );
    }

    return (await response.json()) as T;
  }

  // ── Auth & Security ────────────────────────────────────────────────────────

  async login(req: LoginRequest): Promise<LoginResponse> {
    const payload: LoginRequest = {
      ...req,
      client_type: req.client_type ?? (this.platform.isNative ? 'native' : 'web'),
    };
    const res = this.demoMode
      ? await (await this.getDemo()).login(payload)
      : await this.requestJson<LoginResponse>('POST', '/api/auth/login', payload);

    if (res.auth_mode === 'bearer' && res.access_token) {
      await this.platform.tokenStore.setToken(res.access_token);
      this.csrfToken = null;
    } else if (res.csrf_token) {
      this.csrfToken = res.csrf_token;
    }
    return res;
  }

  async logout(): Promise<{ ok: boolean }> {
    try {
      return this.demoMode
        ? { ok: true }
        : await this.requestJson<{ ok: boolean }>('POST', '/api/auth/logout');
    } finally {
      this.csrfToken = null;
      await this.platform.tokenStore.clearToken();
    }
  }

  async me(): Promise<MeResponse> {
    const res = this.demoMode
      ? await (await this.getDemo()).me()
      : await this.requestJson<MeResponse>('GET', '/api/auth/me');
    if (res.csrf_token) {
      this.csrfToken = res.csrf_token;
    }
    return res;
  }

  async stepUp(totpCode: string): Promise<StepUpResponse> {
    if (this.demoMode) return (await this.getDemo()).stepUp();
    return this.requestJson<StepUpResponse>('POST', '/api/auth/step-up', {
      totp_code: totpCode,
    });
  }

  async listDevices(): Promise<DevicesResponse> {
    if (this.demoMode) return (await this.getDemo()).listDevices();
    return this.requestJson<DevicesResponse>('GET', '/api/auth/devices');
  }

  async revokeDevice(sessionId: string): Promise<{ ok: boolean; revoked_session_id: string }> {
    if (this.demoMode) return { ok: true, revoked_session_id: sessionId };
    return this.requestJson('DELETE', `/api/auth/devices/${encodeURIComponent(sessionId)}`);
  }

  async passkeyRegisterOptions(): Promise<PasskeyOptionsResponse> {
    return this.requestJson<PasskeyOptionsResponse>('POST', '/api/auth/passkeys/register/options');
  }

  async passkeyRegisterVerify(
    challengeId: string,
    credential: Record<string, unknown>,
    deviceName = 'Passkey',
  ): Promise<PasskeyVerifyResponse> {
    return this.requestJson<PasskeyVerifyResponse>('POST', '/api/auth/passkeys/register/verify', {
      challenge_id: challengeId,
      credential,
      device_name: deviceName,
    });
  }

  async passkeyLoginOptions(username = ''): Promise<PasskeyOptionsResponse> {
    return this.requestJson<PasskeyOptionsResponse>('POST', '/api/auth/passkeys/login/options', {
      username,
    });
  }

  async passkeyLoginVerify(
    challengeId: string,
    credential: Record<string, unknown>,
    deviceName = 'Passkey',
  ): Promise<LoginResponse> {
    const res = await this.requestJson<LoginResponse>('POST', '/api/auth/passkeys/login/verify', {
      challenge_id: challengeId,
      credential,
      client_type: this.platform.isNative ? 'native' : 'web',
      device_name: deviceName,
    });
    if (res.auth_mode === 'bearer' && res.access_token) {
      await this.platform.tokenStore.setToken(res.access_token);
      this.csrfToken = null;
    } else if (res.csrf_token) {
      this.csrfToken = res.csrf_token;
    }
    return res;
  }

  // ── Agents & Sessions ──────────────────────────────────────────────────────

  async listAgents(): Promise<AgentInfo[]> {
    if (this.demoMode) return (await this.getDemo()).listAgents();
    const res = await this.requestJson<{ agents: AgentInfo[] }>('GET', '/api/agents');
    return res.agents;
  }

  async listSessions(
    agentId: string,
    options?: { includeArchived?: boolean },
  ): Promise<SessionSummary[]> {
    if (this.demoMode) return (await this.getDemo()).listSessions(agentId, Boolean(options?.includeArchived));
    const qs = options?.includeArchived ? '?include_archived=true' : '';
    const res = await this.requestJson<{ sessions: SessionSummary[] }>(
      'GET',
      `/api/agents/${encodeURIComponent(agentId)}/sessions${qs}`,
    );
    return res.sessions;
  }

  async createSession(
    agentId: string,
    title = '',
    parentSessionId: string | null = null,
  ): Promise<SessionSummary> {
    if (this.demoMode) return (await this.getDemo()).createSession(agentId, title, parentSessionId);
    return this.requestJson<SessionSummary>(
      'POST',
      `/api/agents/${encodeURIComponent(agentId)}/sessions`,
      { title, parent_session_id: parentSessionId },
    );
  }

  async getSessionDetail(agentId: string, sessionId: string): Promise<SessionDetail> {
    if (this.demoMode) return (await this.getDemo()).getSessionDetail(agentId, sessionId);
    return this.requestJson<SessionDetail>(
      'GET',
      `/api/agents/${encodeURIComponent(agentId)}/sessions/${encodeURIComponent(sessionId)}`,
    );
  }

  async startRun(
    agentId: string,
    sessionId: string,
    req: StartRunRequest,
  ): Promise<StartRunResponse> {
    if (this.demoMode) return (await this.getDemo()).startRun(agentId, sessionId, req);
    return this.requestJson<StartRunResponse>(
      'POST',
      `/api/agents/${encodeURIComponent(agentId)}/sessions/${encodeURIComponent(sessionId)}/runs`,
      req,
    );
  }

  // ── Runs & SSE Streaming ───────────────────────────────────────────────────

  async getRun(runId: string): Promise<RunStatus> {
    if (this.demoMode) return (await this.getDemo()).getRun(runId);
    return this.requestJson<RunStatus>('GET', `/api/runs/${encodeURIComponent(runId)}`);
  }

  async streamRunEvents(
    runId: string,
    onEvent: (ev: RunEvent) => void,
    options: StreamRunOptions = {},
  ): Promise<void> {
    if (this.demoMode) {
      await (await this.getDemo()).streamRunEvents(runId, onEvent, options.signal);
      return;
    }
    const authHeaders = await this.buildAuthHeaders(false);
    await streamSse({
      url: `${this.baseUrl}/api/runs/${encodeURIComponent(runId)}/events`,
      method: 'GET',
      headers: authHeaders,
      credentials: this.getCredentialsMode(),
      fetchImpl: this.fetchImpl,
      signal: options.signal,
      initialAfterSeq: options.afterSeq,
      reconnect: options.reconnect ?? true,
      maxReconnectAttempts: options.maxReconnectAttempts,
      terminalEvents: ['run.completed', 'run.failed'],
      onError: options.onError,
      onReconnect: options.onReconnect,
      onEvent: (frame) => {
        const seq =
          frame.id !== undefined && /^\d+$/.test(frame.id)
            ? Number.parseInt(frame.id, 10)
            : undefined;
        onEvent({
          seq,
          event: frame.event,
          data: safeJsonParse(frame.data),
        });
      },
    });
  }

  async submitApproval(
    runId: string,
    requestId: string,
    choice: ApprovalChoice,
  ): Promise<ApprovalDecisionResponse> {
    if (this.demoMode) return (await this.getDemo()).submitApproval(runId, requestId, choice);
    return this.requestJson<ApprovalDecisionResponse>(
      'POST',
      `/api/runs/${encodeURIComponent(runId)}/approval`,
      { request_id: requestId, choice },
    );
  }

  async stopRun(runId: string): Promise<StopRunResponse> {
    if (this.demoMode) return (await this.getDemo()).stopRun(runId);
    return this.requestJson<StopRunResponse>(
      'POST',
      `/api/runs/${encodeURIComponent(runId)}/stop`,
    );
  }

  // ── Chunked Uploads & Voice ────────────────────────────────────────────────

  async uploadFileChunked(
    agentId: string,
    file: Blob,
    filename?: string,
    options: UploadChunkedOptions = {},
  ): Promise<AttachmentRef> {
    const resolvedName =
      filename || (typeof File !== 'undefined' && file instanceof File ? file.name : 'upload.bin');
    if (this.demoMode) {
      return (await this.getDemo()).uploadFileChunked(agentId, file, resolvedName, options);
    }
    return uploadFileChunked({
      baseUrl: this.baseUrl,
      agentId,
      file,
      filename: resolvedName,
      mimeType: options.mimeType,
      sha256: options.sha256,
      chunkSize: options.chunkSize,
      maxChunkRetries: options.maxChunkRetries,
      credentials: this.getCredentialsMode(),
      fetchImpl: this.fetchImpl,
      signal: options.signal,
      getHeaders: (mutating) => this.buildAuthHeaders(mutating),
      onProgress: options.onProgress,
    });
  }

  async transcribeVoice(
    audioBlob: Blob,
    filename = 'voice.webm',
    agentId?: string,
  ): Promise<VoiceTranscribeResponse> {
    if (this.demoMode) return (await this.getDemo()).transcribeVoice();
    const form = new FormData();
    form.append('file', audioBlob, filename);
    if (agentId) {
      form.append('agent_id', agentId);
    }
    const headers = await this.buildAuthHeaders(true);
    const resp = await this.fetchImpl(`${this.baseUrl}/api/voice/transcribe`, {
      method: 'POST',
      headers,
      body: form,
      credentials: this.getCredentialsMode(),
    });
    if (!resp.ok) {
      const detail = await resp.text().catch(() => resp.statusText);
      throw new HubApiError(resp.status, detail || 'Voice transcription failed');
    }
    return (await resp.json()) as VoiceTranscribeResponse;
  }

  getUploadPreviewUrl(uploadId: string): string {
    return `${this.baseUrl}/api/uploads/${encodeURIComponent(uploadId)}/preview`;
  }

  getUploadMediaUrl(uploadId: string): string {
    return `${this.baseUrl}/api/uploads/${encodeURIComponent(uploadId)}/preview?raw=1`;
  }

  // ── Handoffs (Manual + 4-Phase Auto-Resume SSE) ────────────────────────────

  async createHandoff(agentId: string, sessionId: string): Promise<HandoffRecord> {
    if (this.demoMode) return (await this.getDemo()).createHandoff(agentId, sessionId);
    return this.requestJson<HandoffRecord>(
      'POST',
      `/api/agents/${encodeURIComponent(agentId)}/sessions/${encodeURIComponent(sessionId)}/handoff`,
      { mode: 'manual' },
    );
  }

  async autoResumeHandoff(
    agentId: string,
    sessionId: string,
    onPhase: (ev: HandoffPhaseEvent) => void,
    signal?: AbortSignal,
  ): Promise<HandoffPhaseEvent | null> {
    if (this.demoMode) {
      return (await this.getDemo()).autoResumeHandoff(agentId, sessionId, onPhase);
    }
    const authHeaders = await this.buildAuthHeaders(true);
    let finalEvent: HandoffPhaseEvent | null = null;
    await streamSse({
      url: `${this.baseUrl}/api/agents/${encodeURIComponent(agentId)}/sessions/${encodeURIComponent(sessionId)}/handoff`,
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        ...authHeaders,
      },
      body: JSON.stringify({ mode: 'auto_resume' }),
      credentials: this.getCredentialsMode(),
      fetchImpl: this.fetchImpl,
      signal,
      reconnect: false,
      terminalEvents: ['handoff.completed', 'handoff.failed'],
      onEvent: (frame) => {
        const payload = safeJsonParse(frame.data) as unknown as HandoffPhaseEvent;
        const normalized: HandoffPhaseEvent = {
          ...payload,
          event: payload.event || frame.event,
        };
        if (normalized.event === 'handoff.completed' || normalized.event === 'handoff.failed') {
          finalEvent = normalized;
        }
        onPhase(normalized);
      },
    });
    return finalEvent;
  }

  async listHandoffs(agentId: string, limit = 50): Promise<HandoffRecord[]> {
    if (this.demoMode) return (await this.getDemo()).listHandoffs(agentId, limit);
    const res = await this.requestJson<{ handoffs: HandoffRecord[] }>(
      'GET',
      `/api/agents/${encodeURIComponent(agentId)}/handoffs?limit=${encodeURIComponent(String(limit))}`,
    );
    return res.handoffs;
  }

  async getHandoff(handoffId: string): Promise<HandoffRecord> {
    if (this.demoMode) return (await this.getDemo()).getHandoff(handoffId);
    return this.requestJson<HandoffRecord>('GET', `/api/handoffs/${encodeURIComponent(handoffId)}`);
  }

  async updateHandoff(handoffId: string, markdown: string): Promise<HandoffRecord> {
    if (this.demoMode) return (await this.getDemo()).updateHandoff(handoffId, markdown);
    return this.requestJson<HandoffRecord>(
      'PUT',
      `/api/handoffs/${encodeURIComponent(handoffId)}`,
      { markdown },
    );
  }

  // ── Ops Telemetry, 4-Layer Crons, Briefing Inbox & Push ───────────────────

  async getVpsMetrics(): Promise<VpsMetricsSnapshot> {
    if (this.demoMode) return (await this.getDemo()).getVpsMetrics();
    return this.requestJson<VpsMetricsSnapshot>('GET', '/api/ops/metrics');
  }

  async getVpsMetricsHistory(hours = 24): Promise<VpsMetricsHistoryResponse> {
    if (this.demoMode) return (await this.getDemo()).getVpsMetricsHistory(hours);
    return this.requestJson<VpsMetricsHistoryResponse>(
      'GET',
      `/api/ops/metrics/history?hours=${encodeURIComponent(String(hours))}`,
    );
  }

  async restartAgent(agentId: string): Promise<AgentRestartResponse> {
    if (this.demoMode) return (await this.getDemo()).restartAgent(agentId);
    return this.requestJson<AgentRestartResponse>(
      'POST',
      `/api/ops/agents/${encodeURIComponent(agentId)}/restart`,
    );
  }

  async getCrons(filters?: { layer?: CronLayer; owner?: string }): Promise<CronListResponse> {
    if (this.demoMode) return (await this.getDemo()).getCrons(filters);
    const params = new URLSearchParams();
    if (filters?.layer) params.set('layer', filters.layer);
    if (filters?.owner) params.set('owner', filters.owner);
    const qs = params.toString() ? `?${params.toString()}` : '';
    return this.requestJson<CronListResponse>('GET', `/api/crons${qs}`);
  }

  async getCronOutput(jobUid: string): Promise<CronJobOutput> {
    if (this.demoMode) return (await this.getDemo()).getCronOutput(jobUid);
    return this.requestJson<CronJobOutput>(
      'GET',
      `/api/crons/${encodeURIComponent(jobUid)}/output`,
    );
  }

  async controlHermesCron(
    agentId: string,
    jobId: string,
    action: CronAction,
  ): Promise<Record<string, unknown>> {
    if (this.demoMode) return (await this.getDemo()).controlHermesCron(agentId, jobId, action);
    return this.requestJson<Record<string, unknown>>(
      'POST',
      `/api/crons/hermes/${encodeURIComponent(agentId)}/${encodeURIComponent(jobId)}/${encodeURIComponent(action)}`,
    );
  }

  async getInbox(filters?: {
    unreadOnly?: boolean;
    severity?: InboxSeverity;
    limit?: number;
    offset?: number;
  }): Promise<InboxListResponse> {
    if (this.demoMode) return (await this.getDemo()).getInbox(filters);
    const params = new URLSearchParams();
    if (filters?.unreadOnly) params.set('unread_only', 'true');
    if (filters?.severity) params.set('severity', filters.severity);
    if (filters?.limit !== undefined) params.set('limit', String(filters.limit));
    if (filters?.offset !== undefined) params.set('offset', String(filters.offset));
    const qs = params.toString() ? `?${params.toString()}` : '';
    return this.requestJson<InboxListResponse>('GET', `/api/inbox${qs}`);
  }

  async markInboxRead(itemId: number): Promise<InboxItem> {
    if (this.demoMode) return (await this.getDemo()).markInboxRead(itemId);
    return this.requestJson<InboxItem>(
      'POST',
      `/api/inbox/${encodeURIComponent(String(itemId))}/read`,
    );
  }

  async getVapidPublicKey(): Promise<VapidPublicKeyResponse> {
    if (this.demoMode) return (await this.getDemo()).getVapidPublicKey();
    return this.requestJson<VapidPublicKeyResponse>('GET', '/api/push/vapid-public-key');
  }

  async subscribePush(subscription: PushSubscribeRequest): Promise<PushSubscriptionResponse> {
    if (this.demoMode) {
      return { endpoint: subscription.endpoint, created_at: Math.floor(Date.now() / 1000) };
    }
    return this.requestJson<PushSubscriptionResponse>('POST', '/api/push/subscribe', subscription);
  }

  // ── Phase 1: Mission Control, Unified Event Bus & Global Search ───────────

  async getMissionOverview(): Promise<MissionOverviewResponse> {
    if (this.demoMode) {
      const agents = await (await this.getDemo()).listAgents();
      return {
        agents: agents.map((a) => ({ ...a, active_run: null, estimated_cost_usd: 0 })),
        active_runs: [],
        pending_approvals: [],
        recent_events: [],
        spend: { total_cost_usd: 0, total_input_tokens: 0, total_output_tokens: 0, by_agent: [] },
      };
    }
    return this.requestJson<MissionOverviewResponse>('GET', '/api/mission/overview');
  }

  async globalSearch(
    query: string,
    options?: { agentId?: string; limit?: number },
  ): Promise<SearchResponse> {
    const clean = query.trim();
    if (!clean || this.demoMode) {
      return { query: clean, results: [], count: 0 };
    }
    const params = new URLSearchParams({ q: clean });
    if (options?.agentId) params.set('agent_id', options.agentId);
    if (options?.limit) params.set('limit', String(options.limit));
    return this.requestJson<SearchResponse>('GET', `/api/search?${params.toString()}`);
  }

  async streamHubEvents(
    onEvent: (ev: HubEvent) => void,
    options: {
      topics?: string[];
      afterId?: number;
      signal?: AbortSignal;
      onOpen?: () => void;
      onError?: (err: Error, attempt: number) => void;
    } = {},
  ): Promise<void> {
    if (this.demoMode) return;
    const params = new URLSearchParams();
    if (options.topics && options.topics.length > 0) {
      params.set('topics', options.topics.join(','));
    }
    if (options.afterId && options.afterId > 0) {
      params.set('after_id', String(options.afterId));
    }
    const qs = params.toString() ? `?${params.toString()}` : '';
    const authHeaders = await this.buildAuthHeaders(false);
    await streamSse({
      url: `${this.baseUrl}/api/stream${qs}`,
      method: 'GET',
      headers: authHeaders,
      credentials: this.getCredentialsMode(),
      fetchImpl: this.fetchImpl,
      signal: options.signal,
      initialAfterSeq: options.afterId,
      reconnect: true,
      maxReconnectAttempts: 12,
      onError: options.onError,
      onEvent: (frame) => {
        options.onOpen?.();
        const parsed = safeJsonParse(frame.data) as unknown as HubEvent;
        if (parsed && typeof parsed.kind === 'string') {
          onEvent(parsed);
        }
      },
    });
  }
}

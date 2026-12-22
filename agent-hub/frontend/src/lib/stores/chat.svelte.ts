import type { HubClient } from '../api/client';
import {
  HubApiError,
  type AgentInfo,
  type ApprovalChoice,
  type AttachmentRef,
  type HandoffPhaseEvent,
  type HandoffRecord,
  type RunEvent,
  type SessionSummary,
  type TokenUsage,
  type TranscriptTurn,
} from '../api/types';

export type TokenWarningTier = 'green' | 'amber' | 'red';

export type ActiveRunStatus =
  | 'idle'
  | 'starting'
  | 'streaming'
  | 'awaiting_approval'
  | 'stopping'
  | 'error';

export interface TokenUsageView extends TokenUsage {
  pct: number;
  tier: TokenWarningTier;
  cache_hit_pct: number;
}

export interface ToolCallItem {
  id: string;
  name: string;
  args: unknown;
  status: 'running' | 'completed' | 'failed';
  result?: unknown;
  error?: string;
  durationMs?: number;
}

export interface ChatMessage {
  id: string;
  role: 'user' | 'assistant' | 'tool' | 'system';
  content: string;
  thinking: string;
  toolName?: string | null;
  toolCalls: ToolCallItem[];
  attachments: AttachmentRef[];
  tokenCount: number;
  timestamp: number;
  streaming?: boolean;
  error?: string;
}

export interface PendingApproval {
  run_id: string;
  request_id: string;
  tool: string;
  args: unknown;
  requires_step_up: boolean;
  expires_at?: number;
  timeout_s?: number;
}

export interface HandoffProgressState {
  active: boolean;
  phase: number;
  total_phases: number;
  label: string;
  status: 'running' | 'completed' | 'failed';
  handoff_id?: string;
  source_session_id?: string;
  new_session_id?: string;
  seed_run_id?: string;
  error?: string;
}

export interface ChatStoreOptions {
  batchIntervalMs?: number;
}

const DEFAULT_CONTEXT_LIMIT = 128_000;

export function computeWarningTier(pct: number): TokenWarningTier {
  if (pct > 80) return 'red';
  if (pct >= 60) return 'amber';
  return 'green';
}

export function resolveImagePreviewUrl(att: AttachmentRef, uploadPreviewUrl: string): string {
  if (att.thumbnail_url) return att.thumbnail_url;
  if (att.image_data_urls && att.image_data_urls.length > 0) return att.image_data_urls[0];
  return uploadPreviewUrl;
}

export function resolveVideoPosterUrl(
  att: AttachmentRef,
  fallbackPreviewUrl?: string,
): string | undefined {
  if (att.thumbnail_url) return att.thumbnail_url;
  if (att.image_data_urls && att.image_data_urls.length > 0) return att.image_data_urls[0];
  return fallbackPreviewUrl;
}

export function resolvePlayableMediaUrl(_att: AttachmentRef, uploadPreviewUrl: string): string {
  return uploadPreviewUrl;
}

export function getHandoffSaveLabel(
  saving: boolean,
  savedNotice: boolean,
  isDirty: boolean,
): string {
  if (saving) return 'Saving…';
  if (savedNotice && !isDirty) return 'Saved';
  return 'Save Edits';
}

export interface ComposerSubmitCheck {
  disabled: boolean;
  isStreaming: boolean;
  hasUploading: boolean;
  processingVoice: boolean;
  hasAgent: boolean;
  prompt: string;
  readyAttachmentCount: number;
}

export function canSubmitComposer(state: ComposerSubmitCheck): boolean {
  return (
    !state.disabled &&
    !state.isStreaming &&
    !state.hasUploading &&
    !state.processingVoice &&
    state.hasAgent &&
    (state.prompt.trim().length > 0 || state.readyAttachmentCount > 0)
  );
}

export function buildTokenUsageView(
  usage?: Partial<TokenUsage> | null,
  fallbackLimit = DEFAULT_CONTEXT_LIMIT,
): TokenUsageView {
  const context_limit = Math.max(
    1,
    Number(usage?.context_limit ?? fallbackLimit) || DEFAULT_CONTEXT_LIMIT,
  );
  const context_tokens = Math.max(0, Number(usage?.context_tokens ?? 0) || 0);
  const input_tokens = Math.max(0, Number(usage?.input_tokens ?? 0) || 0);
  const output_tokens = Math.max(0, Number(usage?.output_tokens ?? 0) || 0);
  const cached_tokens = Math.max(0, Number(usage?.cached_tokens ?? 0) || 0);
  const reasoning_tokens = Math.max(0, Number(usage?.reasoning_tokens ?? 0) || 0);
  const estimated_cost_usd = Math.max(0, Number(usage?.estimated_cost_usd ?? 0) || 0);

  const rawPct = (context_tokens / context_limit) * 100;
  const pct = Math.round(rawPct * 10) / 10;
  const rawCacheHit = input_tokens > 0 ? (cached_tokens / input_tokens) * 100 : 0;
  const cache_hit_pct = Math.min(100, Math.round(rawCacheHit * 10) / 10);

  return {
    context_tokens,
    context_limit,
    input_tokens,
    output_tokens,
    cached_tokens,
    reasoning_tokens,
    estimated_cost_usd,
    pct,
    tier: computeWarningTier(pct),
    cache_hit_pct,
  };
}

function nowMs(): number {
  return Date.now();
}

function extractDeltaText(data: Record<string, unknown>): string {
  if (typeof data.delta === 'string') return data.delta;
  if (typeof data.text === 'string') return data.text;
  if (typeof data.content === 'string') return data.content;
  return '';
}

function extractToolName(data: Record<string, unknown>): string {
  if (typeof data.tool_name === 'string' && data.tool_name) return data.tool_name;
  if (typeof data.tool === 'string' && data.tool) return data.tool;
  if (typeof data.name === 'string' && data.name) return data.name;
  return 'tool';
}

function normalizeRole(role: string): ChatMessage['role'] {
  if (role === 'user' || role === 'assistant' || role === 'tool' || role === 'system') {
    return role;
  }
  return 'assistant';
}

function formatError(err: unknown): string {
  if (err instanceof HubApiError) {
    return err.detail || `Request failed (${err.status})`;
  }
  if (err instanceof Error) {
    return err.message;
  }
  return 'Unexpected error';
}

export class ChatStore {
  readonly client: HubClient;
  private readonly batchIntervalMs: number;

  agents = $state<AgentInfo[]>([]);
  activeAgentId = $state<string | null>(null);
  sessions = $state<SessionSummary[]>([]);
  activeSession = $state<SessionSummary | null>(null);
  messages = $state<ChatMessage[]>([]);
  tokenUsage = $state<TokenUsageView>(buildTokenUsageView(null));
  activeRunStatus = $state<ActiveRunStatus>('idle');
  activeRunId = $state<string | null>(null);
  pendingApproval = $state<PendingApproval | null>(null);
  handoffProgress = $state<HandoffProgressState | null>(null);
  handoffDrawerRecord = $state<HandoffRecord | null>(null);
  handoffHistory = $state<HandoffRecord[]>([]);
  loadingAgents = $state<boolean>(false);
  loadingSession = $state<boolean>(false);
  syncingSession = $state<boolean>(false);
  creatingHandoff = $state<boolean>(false);
  includeArchivedSessions = $state<boolean>(false);
  error = $state<string | null>(null);

  activeAgent = $derived(this.agents.find((a) => a.id === this.activeAgentId) ?? null);
  isStreaming = $derived(
    this.activeRunStatus === 'starting' ||
      this.activeRunStatus === 'streaming' ||
      this.activeRunStatus === 'awaiting_approval' ||
      this.activeRunStatus === 'stopping',
  );

  // Batching diagnostics & internal buffers
  private msgSeq = 1;
  private toolSeq = 1;
  private selectionSeq = 0;
  private streamingMessageId: string | null = null;
  private pendingTextDelta = '';
  private pendingThinkingDelta = '';
  private flushTimer: ReturnType<typeof setTimeout> | null = null;
  private flushRafId: number | null = null;
  private lastFlushAt = 0;
  private runAbortController: AbortController | null = null;
  private handoffAbortController: AbortController | null = null;
  private _deltaEvents = 0;
  private _flushes = 0;

  constructor(client: HubClient, options: ChatStoreOptions = {}) {
    this.client = client;
    this.batchIntervalMs = Math.max(10, options.batchIntervalMs ?? 50);
  }

  get batchStats(): { deltaEvents: number; flushes: number } {
    return {
      deltaEvents: this._deltaEvents,
      flushes: this._flushes,
    };
  }

  clearError(): void {
    this.error = null;
  }

  private nextMessageId(prefix: string): string {
    return `${prefix}-${this.msgSeq++}`;
  }

  private getContextLimit(): number {
    return this.activeAgent?.context_limit ?? this.tokenUsage.context_limit ?? DEFAULT_CONTEXT_LIMIT;
  }

  private transcriptToMessages(turns: TranscriptTurn[]): ChatMessage[] {
    return turns.map((turn, idx) => ({
      id: `turn-${idx + 1}-${turn.timestamp}`,
      role: normalizeRole(turn.role),
      content: turn.content ?? '',
      thinking: '',
      toolName: turn.tool_name,
      toolCalls: [],
      attachments: [],
      tokenCount: turn.token_count ?? 0,
      timestamp: turn.timestamp || Math.floor(Date.now() / 1000),
      streaming: false,
    }));
  }

  async loadAgents(): Promise<AgentInfo[]> {
    this.loadingAgents = true;
    this.error = null;
    try {
      const list = await this.client.listAgents();
      this.agents = list;
      if (list.length > 0) {
        const targetId =
          this.activeAgentId && list.some((a) => a.id === this.activeAgentId)
            ? this.activeAgentId
            : list[0].id;
        await this.selectAgent(targetId);
      }
      return list;
    } catch (err) {
      this.error = formatError(err);
      return [];
    } finally {
      this.loadingAgents = false;
    }
  }

  async selectAgent(agentId: string): Promise<void> {
    const seq = ++this.selectionSeq;
    this.cancelLocalStream();
    this.activeAgentId = agentId;
    this.handoffProgress = null;
    this.error = null;
    this.loadingSession = true;

    try {
      const sessions = await this.client.listSessions(agentId, {
        includeArchived: this.includeArchivedSessions,
      });
      if (seq !== this.selectionSeq) return;
      this.sessions = sessions;

      const agent = this.agents.find((a) => a.id === agentId);
      const telegramActive = sessions.find((s) => s.is_telegram_active);
      const preferredId =
        telegramActive?.id ??
        (agent?.active_session_id && sessions.some((s) => s.id === agent.active_session_id)
          ? agent.active_session_id
          : sessions[0]?.id);

      if (preferredId) {
        await this.loadSessionDetail(agentId, preferredId, seq);
      } else {
        const created = await this.client.createSession(agentId, '');
        if (seq !== this.selectionSeq) return;
        this.sessions = [created];
        this.activeSession = created;
        this.messages = [];
        this.tokenUsage = buildTokenUsageView(created.usage, agent?.context_limit);
      }

      if (seq !== this.selectionSeq) return;
      // Load recent handoffs in the background without blocking chat
      void this.refreshHandoffs(agentId);
    } catch (err) {
      if (seq === this.selectionSeq) {
        this.error = formatError(err);
      }
    } finally {
      if (seq === this.selectionSeq) {
        this.loadingSession = false;
      }
    }
  }

  async toggleArchivedSessions(includeArchived: boolean): Promise<void> {
    this.includeArchivedSessions = includeArchived;
    if (!this.activeAgentId) return;
    const targetAgent = this.activeAgentId;
    try {
      const sessions = await this.client.listSessions(targetAgent, {
        includeArchived,
      });
      if (this.activeAgentId === targetAgent) {
        this.sessions = sessions;
      }
    } catch (err) {
      this.error = formatError(err);
    }
  }

  async refreshHandoffs(agentId?: string): Promise<HandoffRecord[]> {
    const target = agentId ?? this.activeAgentId;
    if (!target) return [];
    try {
      const list = await this.client.listHandoffs(target, 30);
      if (target === this.activeAgentId) {
        this.handoffHistory = list;
      }
      return list;
    } catch {
      return [];
    }
  }

  async selectSession(sessionId: string): Promise<void> {
    if (!this.activeAgentId) return;
    const seq = ++this.selectionSeq;
    const agentId = this.activeAgentId;
    this.cancelLocalStream();
    this.loadingSession = true;
    this.error = null;

    try {
      await this.loadSessionDetail(agentId, sessionId, seq);
    } catch (err) {
      if (seq === this.selectionSeq) {
        this.error = formatError(err);
      }
    } finally {
      if (seq === this.selectionSeq) {
        this.loadingSession = false;
      }
    }
  }

  private async loadSessionDetail(
    agentId: string,
    sessionId: string,
    seq: number,
  ): Promise<void> {
    const detail = await this.client.getSessionDetail(agentId, sessionId);
    if (seq !== this.selectionSeq) return;

    const existing = this.sessions.find((s) => s.id === sessionId) ?? null;
    const resolvedSession: SessionSummary = detail.session ??
      existing ?? {
        id: sessionId,
        agent_id: agentId,
        title: sessionId,
        parent_session_id: null,
        updated_at: Math.floor(Date.now() / 1000),
        message_count: detail.transcript.length,
        archived: false,
        usage: detail.usage,
      };

    this.activeSession = resolvedSession;
    this.messages = this.transcriptToMessages(detail.transcript);
    this.tokenUsage = buildTokenUsageView(detail.usage, this.getContextLimit());
    this.pendingApproval = null;
    this.activeRunStatus = 'idle';
    this.activeRunId = null;
  }

  async openParentSession(): Promise<void> {
    const parentId = this.activeSession?.parent_session_id;
    if (!parentId || !this.activeAgentId) return;
    if (!this.sessions.some((s) => s.id === parentId)) {
      this.includeArchivedSessions = true;
      try {
        this.sessions = await this.client.listSessions(this.activeAgentId, {
          includeArchived: true,
        });
      } catch {
        // Still attempt direct detail fetch below.
      }
    }
    await this.selectSession(parentId);
  }

  async createNewSession(
    title = '',
    parentSessionId: string | null = null,
  ): Promise<SessionSummary | null> {
    if (!this.activeAgentId) return null;
    const seq = ++this.selectionSeq;
    const agentId = this.activeAgentId;
    this.cancelLocalStream();
    this.error = null;
    try {
      const created = await this.client.createSession(agentId, title, parentSessionId);
      if (seq !== this.selectionSeq) return created;
      this.sessions = [created, ...this.sessions.filter((s) => s.id !== created.id)];
      this.activeSession = created;
      this.messages = [];
      this.tokenUsage = buildTokenUsageView(created.usage, this.getContextLimit());
      this.pendingApproval = null;
      this.handoffProgress = null;
      return created;
    } catch (err) {
      if (seq === this.selectionSeq) {
        this.error = formatError(err);
      }
      return null;
    }
  }

  // ── 50ms requestAnimationFrame Token Batching ─────────────────────────────

  private scheduleDeltaFlush(): void {
    if (this.flushTimer !== null || this.flushRafId !== null) {
      return;
    }
    const elapsed = nowMs() - this.lastFlushAt;
    const delay = Math.max(0, this.batchIntervalMs - elapsed);

    this.flushTimer = setTimeout(() => {
      this.flushTimer = null;
      if (typeof globalThis.requestAnimationFrame === 'function') {
        this.flushRafId = globalThis.requestAnimationFrame(() => {
          this.flushRafId = null;
          this.commitBufferedDeltas();
        });
      } else {
        this.commitBufferedDeltas();
      }
    }, delay);
  }

  private cancelPendingFlush(): void {
    if (this.flushTimer !== null) {
      clearTimeout(this.flushTimer);
      this.flushTimer = null;
    }
    if (this.flushRafId !== null && typeof globalThis.cancelAnimationFrame === 'function') {
      globalThis.cancelAnimationFrame(this.flushRafId);
      this.flushRafId = null;
    }
  }

  private commitBufferedDeltas(): void {
    if (!this.pendingTextDelta && !this.pendingThinkingDelta) {
      return;
    }
    const textChunk = this.pendingTextDelta;
    const thinkingChunk = this.pendingThinkingDelta;
    this.pendingTextDelta = '';
    this.pendingThinkingDelta = '';
    this.lastFlushAt = nowMs();
    this._flushes += 1;

    const targetId = this.streamingMessageId;
    if (!targetId) return;

    const idx = this.messages.findIndex((m) => m.id === targetId);
    if (idx === -1) return;

    const current = this.messages[idx];
    this.messages[idx] = {
      ...current,
      content: textChunk ? current.content + textChunk : current.content,
      thinking: thinkingChunk ? current.thinking + thinkingChunk : current.thinking,
    };
  }

  flushBufferedDeltasImmediate(): void {
    this.cancelPendingFlush();
    this.commitBufferedDeltas();
  }

  // ── Run Execution & Event Handling ────────────────────────────────────────

  async sendTurn(prompt: string, attachments: AttachmentRef[] = []): Promise<void> {
    const cleanPrompt = prompt.trim();
    if (!cleanPrompt && attachments.length === 0) return;

    // Built-in Hub slash commands (Claude Code parity)
    if (attachments.length === 0 && cleanPrompt.startsWith('/')) {
      const [cmdRaw, ...restParts] = cleanPrompt.split(/\s+/);
      const cmd = cmdRaw.toLowerCase();
      const rest = restParts.join(' ').trim();
      if (cmd === '/stop') {
        await this.stopActiveRun();
        return;
      }
      if (cmd === '/new') {
        await this.createNewSession(rest);
        return;
      }
      if (cmd === '/handoff') {
        await this.triggerManualHandoff();
        return;
      }
      if (cmd === '/resume') {
        await this.triggerAutoResumeHandoff();
        return;
      }
    }

    if (!this.activeAgentId) {
      this.error = 'Select an agent before sending a message.';
      return;
    }
    if (this.isStreaming) {
      return;
    }

    if (!this.activeSession) {
      await this.createNewSession('');
    }
    if (!this.activeSession) return;

    const agentId = this.activeAgentId;
    const sessionId = this.activeSession.id;
    const turnSelectionSeq = this.selectionSeq;
    this.error = null;
    this.pendingApproval = null;
    this.activeRunStatus = 'starting';

    const nowSec = Math.floor(Date.now() / 1000);
    const userMsg: ChatMessage = {
      id: this.nextMessageId('user'),
      role: 'user',
      content: cleanPrompt,
      thinking: '',
      toolCalls: [],
      attachments: [...attachments],
      tokenCount: Math.max(1, Math.ceil(cleanPrompt.length / 4)),
      timestamp: nowSec,
      streaming: false,
    };

    const assistantId = this.nextMessageId('assistant');
    const assistantMsg: ChatMessage = {
      id: assistantId,
      role: 'assistant',
      content: '',
      thinking: '',
      toolCalls: [],
      attachments: [],
      tokenCount: 0,
      timestamp: nowSec,
      streaming: true,
    };

    this.messages = [...this.messages, userMsg, assistantMsg];

    try {
      const started = await this.client.startRun(agentId, sessionId, {
        prompt: cleanPrompt,
        attachments: attachments.length > 0 ? attachments : undefined,
        upload_ids: attachments.length > 0 ? attachments.map((a) => a.upload_id) : undefined,
      });

      if (turnSelectionSeq !== this.selectionSeq) {
        return;
      }

      await this.attachRunStream(started.run_id, assistantId);
    } catch (err) {
      if (turnSelectionSeq !== this.selectionSeq) {
        return;
      }
      this.flushBufferedDeltasImmediate();
      const errMsg = formatError(err);
      this.error = errMsg;
      this.activeRunStatus = 'error';
      this.activeRunId = null;
      this.finalizeAssistantMessage(assistantId, errMsg);
    }
  }

  async streamExistingRun(runId: string): Promise<void> {
    const assistantId = this.nextMessageId('assistant');
    const assistantMsg: ChatMessage = {
      id: assistantId,
      role: 'assistant',
      content: '',
      thinking: '',
      toolCalls: [],
      attachments: [],
      tokenCount: 0,
      timestamp: Math.floor(Date.now() / 1000),
      streaming: true,
    };
    this.messages = [...this.messages, assistantMsg];
    this.activeRunStatus = 'starting';
    await this.attachRunStream(runId, assistantId);
  }

  private async attachRunStream(runId: string, assistantId: string): Promise<void> {
    this.cancelLocalStream();
    const controller = new AbortController();
    this.runAbortController = controller;
    this.activeRunId = runId;
    this.streamingMessageId = assistantId;
    this.lastFlushAt = nowMs();
    this.activeRunStatus = 'streaming';

    let streamFailed = false;
    try {
      await this.client.streamRunEvents(
        runId,
        (ev) => {
          if (controller.signal.aborted || this.runAbortController !== controller) {
            return;
          }
          if (ev.event === 'run.failed') {
            streamFailed = true;
          }
          this.handleRunEvent(ev, assistantId);
        },
        { signal: controller.signal },
      );
      if (this.runAbortController === controller) {
        this.flushBufferedDeltasImmediate();
        this.finalizeAssistantMessage(assistantId);
        if (!streamFailed) {
          this.activeRunStatus = 'idle';
        }
      } else {
        this.finalizeAssistantMessage(assistantId);
      }
    } catch (err) {
      if (this.runAbortController !== controller) {
        // Stale/aborted stream superseded by a newer run or session switch; never clobber live state.
        this.finalizeAssistantMessage(assistantId);
        return;
      }
      this.flushBufferedDeltasImmediate();
      if (controller.signal.aborted) {
        this.finalizeAssistantMessage(assistantId);
        this.activeRunStatus = 'idle';
      } else {
        const errMsg = formatError(err);
        this.error = errMsg;
        this.finalizeAssistantMessage(assistantId, errMsg);
        this.activeRunStatus = 'error';
      }
    } finally {
      if (this.runAbortController === controller) {
        this.runAbortController = null;
      }
      if (this.activeRunId === runId && this.runAbortController === null) {
        this.activeRunId = null;
      }
      if (this.streamingMessageId === assistantId && this.runAbortController === null) {
        this.streamingMessageId = null;
      }
    }
  }

  private finalizeAssistantMessage(assistantId: string, errorText?: string): void {
    const idx = this.messages.findIndex((m) => m.id === assistantId);
    if (idx === -1) return;
    const msg = this.messages[idx];
    this.messages[idx] = {
      ...msg,
      streaming: false,
      error: errorText ?? msg.error,
    };
  }

  private handleRunEvent(ev: RunEvent, assistantId: string): void {
    const data = ev.data ?? {};

    switch (ev.event) {
      case 'run.started': {
        this.lastFlushAt = nowMs();
        this.activeRunStatus = 'streaming';
        break;
      }

      case 'text.delta': {
        const delta = extractDeltaText(data);
        if (delta) {
          this._deltaEvents += 1;
          this.pendingTextDelta += delta;
          this.scheduleDeltaFlush();
        }
        break;
      }

      case 'thinking.delta': {
        const delta = extractDeltaText(data);
        if (delta) {
          this._deltaEvents += 1;
          this.pendingThinkingDelta += delta;
          this.scheduleDeltaFlush();
        }
        break;
      }

      case 'tool.started': {
        this.flushBufferedDeltasImmediate();
        const name = extractToolName(data);
        const idx = this.messages.findIndex((m) => m.id === assistantId);
        if (idx !== -1) {
          const msg = this.messages[idx];
          const item: ToolCallItem = {
            id: `tool-${this.toolSeq++}`,
            name,
            args: data.args ?? {},
            status: 'running',
          };
          this.messages[idx] = {
            ...msg,
            toolCalls: [...msg.toolCalls, item],
          };
        }
        break;
      }

      case 'tool.completed': {
        this.flushBufferedDeltasImmediate();
        const name = extractToolName(data);
        const ok = data.ok !== false && !data.error;
        const idx = this.messages.findIndex((m) => m.id === assistantId);
        if (idx !== -1) {
          const msg = this.messages[idx];
          const calls = [...msg.toolCalls];
          let matchIdx = -1;
          for (let i = calls.length - 1; i >= 0; i--) {
            if (calls[i].name === name && calls[i].status === 'running') {
              matchIdx = i;
              break;
            }
          }
          const durationMs =
            typeof data.duration_ms === 'number' ? data.duration_ms : undefined;
          const errorStr = typeof data.error === 'string' ? data.error : undefined;

          if (matchIdx !== -1) {
            calls[matchIdx] = {
              ...calls[matchIdx],
              status: ok ? 'completed' : 'failed',
              result: data.result,
              error: errorStr,
              durationMs,
            };
          } else {
            calls.push({
              id: `tool-${this.toolSeq++}`,
              name,
              args: data.args ?? {},
              status: ok ? 'completed' : 'failed',
              result: data.result,
              error: errorStr,
              durationMs,
            });
          }
          this.messages[idx] = { ...msg, toolCalls: calls };
        }
        break;
      }

      case 'approval.requested': {
        this.flushBufferedDeltasImmediate();
        const requestId = String(data.request_id ?? data.id ?? '');
        const runId = String(data.run_id ?? this.activeRunId ?? '');
        const tool = extractToolName(data);
        this.pendingApproval = {
          run_id: runId,
          request_id: requestId,
          tool,
          args: data.args ?? data.command ?? {},
          requires_step_up: Boolean(data.requires_step_up),
          expires_at: typeof data.expires_at === 'number' ? data.expires_at : undefined,
          timeout_s: typeof data.timeout_s === 'number' ? data.timeout_s : undefined,
        };
        this.activeRunStatus = 'awaiting_approval';
        break;
      }

      case 'usage.updated': {
        const inputVal =
          typeof data.input_tokens === 'number'
            ? data.input_tokens
            : typeof data.prompt_tokens === 'number'
              ? data.prompt_tokens
              : this.tokenUsage.input_tokens;

        const nextUsage = buildTokenUsageView(
          {
            context_tokens:
              typeof data.context_tokens === 'number'
                ? data.context_tokens
                : this.tokenUsage.context_tokens,
            context_limit:
              typeof data.context_limit === 'number'
                ? data.context_limit
                : this.getContextLimit(),
            input_tokens: inputVal,
            output_tokens:
              typeof data.output_tokens === 'number'
                ? data.output_tokens
                : this.tokenUsage.output_tokens,
            cached_tokens:
              typeof data.cached_tokens === 'number'
                ? data.cached_tokens
                : this.tokenUsage.cached_tokens,
            reasoning_tokens:
              typeof data.reasoning_tokens === 'number'
                ? data.reasoning_tokens
                : this.tokenUsage.reasoning_tokens,
            estimated_cost_usd:
              typeof data.estimated_cost_usd === 'number'
                ? data.estimated_cost_usd
                : this.tokenUsage.estimated_cost_usd,
          },
          this.getContextLimit(),
        );
        this.tokenUsage = nextUsage;

        if (this.activeSession) {
          this.activeSession = {
            ...this.activeSession,
            usage: {
              context_tokens: nextUsage.context_tokens,
              context_limit: nextUsage.context_limit,
              input_tokens: nextUsage.input_tokens,
              output_tokens: nextUsage.output_tokens,
              cached_tokens: nextUsage.cached_tokens,
              reasoning_tokens: nextUsage.reasoning_tokens,
              estimated_cost_usd: nextUsage.estimated_cost_usd,
            },
          };
        }
        break;
      }

      case 'run.completed': {
        this.flushBufferedDeltasImmediate();
        this.pendingApproval = null;
        this.finalizeAssistantMessage(assistantId);
        this.activeRunStatus = 'idle';
        break;
      }

      case 'run.failed': {
        this.flushBufferedDeltasImmediate();
        this.pendingApproval = null;
        const errMsg = String(data.error ?? data.message ?? 'Run failed');
        this.error = errMsg;
        this.finalizeAssistantMessage(assistantId, errMsg);
        this.activeRunStatus = 'error';
        break;
      }
    }
  }

  async respondApproval(choice: ApprovalChoice, totpCode?: string): Promise<void> {
    const approval = this.pendingApproval;
    if (!approval) return;
    this.error = null;

    try {
      if (approval.requires_step_up && choice !== 'deny' && totpCode && totpCode.trim()) {
        await this.client.stepUp(totpCode.trim());
      }
      await this.client.submitApproval(approval.run_id, approval.request_id, choice);
      this.pendingApproval = null;
      if (this.activeRunStatus === 'awaiting_approval') {
        this.activeRunStatus = 'streaming';
      }
    } catch (err) {
      this.error = formatError(err);
      throw err;
    }
  }

  async stopActiveRun(): Promise<void> {
    const runId = this.activeRunId;
    this.activeRunStatus = 'stopping';
    this.flushBufferedDeltasImmediate();

    if (this.runAbortController) {
      this.runAbortController.abort();
      this.runAbortController = null;
    }

    if (runId) {
      try {
        await this.client.stopRun(runId);
      } catch {
        // Ignore network errors when cancelling.
      }
    }

    if (this.streamingMessageId) {
      this.finalizeAssistantMessage(this.streamingMessageId);
      this.streamingMessageId = null;
    }
    this.pendingApproval = null;
    this.activeRunId = null;
    this.activeRunStatus = 'idle';
  }

  // ── Two Handoff Flows ─────────────────────────────────────────────────────

  /**
   * Button 1: Manual Handoff — synthesizes & opens HandoffDrawer while keeping activeSession unchanged.
   */
  async triggerManualHandoff(): Promise<HandoffRecord | null> {
    if (!this.activeAgentId || !this.activeSession) return null;
    this.creatingHandoff = true;
    this.error = null;

    try {
      const record = await this.client.createHandoff(this.activeAgentId, this.activeSession.id);
      this.handoffDrawerRecord = record;
      this.handoffHistory = [record, ...this.handoffHistory.filter((h) => h.id !== record.id)];
      return record;
    } catch (err) {
      this.error = formatError(err);
      return null;
    } finally {
      this.creatingHandoff = false;
    }
  }

  async saveHandoffEdits(handoffId: string, markdown: string): Promise<HandoffRecord | null> {
    this.error = null;
    try {
      const updated = await this.client.updateHandoff(handoffId, markdown);
      if (this.handoffDrawerRecord?.id === handoffId) {
        this.handoffDrawerRecord = updated;
      }
      this.handoffHistory = this.handoffHistory.map((h) => (h.id === handoffId ? updated : h));
      return updated;
    } catch (err) {
      this.error = formatError(err);
      return null;
    }
  }

  openHandoffRecord(record: HandoffRecord): void {
    this.handoffDrawerRecord = record;
  }

  closeHandoffDrawer(): void {
    this.handoffDrawerRecord = null;
  }

  /**
   * Button 2: Atomic 4-Phase Handoff & Auto-Resume.
   */
  async triggerAutoResumeHandoff(): Promise<HandoffPhaseEvent | null> {
    if (!this.activeAgentId || !this.activeSession) return null;
    if (this.handoffProgress?.active) return null;

    const agentId = this.activeAgentId;
    const sourceSessionId = this.activeSession.id;
    const contextLimit = this.getContextLimit();

    this.error = null;
    this.creatingHandoff = true;
    this.handoffProgress = {
      active: true,
      phase: 1,
      total_phases: 4,
      label: 'Synthesizing 5-section handoff brief',
      status: 'running',
      source_session_id: sourceSessionId,
    };

    const controller = new AbortController();
    this.handoffAbortController = controller;

    try {
      const finalEvent = await this.client.autoResumeHandoff(
        agentId,
        sourceSessionId,
        (ev) => {
          const total = ev.total_phases ?? 4;
          const phase = ev.phase ?? this.handoffProgress?.phase ?? 1;
          if (ev.event === 'handoff.failed') {
            this.handoffProgress = {
              active: false,
              phase,
              total_phases: total,
              label: ev.label ?? 'Handoff failed',
              status: 'failed',
              handoff_id: ev.handoff_id ?? this.handoffProgress?.handoff_id,
              source_session_id: sourceSessionId,
              error: ev.error ?? 'Auto-resume handoff failed',
            };
          } else if (ev.event === 'handoff.completed') {
            this.handoffProgress = {
              active: false,
              phase: total,
              total_phases: total,
              label: ev.label ?? 'Fresh session seeded and ready',
              status: 'completed',
              handoff_id: ev.handoff_id ?? this.handoffProgress?.handoff_id,
              source_session_id: sourceSessionId,
              new_session_id: ev.new_session_id,
              seed_run_id: ev.seed_run_id,
            };
          } else {
            this.handoffProgress = {
              active: true,
              phase,
              total_phases: total,
              label: ev.label ?? `Running phase ${phase} of ${total}`,
              status: 'running',
              handoff_id: ev.handoff_id ?? this.handoffProgress?.handoff_id,
              source_session_id: sourceSessionId,
              new_session_id: ev.new_session_id ?? this.handoffProgress?.new_session_id,
            };
          }
        },
        controller.signal,
      );

      if (!finalEvent || finalEvent.event === 'handoff.failed') {
        const msg = finalEvent?.error ?? 'Auto-resume handoff did not complete.';
        this.error = msg;
        if (this.handoffProgress) {
          this.handoffProgress = {
            ...this.handoffProgress,
            active: false,
            status: 'failed',
            error: msg,
          };
        }
        return finalEvent;
      }

      const newSessionId = finalEvent.new_session_id;
      const parentId = finalEvent.parent_session_id ?? sourceSessionId;

      if (newSessionId) {
        this.selectionSeq += 1;
        const refreshed = await this.client.listSessions(agentId, {
          includeArchived: this.includeArchivedSessions,
        });

        let nextSession = refreshed.find((s) => s.id === newSessionId) ?? null;
        if (nextSession) {
          if (!nextSession.parent_session_id) {
            nextSession = { ...nextSession, parent_session_id: parentId };
          }
        } else {
          nextSession = {
            id: newSessionId,
            agent_id: agentId,
            title: `Resumed from ${sourceSessionId}`,
            parent_session_id: parentId,
            updated_at: Math.floor(Date.now() / 1000),
            message_count: 0,
            archived: false,
            usage: {
              context_tokens: 0,
              context_limit: contextLimit,
              input_tokens: 0,
              output_tokens: 0,
              cached_tokens: 0,
              reasoning_tokens: 0,
              estimated_cost_usd: 0,
            },
          };
        }

        this.sessions = [nextSession, ...refreshed.filter((s) => s.id !== newSessionId)];
        this.activeSession = nextSession;
        this.messages = [];
        this.pendingApproval = null;
        // Reset token gauge cleanly for the fresh session
        this.tokenUsage = buildTokenUsageView(
          {
            context_tokens: 0,
            context_limit: contextLimit,
            input_tokens: 0,
            output_tokens: 0,
            cached_tokens: 0,
            reasoning_tokens: 0,
            estimated_cost_usd: 0,
          },
          contextLimit,
        );

        void this.refreshHandoffs(agentId);

        // Stream the Turn-1 readiness confirmation from the seed run
        if (finalEvent.seed_run_id) {
          await this.streamExistingRun(finalEvent.seed_run_id);
          // Sync post-seed session usage & message count from backend
          try {
            const detail = await this.client.getSessionDetail(agentId, newSessionId);
            if (this.activeAgentId === agentId && this.activeSession?.id === newSessionId) {
              if (detail.usage.context_tokens > this.tokenUsage.context_tokens) {
                this.tokenUsage = buildTokenUsageView(detail.usage, this.getContextLimit());
              }
              this.activeSession = {
                ...this.activeSession,
                message_count: Math.max(
                  this.activeSession.message_count,
                  detail.session?.message_count ?? detail.transcript.length,
                ),
                usage:
                  detail.usage.context_tokens > this.tokenUsage.context_tokens
                    ? detail.usage
                    : this.activeSession.usage,
              };
              this.sessions = this.sessions.map((s) =>
                s.id === newSessionId && this.activeSession ? { ...this.activeSession } : s,
              );
            }
          } catch {
            // Keep streamed UI state if post-seed detail refresh fails transiently
          }
        }
      }

      return finalEvent;
    } catch (err) {
      const msg = formatError(err);
      this.error = msg;
      this.handoffProgress = {
        active: false,
        phase: this.handoffProgress?.phase ?? 1,
        total_phases: 4,
        label: 'Handoff failed',
        status: 'failed',
        source_session_id: sourceSessionId,
        error: msg,
      };
      return null;
    } finally {
      this.creatingHandoff = false;
      if (this.handoffAbortController === controller) {
        this.handoffAbortController = null;
      }
    }
  }

  async syncActiveSession(silent = false): Promise<void> {
    if (!this.activeAgentId || !this.activeSession) return;
    if (this.isStreaming || this.loadingSession || this.creatingHandoff) return;
    if (this.syncingSession) return;

    const agentId = this.activeAgentId;
    const sessionId = this.activeSession.id;
    const seq = this.selectionSeq;

    if (!silent) {
      this.syncingSession = true;
    }
    try {
      const detail = await this.client.getSessionDetail(agentId, sessionId);
      if (seq !== this.selectionSeq || this.activeAgentId !== agentId || this.activeSession?.id !== sessionId) {
        return;
      }
      const nextMessages = this.transcriptToMessages(detail.transcript);
      const prevLast = this.messages[this.messages.length - 1];
      const nextLast = nextMessages[nextMessages.length - 1];
      const transcriptChanged =
        nextMessages.length !== this.messages.length ||
        (nextLast && (!prevLast || prevLast.content !== nextLast.content || prevLast.role !== nextLast.role));
      if (transcriptChanged) {
        this.messages = nextMessages;
      }
      this.tokenUsage = buildTokenUsageView(detail.usage, this.getContextLimit());
      if (detail.session) {
        this.activeSession = detail.session;
        this.sessions = this.sessions.map((s) => (s.id === sessionId ? detail.session! : s));
      }
    } catch {
      // Silent background sync must not disrupt active workspace
    } finally {
      if (!silent) {
        this.syncingSession = false;
      }
    }
  }

  dismissHandoffProgress(): void {
    if (!this.handoffProgress?.active) {
      this.handoffProgress = null;
    }
  }

  private cancelLocalStream(): void {
    this.cancelPendingFlush();
    this.pendingTextDelta = '';
    this.pendingThinkingDelta = '';
    if (this.runAbortController) {
      this.runAbortController.abort();
      this.runAbortController = null;
    }
    this.streamingMessageId = null;
    this.activeRunId = null;
    this.activeRunStatus = 'idle';
  }

  destroy(): void {
    this.cancelLocalStream();
    if (this.handoffAbortController) {
      this.handoffAbortController.abort();
      this.handoffAbortController = null;
    }
  }
}

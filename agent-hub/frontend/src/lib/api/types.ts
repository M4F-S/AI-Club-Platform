export type AuthMode = 'cookie' | 'bearer';
export type ClientType = 'web' | 'native';
export type RuntimeType = 'hermes' | 'c99' | 'ops_copilot';
export type ApprovalChoice = 'once' | 'session' | 'always' | 'deny';
export type HandoffMode = 'manual' | 'auto_resume';
export type CronLayer = 'hermes' | 'c99' | 'systemd' | 'host_cron';
export type CronAction = 'pause' | 'resume' | 'run';
export type InboxSeverity = 'info' | 'warning' | 'critical';

export type RunEventType =
  | 'run.started'
  | 'text.delta'
  | 'thinking.delta'
  | 'tool.started'
  | 'tool.completed'
  | 'approval.requested'
  | 'usage.updated'
  | 'run.completed'
  | 'run.failed';

export class HubApiError extends Error {
  readonly status: number;
  readonly detail: string;
  readonly retryAfter?: number;

  constructor(status: number, detail: string, retryAfter?: number) {
    super(`Hub API error (${status}): ${detail}`);
    this.name = 'HubApiError';
    this.status = status;
    this.detail = detail;
    this.retryAfter = retryAfter;
  }
}

export interface LoginRequest {
  username: string;
  password: string;
  totp_code?: string;
  client_type?: ClientType;
  device_name?: string;
  remember_device?: boolean;
}

export interface LoginResponse {
  authenticated: boolean;
  auth_mode: AuthMode;
  session_id: string;
  user_id: number;
  username: string;
  csrf_token?: string;
  access_token?: string;
  token_type?: string;
  expires_at: number;
}

export interface MeResponse {
  user_id: number;
  username: string;
  auth_mode: AuthMode;
  session_id: string;
  csrf_token: string | null;
  last_mfa_at: number;
  step_up_valid: boolean;
}

export interface StepUpResponse {
  ok: boolean;
  last_mfa_at: number;
  expires_in: number;
}

export interface DeviceSession {
  session_id: string;
  auth_mode: AuthMode;
  device_name: string;
  ip_address: string;
  last_seen_at: number;
  expires_at: number;
  created_at: number;
  is_current: boolean;
}

export interface DevicesResponse {
  devices: DeviceSession[];
}

export interface PasskeyOptionsResponse {
  challenge_id: string;
  options: Record<string, unknown>;
}

export interface PasskeyVerifyResponse {
  ok: boolean;
  credential_id: string;
}

export interface TokenUsage {
  context_tokens: number;
  context_limit: number;
  input_tokens: number;
  output_tokens: number;
  cached_tokens: number;
  reasoning_tokens: number;
  estimated_cost_usd: number;
}

export interface AgentInfo {
  id: string;
  name: string;
  role: string;
  runtime_type: RuntimeType;
  context_limit: number;
  online: boolean;
  pid: number | null;
  model: string;
  version: string;
  active_session_id: string | null;
  detail: string;
}

export interface SessionSummary {
  id: string;
  agent_id: string;
  title: string;
  parent_session_id: string | null;
  updated_at: number;
  message_count: number;
  archived: boolean;
  source?: string;
  is_telegram_active?: boolean;
  usage: TokenUsage;
}

export interface TranscriptTurn {
  role: string;
  content: string;
  tool_name: string | null;
  token_count: number;
  timestamp: number;
}

export interface SessionDetail {
  agent_id: string;
  session_id: string;
  session: SessionSummary | null;
  usage: TokenUsage;
  transcript: TranscriptTurn[];
}

export interface AttachmentRef {
  upload_id: string;
  kind: string;
  filename: string;
  mime_type: string;
  agent_visible_path: string;
  transcript: string;
  extracted_text: string;
  image_data_urls: string[];
  thumbnail_url: string;
}

export interface StartRunRequest {
  prompt?: string;
  attachments?: AttachmentRef[];
  upload_ids?: string[];
}

export interface StartRunResponse {
  run_id: string;
  agent_id: string;
  session_id: string;
  status: string;
}

export interface RunStatus {
  run_id: string;
  agent_id: string;
  session_id: string;
  status: string;
  last_seq: number;
  started_at?: number;
  completed_at?: number | null;
  error?: string | null;
}

export interface RunEvent {
  seq?: number;
  event: RunEventType | string;
  data: Record<string, unknown>;
}

export interface ApprovalDecisionResponse {
  ok: boolean;
  run_id: string;
  request_id: string;
  choice: ApprovalChoice;
}

export interface StopRunResponse {
  ok: boolean;
  run_id: string;
  status: string;
}

export interface InitUploadResponse {
  upload_id: string;
  chunk_size: number;
  offset: number;
  agent_id: string;
  safe_name: string;
  agent_visible_path: string;
}

export interface UploadChunkResponse {
  upload_id: string;
  offset: number;
}

export interface UploadProgress {
  uploadId: string;
  loaded: number;
  total: number;
  percent: number;
  chunkIndex: number;
}

export interface UploadChunkedOptions {
  mimeType?: string;
  sha256?: string;
  chunkSize?: number;
  maxChunkRetries?: number;
  signal?: AbortSignal;
  onProgress?: (progress: UploadProgress) => void;
}

export interface VoiceTranscribeResponse {
  transcript: string;
  duration_seconds?: number;
  model?: string;
  upload_id?: string;
  attachment?: AttachmentRef;
}

export interface HandoffRecord {
  id: string;
  handoff_id: string;
  agent_id: string;
  source_session_id: string;
  target_session_id: string;
  mode: HandoffMode | string;
  file_path: string;
  sha256: string;
  markdown: string;
  created_at: number;
}

export interface HandoffPhaseEvent {
  event: 'handoff.phase' | 'handoff.completed' | 'handoff.failed' | string;
  phase?: number;
  total_phases?: number;
  label?: string;
  status?: string;
  handoff_id?: string;
  agent_id?: string;
  source_session_id?: string;
  new_session_id?: string;
  parent_session_id?: string;
  seed_run_id?: string;
  file_path?: string;
  sha256?: string;
  error?: string;
  status_code?: number;
}

export interface UnitHealth {
  name: string;
  kind: 'systemd' | 'docker' | string;
  active_state: string;
  sub_state: string;
  pid: number;
  memory_bytes: number;
  cpu_pct: number;
  healthy: boolean;
  detail: string;
}

export interface VpsMetricsSnapshot {
  recorded_at: number;
  cpu_pct: number;
  load1: number;
  load5: number;
  load15: number;
  mem_used_bytes: number;
  mem_total_bytes: number;
  swap_used_bytes: number;
  swap_total_bytes: number;
  disk_used_bytes: number;
  disk_free_bytes: number;
  disk_pct: number;
  agents_up: number;
  containers_up: number;
  units: UnitHealth[];
}

export interface VpsMetricsHistoryPoint {
  recorded_at: number;
  cpu_pct: number;
  load1: number;
  load5: number;
  load15: number;
  mem_used_bytes: number;
  mem_total_bytes: number;
  swap_used_bytes: number;
  swap_total_bytes: number;
  disk_used_bytes: number;
  disk_free_bytes: number;
  disk_pct: number;
  agents_up: number;
  containers_up: number;
}

export interface VpsMetricsHistoryResponse {
  hours: number;
  points: VpsMetricsHistoryPoint[];
}

export interface AgentRestartResponse {
  agent_id: string;
  target?: string;
  runtime?: string;
  restarted: boolean;
  detail?: string;
}

export interface CronJob {
  id: string;
  layer: CronLayer;
  owner: string;
  name: string;
  schedule_expr: string;
  human_schedule: string;
  command_or_prompt: string;
  enabled: boolean;
  last_run_at: number | null;
  next_run_at: number | null;
  last_status: string;
  last_output_preview: string;
  controllable: boolean;
  raw_job_id: string;
}

export interface CronCounts {
  total: number;
  hermes: number;
  c99: number;
  systemd: number;
  host_cron: number;
}

export interface CronListResponse {
  jobs: CronJob[];
  counts: CronCounts;
}

export interface CronJobOutput {
  job_uid?: string;
  id?: string;
  job_id?: string;
  layer?: CronLayer;
  owner?: string;
  content?: string;
  output?: string;
  files?: string[];
  executions?: Array<Record<string, unknown>>;
}

export interface InboxItem {
  id: number;
  source_dedup_key: string;
  source_layer: string;
  owner: string;
  severity: InboxSeverity;
  title: string;
  body: string;
  link_url: string;
  is_read: boolean;
  pushed_at: number | null;
  created_at: number;
}

export interface InboxListResponse {
  items: InboxItem[];
  unread_count: number;
}

export interface VapidPublicKeyResponse {
  public_key: string;
  configured: boolean;
}

export interface PushSubscribeRequest {
  endpoint: string;
  keys?: {
    p256dh: string;
    auth: string;
  };
  p256dh?: string;
  auth?: string;
}

export interface PushSubscriptionResponse {
  id?: number;
  endpoint: string;
  created_at?: number;
}

export interface HubEvent {
  id: number;
  ts: number;
  topic: string;
  agent_id: string;
  session_id: string;
  run_id: string;
  kind: string;
  payload: Record<string, unknown>;
}

export interface ActiveRunSummary {
  run_id: string;
  agent_id: string;
  session_id: string;
  status: string;
  prompt_preview: string;
  current_tool: string;
  started_at: number;
  pending_approval_count: number;
}

export interface MissionPendingApproval {
  run_id: string;
  agent_id: string;
  session_id: string;
  request_id: string;
  tool: string;
  args: unknown;
  requires_step_up: boolean;
  created_at: number;
}

export interface AgentSpendEntry {
  agent_id: string;
  name: string;
  input_tokens: number;
  output_tokens: number;
  estimated_cost_usd: number;
}

export interface MissionAgentCard extends AgentInfo {
  context_tokens?: number;
  active_run?: ActiveRunSummary | null;
  estimated_cost_usd?: number;
}

export interface MissionOverviewResponse {
  agents: MissionAgentCard[];
  active_runs: ActiveRunSummary[];
  pending_approvals: MissionPendingApproval[];
  recent_events: HubEvent[];
  spend: {
    total_cost_usd: number;
    total_input_tokens: number;
    total_output_tokens: number;
    by_agent: AgentSpendEntry[];
  };
}

export interface SearchResultItem {
  kind: 'message' | 'handoff' | 'inbox';
  agent_id: string;
  session_id: string;
  role: string;
  source: string;
  title: string;
  snippet: string;
  timestamp: number;
  handoff_id?: string;
  inbox_id?: number;
  severity?: InboxSeverity;
  link_url?: string;
}

export interface SearchResponse {
  query: string;
  results: SearchResultItem[];
  count: number;
}

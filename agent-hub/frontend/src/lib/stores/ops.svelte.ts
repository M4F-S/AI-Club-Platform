import type { HubClient } from '../api/client';
import {
  HubApiError,
  type CronAction,
  type CronCounts,
  type CronJob,
  type CronJobOutput,
  type CronLayer,
  type InboxItem,
  type InboxSeverity,
  type VpsMetricsHistoryPoint,
  type VpsMetricsSnapshot,
} from '../api/types';

export type GaugeTier = 'green' | 'amber' | 'red';
export type CronLayerFilter = 'all' | CronLayer;
export type NavTab = 'mission' | 'chats' | 'inbox' | 'vps' | 'crons' | 'settings';

export const ALLOWLISTED_RESTART_AGENTS = [
  'toy',
  'old',
  'coin',
  'candy',
  'pencil',
  'belya',
  'almaz',
] as const;

export type RestartableAgentId = (typeof ALLOWLISTED_RESTART_AGENTS)[number];

const RESTART_AGENT_MAP: Record<string, RestartableAgentId> = {
  toy: 'toy',
  'hermes-agent': 'toy',
  'hermes-toy': 'toy',
  old: 'old',
  'hermes-assistant': 'old',
  'hermes-old': 'old',
  coin: 'coin',
  'hermes-trader': 'coin',
  'hermes-coin': 'coin',
  candy: 'candy',
  'hermes-marketing': 'candy',
  'hermes-candy': 'candy',
  pencil: 'pencil',
  'hermes-pentest': 'pencil',
  'hermes-pencil': 'pencil',
  belya: 'belya',
  'belya.service': 'belya',
  almaz: 'almaz',
  'almaz.service': 'almaz',
};

export interface OpsActionResult {
  ok: boolean;
  stepUpRequired?: boolean;
  detail?: string;
}

export interface SparklinePaths {
  line: string;
  area: string;
}

export function computeGaugeTier(
  pct: number,
  warnThreshold = 70,
  critThreshold = 85,
): GaugeTier {
  const safe = Number.isFinite(pct) ? pct : 0;
  if (safe >= critThreshold) return 'red';
  if (safe >= warnThreshold) return 'amber';
  return 'green';
}

export function resolveRestartableAgentId(unitName: string): RestartableAgentId | null {
  const normalized = unitName.trim().toLowerCase();
  return RESTART_AGENT_MAP[normalized] ?? null;
}

export function isStepUpRequiredError(err: unknown): boolean {
  if (!(err instanceof HubApiError)) return false;
  return err.status === 403 && /step[- ]?up|mfa/i.test(err.detail);
}

export function formatBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return '0 B';
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  let idx = 0;
  let val = bytes;
  while (val >= 1024 && idx < units.length - 1) {
    val /= 1024;
    idx += 1;
  }
  const decimals = idx >= 3 ? 1 : idx === 2 ? 0 : 0;
  return `${val.toFixed(decimals)} ${units[idx]}`;
}

export function formatTimestamp(ts: number | null | undefined): string {
  if (!ts || !Number.isFinite(ts)) return '—';
  const ms = ts > 1e12 ? ts : ts * 1000;
  const date = new Date(ms);
  if (Number.isNaN(date.getTime())) return '—';
  return date.toLocaleString(undefined, {
    month: 'short',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
  });
}

export function formatRelativeTime(ts: number | null | undefined): string {
  if (!ts || !Number.isFinite(ts)) return '—';
  const sec = ts > 1e12 ? Math.floor(ts / 1000) : Math.floor(ts);
  const diff = sec - Math.floor(Date.now() / 1000);
  const abs = Math.abs(diff);
  if (abs < 60) return diff >= 0 ? `in ${abs}s` : `${abs}s ago`;
  if (abs < 3600) {
    const mins = Math.round(abs / 60);
    return diff >= 0 ? `in ${mins}m` : `${mins}m ago`;
  }
  if (abs < 86_400) {
    const hrs = Math.round(abs / 3600);
    return diff >= 0 ? `in ${hrs}h` : `${hrs}h ago`;
  }
  const days = Math.round(abs / 86_400);
  return diff >= 0 ? `in ${days}d` : `${days}d ago`;
}

export function buildSparklinePath(
  values: number[],
  width = 160,
  height = 38,
  minVal = 0,
  maxVal?: number,
): SparklinePaths {
  if (!values.length) {
    return { line: '', area: '' };
  }
  const clean = values.map((v) => (Number.isFinite(v) ? v : 0));
  const peak = maxVal ?? Math.max(minVal + 1, ...clean);
  const range = Math.max(0.001, peak - minVal);
  const padY = 3;
  const usableH = Math.max(1, height - padY * 2);

  const coords = clean.map((val, idx) => {
    const x =
      clean.length === 1 ? width / 2 : (idx / (clean.length - 1)) * width;
    const clamped = Math.max(minVal, Math.min(peak, val));
    const ratio = (clamped - minVal) / range;
    const y = padY + (1 - ratio) * usableH;
    return [Number(x.toFixed(1)), Number(y.toFixed(1))] as const;
  });

  const line = coords
    .map(([x, y], i) => `${i === 0 ? 'M' : 'L'}${x} ${y}`)
    .join(' ');
  const firstX = coords[0][0];
  const lastX = coords[coords.length - 1][0];
  const area = `${line} L${lastX} ${height} L${firstX} ${height} Z`;

  return { line, area };
}

export interface DeepLinkTarget {
  tab: NavTab;
  agentId?: string;
  sessionId?: string;
}

const VALID_NAV_TABS: ReadonlySet<string> = new Set([
  'mission',
  'chats',
  'inbox',
  'vps',
  'crons',
  'settings',
]);

function isNavTab(value: string): value is NavTab {
  return VALID_NAV_TABS.has(value);
}

function safeDecodeURIComponent(value: string): string | null {
  try {
    return decodeURIComponent(value);
  } catch {
    return null;
  }
}

export function resolveCronOutputText(output: CronJobOutput | null | undefined): string {
  if (!output) return '';
  return output.content ?? output.output ?? '';
}

export function formatCronExecutionTime(exec: Record<string, unknown>): string {
  const raw = exec.finished_at ?? exec.completed_at ?? exec.started_at ?? exec.ran_at;
  if (typeof raw === 'number') {
    return formatTimestamp(raw);
  }
  if (typeof raw === 'string') {
    const trimmed = raw.trim();
    if (!trimmed) return '—';
    const numeric = Number(trimmed);
    if (Number.isFinite(numeric)) {
      return formatTimestamp(numeric);
    }
    const parsedMs = Date.parse(trimmed);
    if (!Number.isNaN(parsedMs)) {
      return formatTimestamp(parsedMs);
    }
    return trimmed;
  }
  return '—';
}

export function resolveCronExecutionSummary(exec: Record<string, unknown>): string {
  const val = exec.summary ?? exec.output ?? exec.error ?? '';
  return typeof val === 'string' ? val : String(val ?? '');
}

export function getCronStateClass(
  job: Pick<CronJob, 'enabled' | 'last_status'>,
): 'healthy' | 'unhealthy' | 'paused' {
  if (!job.enabled) return 'paused';
  const status = (job.last_status || '').trim().toLowerCase();
  if (status === 'failed' || status === 'error' || status === 'timeout') {
    return 'unhealthy';
  }
  return 'healthy';
}

export function parseDeepLink(
  rawUrl: string,
  baseOrigin = 'https://hub.local',
): DeepLinkTarget | null {
  if (typeof rawUrl !== 'string') return null;
  const trimmed = rawUrl.trim();
  if (!trimmed || trimmed.includes('\\') || trimmed.startsWith('//')) {
    return null;
  }

  let candidate = trimmed;
  if (trimmed.startsWith('?')) {
    candidate = `/${trimmed}`;
  } else if (!trimmed.startsWith('/')) {
    return null;
  }

  let parsed: URL;
  try {
    parsed = new URL(candidate, baseOrigin);
  } catch {
    return null;
  }
  if (parsed.origin !== baseOrigin) {
    return null;
  }

  const rawTab = (parsed.searchParams.get('tab') ?? '').trim().toLowerCase();
  if (isNavTab(rawTab)) {
    const agentId = parsed.searchParams.get('agent')?.trim() || undefined;
    const sessionId = parsed.searchParams.get('session')?.trim() || undefined;
    const result: DeepLinkTarget = { tab: rawTab };
    if (agentId) result.agentId = agentId;
    if (sessionId) result.sessionId = sessionId;
    return result;
  }

  const pathname = parsed.pathname.replace(/\/+$/, '') || '/';
  if (
    pathname === '/vps' ||
    pathname.startsWith('/vps/') ||
    pathname === '/ops' ||
    pathname.startsWith('/ops/')
  ) {
    return { tab: 'vps' };
  }
  if (pathname === '/crons' || pathname.startsWith('/crons/')) {
    return { tab: 'crons' };
  }
  if (pathname === '/inbox' || pathname.startsWith('/inbox/')) {
    return { tab: 'inbox' };
  }
  if (pathname === '/settings' || pathname.startsWith('/settings/')) {
    return { tab: 'settings' };
  }
  const agentMatch = pathname.match(/^\/(?:agents|chat)\/([^/]+)(?:\/sessions\/([^/]+))?$/);
  if (agentMatch) {
    const decodedAgent = safeDecodeURIComponent(agentMatch[1]);
    if (!decodedAgent) return null;
    const target: DeepLinkTarget = {
      tab: 'chats',
      agentId: decodedAgent,
    };
    if (agentMatch[2]) {
      const decodedSession = safeDecodeURIComponent(agentMatch[2]);
      if (!decodedSession) return null;
      target.sessionId = decodedSession;
    }
    return target;
  }
  return null;
}

export function parseNavTabFromUrl(searchOrUrl: string): NavTab | null {
  return parseDeepLink(searchOrUrl)?.tab ?? null;
}

function formatOpsError(err: unknown): string {
  if (err instanceof HubApiError) {
    return err.detail || `Request failed (${err.status})`;
  }
  if (err instanceof Error) {
    return err.message;
  }
  return 'Unexpected operational error';
}

export class OpsStore {
  readonly client: HubClient;

  // ── VPS Telemetry ────────────────────────────────────────────────────────
  metrics = $state<VpsMetricsSnapshot | null>(null);
  history = $state<VpsMetricsHistoryPoint[]>([]);
  historyHours = $state<number>(24);
  loadingMetrics = $state<boolean>(false);
  restartingAgentId = $state<string | null>(null);
  vpsError = $state<string | null>(null);
  vpsNotice = $state<string | null>(null);

  memPct = $derived.by(() => {
    const m = this.metrics;
    if (!m || !m.mem_total_bytes) return 0;
    return Math.round((m.mem_used_bytes / m.mem_total_bytes) * 1000) / 10;
  });

  swapPct = $derived.by(() => {
    const m = this.metrics;
    if (!m || !m.swap_total_bytes) return 0;
    return Math.round((m.swap_used_bytes / m.swap_total_bytes) * 1000) / 10;
  });

  cpuTier = $derived(computeGaugeTier(this.metrics?.cpu_pct ?? 0, 70, 85));
  memTier = $derived(computeGaugeTier(this.memPct, 75, 90));
  swapTier = $derived(computeGaugeTier(this.swapPct, 50, 80));
  diskTier = $derived(computeGaugeTier(this.metrics?.disk_pct ?? 0, 75, 90));

  // ── 4-Layer Cron Center ──────────────────────────────────────────────────
  crons = $state<CronJob[]>([]);
  cronCounts = $state<CronCounts>({
    total: 0,
    hermes: 0,
    c99: 0,
    systemd: 0,
    host_cron: 0,
  });
  cronLayer = $state<CronLayerFilter>('all');
  cronOwner = $state<string>('all');
  cronSearch = $state<string>('');
  loadingCrons = $state<boolean>(false);
  controllingJobId = $state<string | null>(null);
  cronError = $state<string | null>(null);
  cronNotice = $state<string | null>(null);

  activeCronJob = $state<CronJob | null>(null);
  activeCronOutput = $state<CronJobOutput | null>(null);
  loadingCronOutput = $state<boolean>(false);

  cronOwners = $derived.by(() => {
    const owners = new Set<string>();
    for (const job of this.crons) {
      if (job.owner) owners.add(job.owner);
    }
    return Array.from(owners).sort((a, b) => a.localeCompare(b));
  });

  filteredCrons = $derived.by(() => {
    const query = this.cronSearch.trim().toLowerCase();
    return this.crons.filter((job) => {
      if (this.cronLayer !== 'all' && job.layer !== this.cronLayer) {
        return false;
      }
      if (this.cronOwner !== 'all' && job.owner !== this.cronOwner) {
        return false;
      }
      if (!query) return true;
      const haystack = [
        job.name,
        job.owner,
        job.layer,
        job.schedule_expr,
        job.human_schedule,
        job.command_or_prompt,
        job.last_output_preview,
        job.id,
      ]
        .join(' ')
        .toLowerCase();
      return haystack.includes(query);
    });
  });

  // ── Proactive Briefing Inbox ─────────────────────────────────────────────
  inboxItems = $state<InboxItem[]>([]);
  unreadCount = $state<number>(0);
  inboxSeverityFilter = $state<'all' | InboxSeverity>('all');
  inboxUnreadOnly = $state<boolean>(false);
  selectedInboxId = $state<number | null>(null);
  loadingInbox = $state<boolean>(false);
  markingReadId = $state<number | null>(null);
  inboxError = $state<string | null>(null);

  filteredInbox = $derived.by(() =>
    this.inboxItems.filter((item) => {
      if (this.inboxUnreadOnly && item.is_read) return false;
      if (this.inboxSeverityFilter !== 'all' && item.severity !== this.inboxSeverityFilter) {
        return false;
      }
      return true;
    }),
  );

  selectedInboxItem = $derived.by(() => {
    if (this.selectedInboxId !== null) {
      const found = this.inboxItems.find((item) => item.id === this.selectedInboxId);
      if (found) return found;
    }
    return this.filteredInbox[0] ?? null;
  });

  // ── Web Push / VAPID ─────────────────────────────────────────────────────
  vapidConfigured = $state<boolean>(false);
  vapidPublicKey = $state<string>('');
  pushSubscribed = $state<boolean>(false);
  pushEndpoint = $state<string | null>(null);
  pushLoading = $state<boolean>(false);
  pushMessage = $state<string | null>(null);

  private pollTimer: ReturnType<typeof setInterval> | null = null;
  private metricsInFlightCount = 0;
  private inboxInFlightCount = 0;

  constructor(client: HubClient) {
    this.client = client;
  }

  async loadVpsMetrics(
    hours = this.historyHours,
    options?: { silent?: boolean },
  ): Promise<void> {
    const silent = Boolean(options?.silent);
    if (silent && this.metricsInFlightCount > 0) {
      return;
    }
    this.metricsInFlightCount += 1;
    if (!silent) {
      this.loadingMetrics = true;
      this.vpsError = null;
    }
    this.historyHours = hours;
    try {
      const [snapshot, hist] = await Promise.all([
        this.client.getVpsMetrics(),
        this.client.getVpsMetricsHistory(hours),
      ]);
      this.metrics = snapshot;
      this.history = hist.points;
      this.vpsError = null;
    } catch (err) {
      if (!silent || !this.metrics) {
        this.vpsError = formatOpsError(err);
      }
    } finally {
      this.metricsInFlightCount = Math.max(0, this.metricsInFlightCount - 1);
      if (!silent) {
        this.loadingMetrics = false;
      }
    }
  }

  async restartAgent(agentId: string): Promise<OpsActionResult> {
    const allowed = ALLOWLISTED_RESTART_AGENTS.includes(agentId as RestartableAgentId);
    if (!allowed) {
      const detail = `Agent "${agentId}" is not in the allowlisted restart targets.`;
      this.vpsError = detail;
      return { ok: false, detail };
    }

    this.restartingAgentId = agentId;
    this.vpsError = null;
    this.vpsNotice = null;
    try {
      const res = await this.client.restartAgent(agentId);
      this.vpsNotice = res.detail
        ? `Restarted ${agentId}: ${res.detail}`
        : `Restarted ${agentId} successfully.`;
      await this.loadVpsMetrics(this.historyHours);
      return { ok: true, detail: this.vpsNotice };
    } catch (err) {
      if (isStepUpRequiredError(err)) {
        return {
          ok: false,
          stepUpRequired: true,
          detail: 'Step-up MFA verification required to restart agents.',
        };
      }
      const detail = formatOpsError(err);
      this.vpsError = detail;
      return { ok: false, detail };
    } finally {
      this.restartingAgentId = null;
    }
  }

  async loadCrons(): Promise<void> {
    this.loadingCrons = true;
    this.cronError = null;
    try {
      const res = await this.client.getCrons();
      this.crons = res.jobs;
      this.cronCounts = res.counts;
    } catch (err) {
      this.cronError = formatOpsError(err);
    } finally {
      this.loadingCrons = false;
    }
  }

  setCronLayer(layer: CronLayerFilter): void {
    this.cronLayer = layer;
  }

  setCronOwner(owner: string): void {
    this.cronOwner = owner;
  }

  setCronSearch(query: string): void {
    this.cronSearch = query;
  }

  async openCronOutput(job: CronJob): Promise<void> {
    this.activeCronJob = job;
    this.activeCronOutput = null;
    this.loadingCronOutput = true;
    this.cronError = null;
    try {
      this.activeCronOutput = await this.client.getCronOutput(job.id);
    } catch (err) {
      this.cronError = formatOpsError(err);
    } finally {
      this.loadingCronOutput = false;
    }
  }

  closeCronOutput(): void {
    this.activeCronJob = null;
    this.activeCronOutput = null;
    this.loadingCronOutput = false;
  }

  async controlHermesJob(job: CronJob, action: CronAction): Promise<OpsActionResult> {
    if (!job.controllable || job.layer !== 'hermes') {
      const detail = 'Only Hermes cron jobs support remote pause/resume/run controls.';
      this.cronError = detail;
      return { ok: false, detail };
    }

    this.controllingJobId = job.id;
    this.cronError = null;
    this.cronNotice = null;
    try {
      await this.client.controlHermesCron(job.owner, job.raw_job_id, action);
      const nowSec = Math.floor(Date.now() / 1000);
      this.crons = this.crons.map((entry) => {
        if (entry.id !== job.id) return entry;
        if (action === 'pause') {
          return { ...entry, enabled: false, last_status: 'paused' };
        }
        if (action === 'resume') {
          return { ...entry, enabled: true, last_status: 'ok' };
        }
        return { ...entry, last_run_at: nowSec, last_status: 'triggered' };
      });
      const verb =
        action === 'pause' ? 'Paused' : action === 'resume' ? 'Resumed' : 'Triggered';
      this.cronNotice = `${verb} "${job.name}" (${job.owner}).`;
      return { ok: true, detail: this.cronNotice };
    } catch (err) {
      if (isStepUpRequiredError(err)) {
        return {
          ok: false,
          stepUpRequired: true,
          detail: 'Step-up MFA verification required to control Hermes crons.',
        };
      }
      const detail = formatOpsError(err);
      this.cronError = detail;
      return { ok: false, detail };
    } finally {
      this.controllingJobId = null;
    }
  }

  async loadInbox(options?: { silent?: boolean }): Promise<void> {
    const silent = Boolean(options?.silent);
    if (silent && this.inboxInFlightCount > 0) {
      return;
    }
    this.inboxInFlightCount += 1;
    if (!silent) {
      this.loadingInbox = true;
      this.inboxError = null;
    }
    try {
      const res = await this.client.getInbox({ limit: 100 });
      this.inboxItems = res.items;
      this.unreadCount = res.unread_count;
      this.inboxError = null;
      if (
        this.selectedInboxId === null &&
        res.items.length > 0
      ) {
        this.selectedInboxId = res.items[0].id;
      }
    } catch (err) {
      if (!silent || this.inboxItems.length === 0) {
        this.inboxError = formatOpsError(err);
      }
    } finally {
      this.inboxInFlightCount = Math.max(0, this.inboxInFlightCount - 1);
      if (!silent) {
        this.loadingInbox = false;
      }
    }
  }

  selectInboxItem(itemId: number): void {
    this.selectedInboxId = itemId;
  }

  async markRead(itemId: number): Promise<void> {
    const existing = this.inboxItems.find((item) => item.id === itemId);
    if (!existing || existing.is_read) {
      return;
    }
    this.markingReadId = itemId;
    this.inboxError = null;
    try {
      const updated = await this.client.markInboxRead(itemId);
      this.inboxItems = this.inboxItems.map((item) =>
        item.id === itemId ? { ...item, ...updated, is_read: true } : item,
      );
      this.unreadCount = Math.max(0, this.unreadCount - 1);
    } catch (err) {
      this.inboxError = formatOpsError(err);
    } finally {
      this.markingReadId = null;
    }
  }

  async loadPushConfig(): Promise<void> {
    try {
      const res = await this.client.getVapidPublicKey();
      this.vapidConfigured = res.configured && Boolean(res.public_key);
      this.vapidPublicKey = res.public_key || '';
    } catch {
      this.vapidConfigured = false;
      this.vapidPublicKey = '';
    }

    if (
      typeof navigator !== 'undefined' &&
      'serviceWorker' in navigator &&
      typeof PushManager !== 'undefined'
    ) {
      try {
        const reg = await navigator.serviceWorker.getRegistration('/sw.js');
        const sub = await reg?.pushManager?.getSubscription();
        if (sub) {
          this.pushSubscribed = true;
          this.pushEndpoint = sub.endpoint;
        }
      } catch {
        // Ignore service worker probe failures in restricted environments.
      }
    }
  }

  async enableWebPush(): Promise<boolean> {
    this.pushLoading = true;
    this.pushMessage = null;
    try {
      if (!this.vapidPublicKey) {
        await this.loadPushConfig();
      }
      if (this.client.isDemoMode()) {
        this.pushSubscribed = true;
        this.pushEndpoint = 'https://demo.push.local/subscription';
        this.pushMessage = 'Demo Mode: simulated Web Push subscription enabled.';
        return true;
      }
      if (
        typeof navigator !== 'undefined' &&
        'serviceWorker' in navigator
      ) {
        await navigator.serviceWorker.register('/sw.js', { scope: '/' });
      }
      const platform = this.client.getPlatform();
      const result = await platform.registerPush(this.vapidPublicKey);
      if (!result.subscribed || !result.endpoint) {
        this.pushMessage = result.reason || 'Push notifications could not be enabled.';
        return false;
      }
      await this.client.subscribePush({
        endpoint: result.endpoint,
        keys:
          result.p256dh && result.auth
            ? { p256dh: result.p256dh, auth: result.auth }
            : undefined,
        p256dh: result.p256dh,
        auth: result.auth,
      });
      this.pushSubscribed = true;
      this.pushEndpoint = result.endpoint;
      this.pushMessage = 'Web Push notifications enabled for this device.';
      return true;
    } catch (err) {
      this.pushMessage = formatOpsError(err);
      return false;
    } finally {
      this.pushLoading = false;
    }
  }

  async disableWebPush(): Promise<void> {
    this.pushLoading = true;
    this.pushMessage = null;
    try {
      if (
        typeof navigator !== 'undefined' &&
        'serviceWorker' in navigator
      ) {
        const reg = await navigator.serviceWorker.getRegistration('/sw.js');
        const sub = await reg?.pushManager?.getSubscription();
        if (sub) {
          await sub.unsubscribe();
        }
      }
      this.pushSubscribed = false;
      this.pushEndpoint = null;
      this.pushMessage = 'Web Push notifications disabled on this browser.';
    } catch (err) {
      this.pushMessage = formatOpsError(err);
    } finally {
      this.pushLoading = false;
    }
  }

  startPolling(intervalMs = 15_000): void {
    this.stopPolling();
    this.pollTimer = setInterval(() => {
      void this.loadVpsMetrics(this.historyHours, { silent: true });
      void this.loadInbox({ silent: true });
    }, intervalMs);
  }

  stopPolling(): void {
    if (this.pollTimer !== null) {
      clearInterval(this.pollTimer);
      this.pollTimer = null;
    }
  }

  reset(): void {
    this.stopPolling();
    this.metrics = null;
    this.history = [];
    this.crons = [];
    this.cronCounts = { total: 0, hermes: 0, c99: 0, systemd: 0, host_cron: 0 };
    this.cronLayer = 'all';
    this.cronOwner = 'all';
    this.cronSearch = '';
    this.activeCronJob = null;
    this.activeCronOutput = null;
    this.inboxItems = [];
    this.unreadCount = 0;
    this.selectedInboxId = null;
    this.vpsError = null;
    this.vpsNotice = null;
    this.cronError = null;
    this.cronNotice = null;
    this.inboxError = null;
  }
}

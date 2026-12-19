import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { HubClient } from '../api/client';
import {
  HubApiError,
  type CronJob,
  type CronListResponse,
  type InboxItem,
  type InboxListResponse,
  type VpsMetricsHistoryResponse,
  type VpsMetricsSnapshot,
} from '../api/types';
import {
  ALLOWLISTED_RESTART_AGENTS,
  OpsStore,
  buildSparklinePath,
  computeGaugeTier,
  formatCronExecutionTime,
  getCronStateClass,
  parseDeepLink,
  parseNavTabFromUrl,
  resolveCronExecutionSummary,
  resolveCronOutputText,
  resolveRestartableAgentId,
} from '../stores/ops.svelte';

function makeCronJobs(): CronJob[] {
  return [
    {
      id: 'hermes:toy:morning-briefing',
      layer: 'hermes',
      owner: 'toy',
      name: 'Morning Fleet Briefing',
      schedule_expr: '0 7 * * *',
      human_schedule: 'Every day at 07:00 UTC',
      command_or_prompt: 'Summarize overnight VPS telemetry and alerts.',
      enabled: true,
      last_run_at: 1_766_090_000,
      next_run_at: 1_766_176_400,
      last_status: 'ok',
      last_output_preview: 'All 8 agents nominal.',
      controllable: true,
      raw_job_id: 'morning-briefing',
    },
    {
      id: 'hermes:coin:market-pulse',
      layer: 'hermes',
      owner: 'coin',
      name: 'Market Pulse Digest',
      schedule_expr: '*/30 * * * *',
      human_schedule: 'Every 30 minutes',
      command_or_prompt: 'Check BTC/ETH funding spreads.',
      enabled: false,
      last_run_at: 1_766_094_000,
      next_run_at: null,
      last_status: 'paused',
      last_output_preview: 'Paused by operator.',
      controllable: true,
      raw_job_id: 'market-pulse',
    },
    {
      id: 'c99:belya:watchdog',
      layer: 'c99',
      owner: 'belya',
      name: 'Belya Health Watchdog',
      schedule_expr: '*/5 * * * *',
      human_schedule: 'Every 5 minutes',
      command_or_prompt: '/opt/belya/watchdog.sh',
      enabled: true,
      last_run_at: 1_766_094_900,
      next_run_at: 1_766_095_200,
      last_status: 'ok',
      last_output_preview: 'Daemon heartbeat 12ms.',
      controllable: false,
      raw_job_id: 'watchdog',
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
      last_run_at: 1_766_080_000,
      next_run_at: 1_766_166_400,
      last_status: 'ok',
      last_output_preview: 'TLS certs valid for 64 days.',
      controllable: false,
      raw_job_id: 'certbot-renew.timer',
    },
    {
      id: 'host_cron:root:backup-db',
      layer: 'host_cron',
      owner: 'root',
      name: 'Encrypted SQLite Backup',
      schedule_expr: '0 */6 * * *',
      human_schedule: 'Every 6 hours',
      command_or_prompt: '/usr/local/bin/backup-agent-hub.sh --verify',
      enabled: true,
      last_run_at: 1_766_091_000,
      next_run_at: 1_766_112_600,
      last_status: 'ok',
      last_output_preview: 'SHA-256 checksum verified.',
      controllable: false,
      raw_job_id: 'backup-db',
    },
  ];
}

function makeCronResponse(): CronListResponse {
  const jobs = makeCronJobs();
  return {
    jobs,
    counts: {
      total: jobs.length,
      hermes: 2,
      c99: 1,
      systemd: 1,
      host_cron: 1,
    },
  };
}

function makeInboxItems(): InboxItem[] {
  return [
    {
      id: 101,
      source_dedup_key: 'briefing:1',
      source_layer: 'hermes',
      owner: 'toy',
      severity: 'info',
      title: 'Morning Fleet Briefing',
      body: 'All systems nominal with **18.4%** CPU.',
      link_url: '/agents/toy',
      is_read: false,
      pushed_at: 1_766_094_000,
      created_at: 1_766_094_000,
    },
    {
      id: 102,
      source_dedup_key: 'alert:2',
      source_layer: 'ops',
      owner: 'coin',
      severity: 'warning',
      title: 'Disk approaching 80%',
      body: 'Root partition at **79.4%**.',
      link_url: '/vps',
      is_read: false,
      pushed_at: 1_766_095_000,
      created_at: 1_766_095_000,
    },
    {
      id: 103,
      source_dedup_key: 'info:3',
      source_layer: 'c99',
      owner: 'belya',
      severity: 'critical',
      title: 'Earlier Incident Resolved',
      body: 'Recovered automatically.',
      link_url: '',
      is_read: true,
      pushed_at: 1_766_080_000,
      created_at: 1_766_080_000,
    },
  ];
}

function makeSnapshot(overrides: Partial<VpsMetricsSnapshot> = {}): VpsMetricsSnapshot {
  return {
    recorded_at: 1_766_095_200,
    cpu_pct: 42.5,
    load1: 1.12,
    load5: 0.94,
    load15: 0.88,
    mem_used_bytes: 12_884_901_888, // 80% of 16 GiB -> amber
    mem_total_bytes: 16_106_127_360,
    swap_used_bytes: 2_147_483_648, // 50% of 4 GiB -> amber
    swap_total_bytes: 4_294_967_296,
    disk_used_bytes: 185_000_000_000,
    disk_free_bytes: 15_000_000_000,
    disk_pct: 92.5, // >= 90 -> red
    agents_up: 8,
    containers_up: 5,
    units: [],
    ...overrides,
  };
}

describe('OpsStore & Telemetry Helpers', () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('filters crons accurately by layer (all | hermes | c99 | systemd | host_cron), owner, and search query', async () => {
    const client = new HubClient({ demoMode: true });
    vi.spyOn(client, 'getCrons').mockResolvedValue(makeCronResponse());

    const store = new OpsStore(client);
    await store.loadCrons();

    expect(store.filteredCrons).toHaveLength(5);
    expect(store.cronOwners).toEqual(['belya', 'coin', 'root', 'systemd', 'toy']);

    store.setCronLayer('hermes');
    expect(store.filteredCrons.map((j) => j.id)).toEqual([
      'hermes:toy:morning-briefing',
      'hermes:coin:market-pulse',
    ]);

    store.setCronOwner('coin');
    expect(store.filteredCrons.map((j) => j.id)).toEqual(['hermes:coin:market-pulse']);

    store.setCronLayer('c99');
    store.setCronOwner('all');
    expect(store.filteredCrons.map((j) => j.id)).toEqual(['c99:belya:watchdog']);

    store.setCronLayer('systemd');
    expect(store.filteredCrons.map((j) => j.id)).toEqual(['systemd:certbot-renew.timer']);

    store.setCronLayer('host_cron');
    expect(store.filteredCrons.map((j) => j.id)).toEqual(['host_cron:root:backup-db']);

    // Search across all layers by command / output / name
    store.setCronLayer('all');
    store.setCronSearch('SHA-256');
    expect(store.filteredCrons.map((j) => j.id)).toEqual(['host_cron:root:backup-db']);

    store.setCronSearch('FUNDING');
    expect(store.filteredCrons.map((j) => j.id)).toEqual(['hermes:coin:market-pulse']);
  });

  it('updates Hermes cron state on pause, resume, and run and blocks non-controllable jobs', async () => {
    const client = new HubClient({ demoMode: true });
    vi.spyOn(client, 'getCrons').mockResolvedValue(makeCronResponse());
    const controlSpy = vi
      .spyOn(client, 'controlHermesCron')
      .mockResolvedValue({ ok: true });

    const store = new OpsStore(client);
    await store.loadCrons();

    const toyJob = store.crons.find((j) => j.id === 'hermes:toy:morning-briefing')!;
    const pauseRes = await store.controlHermesJob(toyJob, 'pause');
    expect(pauseRes.ok).toBe(true);
    expect(controlSpy).toHaveBeenCalledWith('toy', 'morning-briefing', 'pause');
    expect(store.crons.find((j) => j.id === toyJob.id)?.enabled).toBe(false);

    const resumeRes = await store.controlHermesJob(
      store.crons.find((j) => j.id === toyJob.id)!,
      'resume',
    );
    expect(resumeRes.ok).toBe(true);
    expect(store.crons.find((j) => j.id === toyJob.id)?.enabled).toBe(true);

    const beforeRunAt = store.crons.find((j) => j.id === toyJob.id)?.last_run_at ?? 0;
    const runRes = await store.controlHermesJob(
      store.crons.find((j) => j.id === toyJob.id)!,
      'run',
    );
    expect(runRes.ok).toBe(true);
    expect(controlSpy).toHaveBeenCalledWith('toy', 'morning-briefing', 'run');
    const updatedJob = store.crons.find((j) => j.id === toyJob.id)!;
    expect((updatedJob.last_run_at ?? 0) >= beforeRunAt).toBe(true);

    // Non-controllable systemd job must not call API
    const systemdJob = store.crons.find((j) => j.layer === 'systemd')!;
    const blockedRes = await store.controlHermesJob(systemdJob, 'pause');
    expect(blockedRes.ok).toBe(false);
    expect(controlSpy).toHaveBeenCalledTimes(3);
  });

  it('normalizes CronJobOutput content/output, execution timestamps/summaries, and failed state pills', async () => {
    const client = new HubClient({ demoMode: true });
    const demoOut = await client.getCronOutput('hermes:toy:nightly-health');
    expect(demoOut.content).toContain('Nightly Fleet Health Briefing');
    expect(demoOut.executions?.[0]?.finished_at).toBeTypeOf('number');

    expect(resolveCronOutputText({ content: 'from backend' })).toBe('from backend');
    expect(resolveCronOutputText({ output: 'legacy field' })).toBe('legacy field');
    expect(resolveCronOutputText(null)).toBe('');

    expect(formatCronExecutionTime({ finished_at: 1_766_095_200 })).not.toBe('—');
    expect(formatCronExecutionTime({ started_at: 1_766_095_100 })).not.toBe('—');
    expect(formatCronExecutionTime({ ran_at: 1_766_095_000 })).not.toBe('—');
    expect(formatCronExecutionTime({})).toBe('—');

    expect(resolveCronExecutionSummary({ summary: 'sum' })).toBe('sum');
    expect(resolveCronExecutionSummary({ output: 'out' })).toBe('out');
    expect(resolveCronExecutionSummary({ error: 'boom' })).toBe('boom');
    expect(resolveCronExecutionSummary({})).toBe('');

    expect(getCronStateClass({ enabled: true, last_status: 'ok' })).toBe('healthy');
    expect(getCronStateClass({ enabled: true, last_status: 'failed' })).toBe('unhealthy');
    expect(getCronStateClass({ enabled: true, last_status: 'error' })).toBe('unhealthy');
    expect(getCronStateClass({ enabled: true, last_status: 'timeout' })).toBe('unhealthy');
    expect(getCronStateClass({ enabled: false, last_status: 'failed' })).toBe('paused');
  });

  it('guards 15s silent polling against loading flicker and overlapping in-flight requests', async () => {
    const client = new HubClient({ demoMode: true });
    let resolveMetrics!: (v: VpsMetricsSnapshot) => void;
    const metricsSpy = vi.spyOn(client, 'getVpsMetrics').mockImplementation(
      () => new Promise<VpsMetricsSnapshot>((resolve) => { resolveMetrics = resolve; }),
    );
    vi.spyOn(client, 'getVpsMetricsHistory').mockResolvedValue({ hours: 24, points: [] });

    let resolveInbox!: (v: InboxListResponse) => void;
    const inboxSpy = vi.spyOn(client, 'getInbox').mockImplementation(
      () => new Promise<InboxListResponse>((resolve) => { resolveInbox = resolve; }),
    );

    const store = new OpsStore(client);
    const p1 = store.loadVpsMetrics(24, { silent: true });
    const p2 = store.loadVpsMetrics(24, { silent: true }); // skipped while in-flight
    expect(store.loadingMetrics).toBe(false);
    expect(metricsSpy).toHaveBeenCalledTimes(1);

    const i1 = store.loadInbox({ silent: true });
    const i2 = store.loadInbox({ silent: true }); // skipped while in-flight
    expect(store.loadingInbox).toBe(false);
    expect(inboxSpy).toHaveBeenCalledTimes(1);

    resolveMetrics(makeSnapshot());
    resolveInbox({ items: makeInboxItems(), unread_count: 2 });
    await Promise.all([p1, p2, i1, i2]);

    expect(store.metrics?.cpu_pct).toBe(42.5);
    expect(store.unreadCount).toBe(2);
    expect(store.loadingMetrics).toBe(false);
    expect(store.loadingInbox).toBe(false);
  });

  it('flags stepUpRequired when cron control or agent restart receives 403 step-up MFA error', async () => {
    const client = new HubClient({ demoMode: true });
    vi.spyOn(client, 'getCrons').mockResolvedValue(makeCronResponse());
    vi.spyOn(client, 'controlHermesCron').mockRejectedValue(
      new HubApiError(403, 'Step-up MFA verification required'),
    );
    vi.spyOn(client, 'restartAgent').mockRejectedValue(
      new HubApiError(403, 'Step-up MFA verification required'),
    );

    const store = new OpsStore(client);
    await store.loadCrons();

    const toyJob = store.crons.find((j) => j.id === 'hermes:toy:morning-briefing')!;
    const cronRes = await store.controlHermesJob(toyJob, 'pause');
    expect(cronRes.ok).toBe(false);
    expect(cronRes.stepUpRequired).toBe(true);

    const restartRes = await store.restartAgent('toy');
    expect(restartRes.ok).toBe(false);
    expect(restartRes.stepUpRequired).toBe(true);
  });

  it('computes VPS gauge tiers accurately and enforces the 7-agent restart allowlist', async () => {
    expect(computeGaugeTier(45, 70, 85)).toBe('green');
    expect(computeGaugeTier(70, 70, 85)).toBe('amber');
    expect(computeGaugeTier(84.9, 70, 85)).toBe('amber');
    expect(computeGaugeTier(85, 70, 85)).toBe('red');

    const client = new HubClient({ demoMode: true });
    vi.spyOn(client, 'getVpsMetrics').mockResolvedValue(makeSnapshot());
    vi.spyOn(client, 'getVpsMetricsHistory').mockResolvedValue({
      hours: 24,
      points: [],
    } satisfies VpsMetricsHistoryResponse);

    const store = new OpsStore(client);
    await store.loadVpsMetrics(24);

    expect(store.cpuTier).toBe('green'); // 42.5%
    expect(store.memPct).toBeCloseTo(80, 1);
    expect(store.memTier).toBe('amber'); // 80% (>= 75, < 90)
    expect(store.swapPct).toBeCloseTo(50, 1);
    expect(store.swapTier).toBe('amber'); // 50% (>= 50, < 80)
    expect(store.diskTier).toBe('red'); // 92.5% (>= 90)

    // Allowlist check
    expect(ALLOWLISTED_RESTART_AGENTS).toEqual([
      'toy',
      'old',
      'coin',
      'candy',
      'pencil',
      'belya',
      'almaz',
    ]);
    expect(resolveRestartableAgentId('hermes-agent')).toBe('toy');
    expect(resolveRestartableAgentId('hermes-toy')).toBe('toy');
    expect(resolveRestartableAgentId('hermes-assistant')).toBe('old');
    expect(resolveRestartableAgentId('hermes-trader')).toBe('coin');
    expect(resolveRestartableAgentId('hermes-marketing')).toBe('candy');
    expect(resolveRestartableAgentId('hermes-pentest')).toBe('pencil');
    expect(resolveRestartableAgentId('belya.service')).toBe('belya');
    expect(resolveRestartableAgentId('almaz.service')).toBe('almaz');
    expect(resolveRestartableAgentId('agent-hub.service')).toBeNull();
    expect(resolveRestartableAgentId('postgres')).toBeNull();

    const restartSpy = vi.spyOn(client, 'restartAgent');
    const invalidRes = await store.restartAgent('agent-hub');
    expect(invalidRes.ok).toBe(false);
    expect(restartSpy).not.toHaveBeenCalled();
  });

  it('decrements unread Inbox badge count on markRead() without double-decrementing already-read items', async () => {
    const client = new HubClient({ demoMode: true });
    const items = makeInboxItems();
    vi.spyOn(client, 'getInbox').mockResolvedValue({
      items,
      unread_count: 2,
    } satisfies InboxListResponse);
    vi.spyOn(client, 'markInboxRead').mockImplementation(async (id) => {
      const found = items.find((i) => i.id === id)!;
      return { ...found, is_read: true };
    });

    const store = new OpsStore(client);
    await store.loadInbox();

    expect(store.unreadCount).toBe(2);
    expect(store.inboxItems).toHaveLength(3);

    await store.markRead(101);
    expect(store.unreadCount).toBe(1);
    expect(store.inboxItems.find((i) => i.id === 101)?.is_read).toBe(true);

    // Calling markRead again on an already-read item must not decrement again
    await store.markRead(101);
    expect(store.unreadCount).toBe(1);

    await store.markRead(102);
    expect(store.unreadCount).toBe(0);
  });

  it('generates valid SVG sparkline paths and parses deep-link navigation tabs', () => {
    const empty = buildSparklinePath([]);
    expect(empty.line).toBe('');
    expect(empty.area).toBe('');

    const path = buildSparklinePath([10, 25, 60, 40], 160, 40, 0, 100);
    expect(path.line.startsWith('M')).toBe(true);
    expect(path.line).toContain('L');
    expect(path.area.endsWith('Z')).toBe(true);

    expect(parseNavTabFromUrl('?tab=inbox')).toBe('inbox');
    expect(parseNavTabFromUrl('?tab=vps')).toBe('vps');
    expect(parseNavTabFromUrl('?tab=crons')).toBe('crons');
    expect(parseNavTabFromUrl('?tab=settings')).toBe('settings');
    expect(parseNavTabFromUrl('?tab=chats')).toBe('chats');
    expect(parseNavTabFromUrl('?tab=invalid')).toBeNull();
    expect(parseNavTabFromUrl('')).toBeNull();
  });

  it('parses path-based and query deep links while rejecting backslash, malformed percent, and cross-origin URLs', () => {
    expect(parseDeepLink('/vps')).toEqual({ tab: 'vps' });
    expect(parseDeepLink('/ops')).toEqual({ tab: 'vps' });
    expect(parseDeepLink('/ops/metrics')).toEqual({ tab: 'vps' });
    expect(parseDeepLink('/crons')).toEqual({ tab: 'crons' });
    expect(parseDeepLink('/inbox')).toEqual({ tab: 'inbox' });
    expect(parseDeepLink('/settings')).toEqual({ tab: 'settings' });
    expect(parseDeepLink('/agents/toy')).toEqual({ tab: 'chats', agentId: 'toy' });
    expect(parseDeepLink('/chat/belya')).toEqual({ tab: 'chats', agentId: 'belya' });
    expect(parseDeepLink('/chat/belya/sessions/sess-9')).toEqual({
      tab: 'chats',
      agentId: 'belya',
      sessionId: 'sess-9',
    });
    expect(parseDeepLink('/agents/toy/sessions/demo-toy-ops-1')).toEqual({
      tab: 'chats',
      agentId: 'toy',
      sessionId: 'demo-toy-ops-1',
    });
    expect(parseDeepLink('/?tab=chats&agent=coin&session=sess-42')).toEqual({
      tab: 'chats',
      agentId: 'coin',
      sessionId: 'sess-42',
    });

    // Malformed percent encoding must never throw URIError
    expect(parseDeepLink('/agents/%E0%A4%A')).toBeNull();
    expect(parseDeepLink('/chat/%ZZ')).toBeNull();
    expect(parseDeepLink('/agents/toy/sessions/%E0%A4%A')).toBeNull();

    // Reject backslash bypasses, protocol-relative URLs, external origins, and dangerous schemes
    expect(parseDeepLink('/\\evil.com')).toBeNull();
    expect(parseDeepLink('/\\evil.com/vps')).toBeNull();
    expect(parseDeepLink('//evil.com/inbox')).toBeNull();
    expect(parseDeepLink('https://evil.com/?tab=inbox')).toBeNull();
    expect(parseDeepLink('javascript:alert(1)')).toBeNull();
    expect(parseNavTabFromUrl('/\\evil.com')).toBeNull();
    expect(parseNavTabFromUrl('//evil.com/vps')).toBeNull();
  });

  it('validates Service Worker resolveSafeTargetUrl rejects backslash/origin/malformed-percent bypasses and maps deep links', () => {
    const swPath = resolve(process.cwd(), 'public/sw.js');
    const swSource = readFileSync(swPath, 'utf8');
    const fakeSelf = {
      location: { origin: 'https://hub.example.test' },
      addEventListener: vi.fn(),
      skipWaiting: vi.fn(),
      clients: { claim: vi.fn(), matchAll: vi.fn(), openWindow: vi.fn() },
      registration: { showNotification: vi.fn() },
    };

    const runSw = new Function('self', `${swSource}\nreturn resolveSafeTargetUrl;`) as (
      s: typeof fakeSelf,
    ) => (rawUrl: unknown) => string;
    const resolveSafeTargetUrl = runSw(fakeSelf);

    // Backslash, malformed percent & cross-origin escape vectors must fall back to /?tab=inbox
    expect(resolveSafeTargetUrl('/\\evil.com')).toBe('/?tab=inbox');
    expect(resolveSafeTargetUrl('/\\evil.com/vps')).toBe('/?tab=inbox');
    expect(resolveSafeTargetUrl('//evil.com/inbox')).toBe('/?tab=inbox');
    expect(resolveSafeTargetUrl('https://evil.com/?tab=inbox')).toBe('/?tab=inbox');
    expect(resolveSafeTargetUrl('javascript:alert(1)')).toBe('/?tab=inbox');
    expect(resolveSafeTargetUrl('/agents/%E0%A4%A')).toBe('/?tab=inbox');
    expect(resolveSafeTargetUrl('/chat/%ZZ')).toBe('/?tab=inbox');
    expect(resolveSafeTargetUrl('')).toBe('/?tab=inbox');

    // Valid path-based and query-based deep links map cleanly to SPA targets
    expect(resolveSafeTargetUrl('/?tab=inbox')).toBe('/?tab=inbox');
    expect(resolveSafeTargetUrl('/vps')).toBe('/?tab=vps');
    expect(resolveSafeTargetUrl('/ops')).toBe('/?tab=vps');
    expect(resolveSafeTargetUrl('/ops/metrics')).toBe('/?tab=vps');
    expect(resolveSafeTargetUrl('/crons')).toBe('/?tab=crons');
    expect(resolveSafeTargetUrl('/inbox')).toBe('/?tab=inbox');
    expect(resolveSafeTargetUrl('/settings')).toBe('/?tab=settings');
    expect(resolveSafeTargetUrl('/agents/toy')).toBe('/?tab=chats&agent=toy');
    expect(resolveSafeTargetUrl('/chat/belya')).toBe('/?tab=chats&agent=belya');
    expect(resolveSafeTargetUrl('/chat/belya/sessions/sess-9')).toBe(
      '/?tab=chats&agent=belya&session=sess-9',
    );
    expect(resolveSafeTargetUrl('/agents/toy/sessions/demo-toy-ops-1')).toBe(
      '/?tab=chats&agent=toy&session=demo-toy-ops-1',
    );
  });
});

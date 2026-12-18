<script lang="ts">
  import RefreshCw from 'lucide-svelte/icons/refresh-cw';
  import Server from 'lucide-svelte/icons/server';
  import type { AuthStore } from '../lib/stores/auth.svelte';
  import {
    buildSparklinePath,
    formatBytes,
    formatTimestamp,
    resolveRestartableAgentId,
    type OpsStore,
    type RestartableAgentId,
  } from '../lib/stores/ops.svelte';
  import StepUpPrompt from './StepUpPrompt.svelte';

  interface Props {
    ops: OpsStore;
    auth: AuthStore;
  }

  let { ops, auth }: Props = $props();

  let pendingRestartAgent = $state<RestartableAgentId | null>(null);

  let cpuSeries = $derived(ops.history.map((p) => p.cpu_pct));
  let memSeries = $derived(
    ops.history.map((p) =>
      p.mem_total_bytes > 0 ? (p.mem_used_bytes / p.mem_total_bytes) * 100 : 0,
    ),
  );
  let swapSeries = $derived(
    ops.history.map((p) =>
      p.swap_total_bytes > 0 ? (p.swap_used_bytes / p.swap_total_bytes) * 100 : 0,
    ),
  );
  let diskSeries = $derived(ops.history.map((p) => p.disk_pct));

  let cpuSpark = $derived(buildSparklinePath(cpuSeries, 180, 42, 0, 100));
  let memSpark = $derived(buildSparklinePath(memSeries, 180, 42, 0, 100));
  let swapSpark = $derived(buildSparklinePath(swapSeries, 180, 42, 0, 100));
  let diskSpark = $derived(buildSparklinePath(diskSeries, 180, 42, 0, 100));

  async function requestRestart(agentId: RestartableAgentId): Promise<void> {
    if (!auth.stepUpValid && !auth.demoMode) {
      pendingRestartAgent = agentId;
      return;
    }
    const res = await ops.restartAgent(agentId);
    if (res.stepUpRequired) {
      pendingRestartAgent = agentId;
    }
  }

  async function completeRestart(): Promise<void> {
    if (!pendingRestartAgent) return;
    const target = pendingRestartAgent;
    pendingRestartAgent = null;
    await ops.restartAgent(target);
  }
</script>

<section class="ops-view" aria-label="VPS Telemetry & Health">
  <header class="ops-view-header">
    <div>
      <h2 class="ops-view-title">
        <Server size={18} />
        <span>VPS Telemetry</span>
      </h2>
      <p class="ops-view-subtitle">
        Live host readings, {ops.historyHours}h history sparklines, and fleet unit health
        {#if ops.metrics}
          · updated <span class="mono">{formatTimestamp(ops.metrics.recorded_at)}</span>
        {/if}
      </p>
    </div>

    <div class="ops-header-actions">
      <div class="pill-group" role="group" aria-label="History window">
        {#each [6, 24, 72] as hrs (hrs)}
          <button
            type="button"
            class="filter-pill"
            class:active={ops.historyHours === hrs}
            onclick={() => ops.loadVpsMetrics(hrs)}
          >
            {hrs}h
          </button>
        {/each}
      </div>

      <button
        type="button"
        class="btn btn-sm"
        onclick={() => ops.loadVpsMetrics(ops.historyHours)}
        disabled={ops.loadingMetrics}
      >
        <RefreshCw size={13} />
        <span>{ops.loadingMetrics ? 'Refreshing…' : 'Refresh'}</span>
      </button>
    </div>
  </header>

  {#if ops.vpsError}
    <div class="alert-banner" role="alert">
      <span>{ops.vpsError}</span>
      <button type="button" class="btn btn-ghost btn-sm" onclick={() => (ops.vpsError = null)}>
        ×
      </button>
    </div>
  {/if}

  {#if ops.vpsNotice}
    <div class="notice-banner" role="status">
      <span>{ops.vpsNotice}</span>
      <button type="button" class="btn btn-ghost btn-sm" onclick={() => (ops.vpsNotice = null)}>
        ×
      </button>
    </div>
  {/if}

  {#if pendingRestartAgent}
    <StepUpPrompt
      {auth}
      promptText={`Step-up MFA required to restart allowlisted agent ${pendingRestartAgent}`}
      submitLabel="Verify & Restart"
      onVerified={completeRestart}
      onCancel={() => (pendingRestartAgent = null)}
    />
  {/if}

  {#if ops.metrics}
    {@const m = ops.metrics}
    <div class="vps-gauge-grid">
      <!-- CPU & Load -->
      <article class="ops-card">
        <div class="ops-card-head">
          <span class="ops-card-label">CPU &amp; Load</span>
          <span class={`tier-badge ${ops.cpuTier} mono`}>{m.cpu_pct.toFixed(1)}%</span>
        </div>
        <div class="ops-card-detail mono">
          Load 1/5/15: {m.load1.toFixed(2)} · {m.load5.toFixed(2)} · {m.load15.toFixed(2)}
        </div>
        <div class="gauge-track">
          <div
            class={`gauge-fill ${ops.cpuTier}`}
            style={`width: ${Math.min(100, Math.max(0, m.cpu_pct))}%`}
          ></div>
        </div>
        <svg
          class={`sparkline ${ops.cpuTier}`}
          viewBox="0 0 180 42"
          preserveAspectRatio="none"
          aria-label="CPU 24h sparkline"
        >
          {#if cpuSpark.area}
            <path class="spark-area" d={cpuSpark.area} />
            <path class="spark-line" d={cpuSpark.line} />
          {/if}
        </svg>
      </article>

      <!-- Memory -->
      <article class="ops-card">
        <div class="ops-card-head">
          <span class="ops-card-label">Memory (RAM)</span>
          <span class={`tier-badge ${ops.memTier} mono`}>{ops.memPct.toFixed(1)}%</span>
        </div>
        <div class="ops-card-detail mono">
          {formatBytes(m.mem_used_bytes)} / {formatBytes(m.mem_total_bytes)}
        </div>
        <div class="gauge-track">
          <div
            class={`gauge-fill ${ops.memTier}`}
            style={`width: ${Math.min(100, Math.max(0, ops.memPct))}%`}
          ></div>
        </div>
        <svg
          class={`sparkline ${ops.memTier}`}
          viewBox="0 0 180 42"
          preserveAspectRatio="none"
          aria-label="RAM 24h sparkline"
        >
          {#if memSpark.area}
            <path class="spark-area" d={memSpark.area} />
            <path class="spark-line" d={memSpark.line} />
          {/if}
        </svg>
      </article>

      <!-- Swap -->
      <article class="ops-card">
        <div class="ops-card-head">
          <span class="ops-card-label">Swap</span>
          <span class={`tier-badge ${ops.swapTier} mono`}>{ops.swapPct.toFixed(1)}%</span>
        </div>
        <div class="ops-card-detail mono">
          {formatBytes(m.swap_used_bytes)} / {formatBytes(m.swap_total_bytes)}
        </div>
        <div class="gauge-track">
          <div
            class={`gauge-fill ${ops.swapTier}`}
            style={`width: ${Math.min(100, Math.max(0, ops.swapPct))}%`}
          ></div>
        </div>
        <svg
          class={`sparkline ${ops.swapTier}`}
          viewBox="0 0 180 42"
          preserveAspectRatio="none"
          aria-label="Swap 24h sparkline"
        >
          {#if swapSpark.area}
            <path class="spark-area" d={swapSpark.area} />
            <path class="spark-line" d={swapSpark.line} />
          {/if}
        </svg>
      </article>

      <!-- Root SSD -->
      <article class="ops-card">
        <div class="ops-card-head">
          <span class="ops-card-label">Root SSD</span>
          <span class={`tier-badge ${ops.diskTier} mono`}>{m.disk_pct.toFixed(1)}%</span>
        </div>
        <div class="ops-card-detail mono">
          Used {formatBytes(m.disk_used_bytes)} · Free {formatBytes(m.disk_free_bytes)}
        </div>
        <div class="gauge-track">
          <div
            class={`gauge-fill ${ops.diskTier}`}
            style={`width: ${Math.min(100, Math.max(0, m.disk_pct))}%`}
          ></div>
        </div>
        <svg
          class={`sparkline ${ops.diskTier}`}
          viewBox="0 0 180 42"
          preserveAspectRatio="none"
          aria-label="Disk 24h sparkline"
        >
          {#if diskSpark.area}
            <path class="spark-area" d={diskSpark.area} />
            <path class="spark-line" d={diskSpark.line} />
          {/if}
        </svg>
      </article>
    </div>

    <article class="ops-card ops-table-card">
      <div class="ops-card-head">
        <div>
          <h3 class="ops-section-title">Containers &amp; Systemd Daemons</h3>
          <p class="ops-view-subtitle" style="margin: 2px 0 0;">
            {m.agents_up} fleet agents up · {m.containers_up} containers active · restarts restricted
            to 7 allowlisted agents
          </p>
        </div>
      </div>

      <div class="ops-table-wrap">
        <table class="ops-table">
          <thead>
            <tr>
              <th>Unit</th>
              <th>Kind</th>
              <th>State</th>
              <th class="num-col">PID</th>
              <th class="num-col">CPU</th>
              <th class="num-col">RAM</th>
              <th class="action-col">Control</th>
            </tr>
          </thead>
          <tbody>
            {#each m.units as unit (unit.name)}
              {@const restartId = resolveRestartableAgentId(unit.name)}
              <tr>
                <td>
                  <div class="unit-name-cell">
                    <span
                      class="status-dot"
                      class:online={unit.healthy}
                      class:offline={!unit.healthy}
                    ></span>
                    <div>
                      <div class="mono unit-title">{unit.name}</div>
                      {#if unit.detail}
                        <div class="unit-detail">{unit.detail}</div>
                      {/if}
                    </div>
                  </div>
                </td>
                <td>
                  <span class={`layer-tag ${unit.kind}`}>{unit.kind}</span>
                </td>
                <td>
                  <span class={`state-pill ${unit.healthy ? 'healthy' : 'unhealthy'}`}>
                    {unit.active_state}{unit.sub_state ? ` / ${unit.sub_state}` : ''}
                  </span>
                </td>
                <td class="mono num-col">{unit.pid || '—'}</td>
                <td class="mono num-col">{unit.cpu_pct.toFixed(1)}%</td>
                <td class="mono num-col">{formatBytes(unit.memory_bytes)}</td>
                <td class="action-col">
                  {#if restartId}
                    <button
                      type="button"
                      class="btn btn-sm btn-danger"
                      disabled={ops.restartingAgentId === restartId}
                      onclick={() => requestRestart(restartId)}
                      title={`Restart allowlisted agent ${restartId} (step-up MFA required)`}
                    >
                      <RefreshCw size={12} />
                      <span>
                        {ops.restartingAgentId === restartId ? 'Restarting…' : `Restart ${restartId}`}
                      </span>
                    </button>
                  {:else}
                    <span class="readonly-tag">Read-only</span>
                  {/if}
                </td>
              </tr>
            {/each}
            {#if m.units.length === 0}
              <tr>
                <td colspan="7" class="empty-table-cell">No unit health rows reported yet.</td>
              </tr>
            {/if}
          </tbody>
        </table>
      </div>
    </article>
  {:else}
    <div class="empty-ops-state">
      <Server size={28} />
      <p>{ops.loadingMetrics ? 'Loading VPS telemetry…' : 'No VPS telemetry snapshot loaded.'}</p>
    </div>
  {/if}
</section>

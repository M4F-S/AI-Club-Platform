<script lang="ts">
  import CalendarClock from 'lucide-svelte/icons/calendar-clock';
  import FileText from 'lucide-svelte/icons/file-text';
  import Pause from 'lucide-svelte/icons/pause';
  import Play from 'lucide-svelte/icons/play';
  import RefreshCw from 'lucide-svelte/icons/refresh-cw';
  import Search from 'lucide-svelte/icons/search';
  import X from 'lucide-svelte/icons/x';
  import type { CronAction, CronJob } from '../lib/api/types';
  import { renderSafeMarkdown } from '../lib/markdown';
  import type { AuthStore } from '../lib/stores/auth.svelte';
  import {
    formatRelativeTime,
    formatTimestamp,
    type CronLayerFilter,
    type OpsStore,
  } from '../lib/stores/ops.svelte';
  import StepUpPrompt from './StepUpPrompt.svelte';

  interface Props {
    ops: OpsStore;
    auth: AuthStore;
  }

  let { ops, auth }: Props = $props();

  let pendingCronAction = $state<{ job: CronJob; action: CronAction } | null>(null);

  const LAYER_TABS: ReadonlyArray<{ id: CronLayerFilter; label: string }> = [
    { id: 'all', label: 'All' },
    { id: 'hermes', label: 'Hermes' },
    { id: 'c99', label: 'C99' },
    { id: 'systemd', label: 'Systemd' },
    { id: 'host_cron', label: 'Host Cron' },
  ];

  function countForLayer(layer: CronLayerFilter): number {
    if (layer === 'all') return ops.cronCounts.total;
    return ops.cronCounts[layer] ?? 0;
  }

  function layerLabel(layer: string): string {
    if (layer === 'host_cron') return 'Host Cron';
    if (layer === 'c99') return 'C99';
    if (layer === 'systemd') return 'Systemd';
    return 'Hermes';
  }

  let renderedOutputHtml = $derived.by(() => {
    const raw = ops.activeCronOutput?.output ?? '';
    if (!raw) return '';
    return renderSafeMarkdown(raw);
  });

  async function requestControl(job: CronJob, action: CronAction): Promise<void> {
    if (!auth.stepUpValid && !auth.demoMode) {
      pendingCronAction = { job, action };
      return;
    }
    const res = await ops.controlHermesJob(job, action);
    if (res.stepUpRequired) {
      pendingCronAction = { job, action };
    }
  }

  async function completeControl(): Promise<void> {
    if (!pendingCronAction) return;
    const target = pendingCronAction;
    pendingCronAction = null;
    await ops.controlHermesJob(target.job, target.action);
  }

  $effect(() => {
    if (!ops.activeCronJob) return;
    const onKeydown = (ev: KeyboardEvent) => {
      if (ev.key === 'Escape') ops.closeCronOutput();
    };
    window.addEventListener('keydown', onKeydown);
    return () => window.removeEventListener('keydown', onKeydown);
  });
</script>

<section class="ops-view" aria-label="4-Layer Cron Control Center">
  <header class="ops-view-header">
    <div>
      <h2 class="ops-view-title">
        <CalendarClock size={18} />
        <span>4-Layer Cron Center</span>
      </h2>
      <p class="ops-view-subtitle">
        Showing <span class="mono">{ops.filteredCrons.length}</span> of
        <span class="mono">{ops.cronCounts.total}</span> scheduled jobs across Hermes, C99, Systemd,
        and Host Cron
      </p>
    </div>

    <div class="ops-header-actions">
      <button
        type="button"
        class="btn btn-sm"
        onclick={() => ops.loadCrons()}
        disabled={ops.loadingCrons}
      >
        <RefreshCw size={13} />
        <span>{ops.loadingCrons ? 'Syncing…' : 'Refresh'}</span>
      </button>
    </div>
  </header>

  <div class="cron-filters-bar">
    <div class="pill-group" role="tablist" aria-label="Cron layer filter">
      {#each LAYER_TABS as tab (tab.id)}
        <button
          type="button"
          role="tab"
          aria-selected={ops.cronLayer === tab.id}
          class="filter-pill"
          class:active={ops.cronLayer === tab.id}
          onclick={() => ops.setCronLayer(tab.id)}
        >
          <span>{tab.label}</span>
          <span class="pill-count mono">{countForLayer(tab.id)}</span>
        </button>
      {/each}
    </div>

    <div class="cron-search-controls">
      <label class="sr-only" for="cron-owner-select">Filter by owner</label>
      <select
        id="cron-owner-select"
        class="field-input cron-owner-select"
        value={ops.cronOwner}
        onchange={(e) => ops.setCronOwner((e.currentTarget as HTMLSelectElement).value)}
      >
        <option value="all">All owners ({ops.cronOwners.length})</option>
        {#each ops.cronOwners as owner (owner)}
          <option value={owner}>{owner}</option>
        {/each}
      </select>

      <div class="search-input-wrap">
        <Search size={14} class="search-icon" />
        <label class="sr-only" for="cron-search-input">Search cron jobs</label>
        <input
          id="cron-search-input"
          type="search"
          class="field-input search-input"
          placeholder="Search name, schedule, command, output…"
          value={ops.cronSearch}
          oninput={(e) => ops.setCronSearch((e.currentTarget as HTMLInputElement).value)}
        />
      </div>
    </div>
  </div>

  {#if ops.cronError}
    <div class="alert-banner" role="alert">
      <span>{ops.cronError}</span>
      <button type="button" class="btn btn-ghost btn-sm" onclick={() => (ops.cronError = null)}>
        ×
      </button>
    </div>
  {/if}

  {#if ops.cronNotice}
    <div class="notice-banner" role="status">
      <span>{ops.cronNotice}</span>
      <button type="button" class="btn btn-ghost btn-sm" onclick={() => (ops.cronNotice = null)}>
        ×
      </button>
    </div>
  {/if}

  {#if pendingCronAction}
    <StepUpPrompt
      {auth}
      promptText={`Step-up MFA required to ${pendingCronAction.action} Hermes job ${pendingCronAction.job.name}`}
      submitLabel="Verify & Execute"
      onVerified={completeControl}
      onCancel={() => (pendingCronAction = null)}
    />
  {/if}

  <div class="cron-list">
    {#each ops.filteredCrons as job (job.id)}
      <article class="ops-card cron-card" class:cron-paused={!job.enabled}>
        <div class="cron-card-top">
          <div class="cron-identity">
            <span class={`layer-tag ${job.layer}`}>{layerLabel(job.layer)}</span>
            <span class="owner-tag mono">{job.owner}</span>
            <h3 class="cron-name">{job.name}</h3>
            <span class={`state-pill ${job.enabled ? 'healthy' : 'paused'}`}>
              {job.enabled ? job.last_status || 'active' : 'paused'}
            </span>
          </div>

          <div class="cron-actions">
            <button
              type="button"
              class="btn btn-sm"
              onclick={() => ops.openCronOutput(job)}
              title="Inspect sanitized output & execution history"
            >
              <FileText size={13} />
              <span>Output</span>
            </button>

            {#if job.controllable && job.layer === 'hermes'}
              {#if job.enabled}
                <button
                  type="button"
                  class="btn btn-sm"
                  disabled={ops.controllingJobId === job.id}
                  onclick={() => requestControl(job, 'pause')}
                  title="Pause Hermes job"
                >
                  <Pause size={13} />
                  <span>Pause</span>
                </button>
              {:else}
                <button
                  type="button"
                  class="btn btn-sm btn-success"
                  disabled={ops.controllingJobId === job.id}
                  onclick={() => requestControl(job, 'resume')}
                  title="Resume Hermes job"
                >
                  <Play size={13} />
                  <span>Resume</span>
                </button>
              {/if}

              <button
                type="button"
                class="btn btn-sm btn-indigo"
                disabled={ops.controllingJobId === job.id}
                onclick={() => requestControl(job, 'trigger')}
                title="Trigger Hermes job immediately"
              >
                <Play size={13} />
                <span>Run Now</span>
              </button>
            {/if}
          </div>
        </div>

        <div class="cron-meta-grid">
          <div>
            <span class="cron-meta-label">Schedule</span>
            <div class="cron-meta-val">
              <span>{job.human_schedule || job.schedule_expr}</span>
              {#if job.human_schedule && job.schedule_expr}
                <code class="mono cron-expr">{job.schedule_expr}</code>
              {/if}
            </div>
          </div>

          <div>
            <span class="cron-meta-label">Last Run</span>
            <div class="cron-meta-val mono">
              {formatTimestamp(job.last_run_at)}
              {#if job.last_run_at}
                <span class="muted-inline">({formatRelativeTime(job.last_run_at)})</span>
              {/if}
            </div>
          </div>

          <div>
            <span class="cron-meta-label">Next Run</span>
            <div class="cron-meta-val mono">
              {formatTimestamp(job.next_run_at)}
              {#if job.next_run_at}
                <span class="muted-inline">({formatRelativeTime(job.next_run_at)})</span>
              {/if}
            </div>
          </div>
        </div>

        {#if job.command_or_prompt}
          <div class="cron-command mono" title={job.command_or_prompt}>
            {job.command_or_prompt}
          </div>
        {/if}

        {#if job.last_output_preview}
          <div class="cron-preview">
            {job.last_output_preview}
          </div>
        {/if}
      </article>
    {/each}

    {#if ops.filteredCrons.length === 0 && !ops.loadingCrons}
      <div class="empty-ops-state">
        <CalendarClock size={26} />
        <p>No scheduled jobs match the current filters.</p>
      </div>
    {/if}
  </div>

  {#if ops.activeCronJob}
    <!-- svelte-ignore a11y_no_noninteractive_element_interactions -->
    <div
      class="drawer-backdrop"
      role="dialog"
      aria-modal="true"
      aria-labelledby="cron-output-title"
      tabindex="-1"
      onclick={(e) => {
        if (e.target === e.currentTarget) ops.closeCronOutput();
      }}
      onkeydown={(e) => {
        if (e.key === 'Escape') ops.closeCronOutput();
      }}
    >
      <section class="handoff-drawer">
        <header class="drawer-header">
          <div>
            <h2 id="cron-output-title" style="margin: 0; font-size: 16px;">
              {ops.activeCronJob.name}
            </h2>
            <div class="mono" style="font-size: 11.5px; color: var(--text-secondary);">
              {ops.activeCronJob.id} · {ops.activeCronJob.human_schedule}
            </div>
          </div>
          <button
            type="button"
            class="btn btn-ghost btn-icon"
            onclick={() => ops.closeCronOutput()}
            aria-label="Close output modal"
          >
            <X size={18} />
          </button>
        </header>

        <div class="drawer-body">
          {#if ops.loadingCronOutput}
            <p style="color: var(--text-secondary);">Loading latest sanitized output…</p>
          {:else if ops.activeCronOutput}
            {#if renderedOutputHtml}
              <article class="markdown-prose">
                <!-- eslint-disable-next-line svelte/no-at-html-tags -->
                {@html renderedOutputHtml}
              </article>
            {:else}
              <p style="color: var(--text-muted);">No output captured yet for this job.</p>
            {/if}

            {#if ops.activeCronOutput.executions && ops.activeCronOutput.executions.length > 0}
              <div class="cron-exec-section">
                <h4>Recent Executions</h4>
                <div class="cron-exec-list">
                  {#each ops.activeCronOutput.executions as exec, idx (idx)}
                    <div class="cron-exec-row mono">
                      <span>{String(exec.status ?? 'ok')}</span>
                      <span>
                        {typeof exec.ran_at === 'number'
                          ? formatTimestamp(exec.ran_at)
                          : String(exec.ran_at ?? '—')}
                      </span>
                      <span class="cron-exec-summary">{String(exec.summary ?? '')}</span>
                    </div>
                  {/each}
                </div>
              </div>
            {/if}
          {:else}
            <p style="color: var(--text-muted);">Unable to load output report.</p>
          {/if}
        </div>
      </section>
    </div>
  {/if}
</section>

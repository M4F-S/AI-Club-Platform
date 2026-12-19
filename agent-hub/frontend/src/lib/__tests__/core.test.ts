import { afterEach, describe, expect, it, vi } from 'vitest';

import { HubClient } from '../api/client';
import { appendAfterSeq, streamSse } from '../api/sse';
import { DEFAULT_CHUNK_SIZE_BYTES, uploadFileChunked } from '../api/uploader';
import { renderSafeMarkdown } from '../markdown';
import {
  createPlatformAdapter,
  detectPlatformKind,
  getPlatform,
  resetPlatformCache,
} from '../platform';
import type { RunEvent } from '../api/types';

afterEach(() => {
  vi.restoreAllMocks();
  resetPlatformCache();
  delete (globalThis as Record<string, unknown>).__TAURI_INTERNALS__;
  delete (globalThis as Record<string, unknown>).Capacitor;
});

describe('renderSafeMarkdown (Review Focus #5)', () => {
  it('renders malicious agent markdown and javascript links inert', () => {
    const payload = [
      '<img src=x onerror="window.pwn=1"><svg onload="alert(1)"></svg><script>evil()</script>[pwn](javascript:alert(1))',
      '',
      '[vb](vbscript:msgbox(1)) [data](data:text/html,<script>alert(2)</script>)',
      '',
      '<iframe src="https://evil.example"></iframe><form action="/steal"></form><style>body{display:none}</style>',
      '',
      '```html',
      '<script>safe_code_block()</script>',
      '```',
    ].join('\n');

    const html = renderSafeMarkdown(payload);
    const lower = html.toLowerCase();

    expect(lower).not.toContain('<script');
    expect(lower).not.toContain('<svg');
    expect(lower).not.toContain('<iframe');
    expect(lower).not.toContain('<form');
    expect(lower).not.toContain('<style');
    expect(lower).not.toContain('onerror');
    expect(lower).not.toContain('onload');
    expect(lower).not.toContain('onclick');
    expect(lower).not.toContain('javascript:');
    expect(lower).not.toContain('vbscript:');
    expect(lower).not.toContain('data:text/html');

    expect(html).toContain('<code');
    expect(html).toContain('&lt;script&gt;safe_code_block()');
  });

  it('blocks obfuscated javascript/data URIs and forbidden embed/object/math tags', () => {
    const html = renderSafeMarkdown(
      [
        '<a href="JaVaScRiPt:alert(1)">obf</a>',
        '<a href="data:text/html;base64,PHNjcmlwdD5hbGVydCgxKTwvc2NyaXB0Pg==">b64</a>',
        '<object data="evil.swf"></object><embed src="evil.swf"><math><mi>x</mi></math>',
        '<p onclick="evil()" style="color:red">clean text</p>',
      ].join('\n'),
    );
    const lower = html.toLowerCase();
    expect(lower).not.toContain('javascript:');
    expect(lower).not.toContain('data:text/html');
    expect(lower).not.toContain('<object');
    expect(lower).not.toContain('<embed');
    expect(lower).not.toContain('<math');
    expect(lower).not.toContain('onclick');
    expect(lower).not.toContain('style=');
    expect(html).toContain('clean text');
  });

  it('preserves safe markdown formatting and external links with safe rel', () => {
    const html = renderSafeMarkdown('**Status:** [Docs](https://example.org/guide) and `echo ok`');
    expect(html).toContain('<strong>Status:</strong>');
    expect(html).toContain('href="https://example.org/guide"');
    expect(html).toContain('rel="noopener noreferrer"');
    expect(html).toContain('<code>echo ok</code>');
  });
});

describe('uploadFileChunked', () => {
  it('slices large file into 5MiB chunks and resumes from server offset', async () => {
    const totalSize = 12 * 1024 * 1024; // 12 MiB
    const largeBlob = new Blob([new Uint8Array(totalSize)], { type: 'video/mp4' });
    const sliceSpy = vi.spyOn(Blob.prototype, 'slice');

    const receivedChunks: Array<{ offset: number; size: number }> = [];
    let serverOffset = 0;
    let failedChunk2Once = false;
    let initCalls = 0;
    let completeCalls = 0;

    const mockFetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = (init?.method ?? 'GET').toUpperCase();

      if (method === 'POST' && url.endsWith('/api/uploads/init')) {
        initCalls += 1;
        const body = JSON.parse(String(init?.body ?? '{}')) as {
          agent_id: string;
          filename: string;
          size_bytes: number;
        };
        expect(body.size_bytes).toBe(totalSize);
        return new Response(
          JSON.stringify({
            upload_id: 'upl_test_123',
            chunk_size: DEFAULT_CHUNK_SIZE_BYTES,
            offset: 0,
            agent_id: body.agent_id,
            safe_name: body.filename,
            agent_visible_path: '/opt/data/uploads/demo.mp4',
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }

      if (method === 'PATCH' && url.endsWith('/api/uploads/upl_test_123')) {
        const headers = new Headers(init?.headers);
        const offsetHeader = Number(headers.get('Upload-Offset'));
        const chunkBody = init?.body as Blob;
        expect(chunkBody).toBeInstanceOf(Blob);

        // Simulate failure on first attempt of chunk 2 (offset 5_242_880)
        if (offsetHeader === DEFAULT_CHUNK_SIZE_BYTES && !failedChunk2Once) {
          failedChunk2Once = true;
          return new Response(JSON.stringify({ detail: 'Offset conflict / transient drop' }), {
            status: 409,
            headers: {
              'Content-Type': 'application/json',
              'Upload-Offset': String(DEFAULT_CHUNK_SIZE_BYTES),
            },
          });
        }

        expect(offsetHeader).toBe(serverOffset);
        receivedChunks.push({ offset: offsetHeader, size: chunkBody.size });
        serverOffset += chunkBody.size;
        return new Response(
          JSON.stringify({ upload_id: 'upl_test_123', offset: serverOffset }),
          {
            status: 200,
            headers: {
              'Content-Type': 'application/json',
              'Upload-Offset': String(serverOffset),
            },
          },
        );
      }

      if (method === 'POST' && url.endsWith('/api/uploads/upl_test_123/complete')) {
        completeCalls += 1;
        return new Response(
          JSON.stringify({
            upload_id: 'upl_test_123',
            kind: 'video',
            filename: 'demo.mp4',
            mime_type: 'video/mp4',
            agent_visible_path: '/opt/data/uploads/demo.mp4',
            transcript: '',
            extracted_text: '',
            image_data_urls: [],
            thumbnail_url: '/api/uploads/upl_test_123/preview',
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }

      throw new Error(`Unexpected request: ${method} ${url}`);
    });

    const progressPercents: number[] = [];
    const attachment = await uploadFileChunked({
      baseUrl: '',
      agentId: 'toy',
      file: largeBlob,
      filename: 'demo.mp4',
      mimeType: 'video/mp4',
      fetchImpl: mockFetch as unknown as typeof fetch,
      getHeaders: async () => ({ 'X-CSRF-Token': 'csrf-abc' }),
      onProgress: (p) => progressPercents.push(p.percent),
    });

    expect(initCalls).toBe(1);
    expect(completeCalls).toBe(1);
    expect(failedChunk2Once).toBe(true);
    expect(sliceSpy).toHaveBeenCalled();
    expect(receivedChunks).toEqual([
      { offset: 0, size: 5 * 1024 * 1024 },
      { offset: 5 * 1024 * 1024, size: 5 * 1024 * 1024 },
      { offset: 10 * 1024 * 1024, size: 2 * 1024 * 1024 },
    ]);
    expect(progressPercents[progressPercents.length - 1]).toBe(100);
    expect(attachment.upload_id).toBe('upl_test_123');
    expect(attachment.agent_visible_path).toBe('/opt/data/uploads/demo.mp4');
  });
});

describe('PlatformAdapter', () => {
  it('detects iOS audio/mp4 fallback when audio/webm is unsupported', () => {
    const originalMediaRecorder = globalThis.MediaRecorder;
    const mockMediaRecorder = {
      isTypeSupported: vi.fn((mime: string) => {
        if (mime.includes('webm')) return false;
        return mime === 'audio/mp4';
      }),
    };
    Object.defineProperty(globalThis, 'MediaRecorder', {
      configurable: true,
      value: mockMediaRecorder,
    });

    try {
      const platform = getPlatform();
      expect(platform.kind).toBe('web');
      expect(platform.getSupportedAudioMime()).toBe('audio/mp4');
    } finally {
      Object.defineProperty(globalThis, 'MediaRecorder', {
        configurable: true,
        value: originalMediaRecorder,
      });
    }
  });

  it('detects tauri, capacitor, and web shells accurately', () => {
    expect(detectPlatformKind()).toBe('web');

    (globalThis as Record<string, unknown>).__TAURI_INTERNALS__ = { invoke: vi.fn() };
    expect(detectPlatformKind()).toBe('tauri');
    expect(createPlatformAdapter('tauri').isNative).toBe(true);
    delete (globalThis as Record<string, unknown>).__TAURI_INTERNALS__;

    (globalThis as Record<string, unknown>).Capacitor = {
      isNativePlatform: () => true,
      Plugins: {},
    };
    expect(detectPlatformKind()).toBe('capacitor');
    expect(createPlatformAdapter('capacitor').isNative).toBe(true);
  });

  it('never writes bearer tokens to unencrypted Capacitor Preferences when SecureStoragePlugin is absent', async () => {
    const preferencesMock = {
      get: vi.fn(async () => ({ value: 'should-not-read' })),
      set: vi.fn(async () => undefined),
      remove: vi.fn(async () => undefined),
    };
    (globalThis as Record<string, unknown>).Capacitor = {
      isNativePlatform: () => true,
      Plugins: {
        Preferences: preferencesMock,
      },
    };

    const adapter = createPlatformAdapter('capacitor');
    expect(await adapter.tokenStore.getToken()).toBeNull();
    await adapter.tokenStore.setToken('ephemeral-bearer-token');
    expect(await adapter.tokenStore.getToken()).toBe('ephemeral-bearer-token');
    await adapter.tokenStore.clearToken();
    expect(await adapter.tokenStore.getToken()).toBeNull();

    expect(preferencesMock.get).not.toHaveBeenCalled();
    expect(preferencesMock.set).not.toHaveBeenCalled();
    expect(preferencesMock.remove).not.toHaveBeenCalled();
  });
});

describe('HubClient auth headers & SSE replay', () => {
  it('sends X-CSRF-Token on mutating cookie calls and Authorization Bearer on native shells', async () => {
    const seenHeaders: Array<{ url: string; csrf: string | null; auth: string | null }> = [];
    const mockFetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const headers = new Headers(init?.headers);
      seenHeaders.push({
        url,
        csrf: headers.get('X-CSRF-Token'),
        auth: headers.get('Authorization'),
      });
      if (url.endsWith('/api/auth/login')) {
        const body = JSON.parse(String(init?.body ?? '{}')) as { client_type: string };
        if (body.client_type === 'native') {
          return new Response(
            JSON.stringify({
              authenticated: true,
              auth_mode: 'bearer',
              session_id: 'sess-native',
              user_id: 1,
              username: 'operator',
              access_token: 'native-secret-token',
              token_type: 'Bearer',
              expires_at: Date.now() / 1000 + 3600,
            }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          );
        }
        return new Response(
          JSON.stringify({
            authenticated: true,
            auth_mode: 'cookie',
            session_id: 'sess-web',
            user_id: 1,
            username: 'operator',
            csrf_token: 'csrf-xyz',
            expires_at: Date.now() / 1000 + 3600,
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      return new Response(
        JSON.stringify({
          run_id: 'run-1',
          agent_id: 'toy',
          session_id: 's1',
          status: 'running',
        }),
        { status: 202, headers: { 'Content-Type': 'application/json' } },
      );
    });

    const webClient = new HubClient({
      platform: createPlatformAdapter('web'),
      fetchImpl: mockFetch as unknown as typeof fetch,
    });
    await webClient.login({ username: 'operator', password: 'pw', totp_code: '123456' });
    await webClient.startRun('toy', 's1', { prompt: 'hello' });

    const nativeClient = new HubClient({
      platform: createPlatformAdapter('tauri'),
      fetchImpl: mockFetch as unknown as typeof fetch,
    });
    await nativeClient.login({ username: 'operator', password: 'pw', totp_code: '123456' });
    await nativeClient.startRun('toy', 's1', { prompt: 'hello native' });

    expect(seenHeaders[1].csrf).toBe('csrf-xyz');
    expect(seenHeaders[1].auth).toBeNull();
    expect(seenHeaders[3].auth).toBe('Bearer native-secret-token');
    expect(seenHeaders[3].csrf).toBeNull();
  });

  it('clears csrfToken and native tokenStore in logout() finally even when backend returns 401 and builds raw video URLs', async () => {
    const failingFetch = vi.fn(async () => new Response('Unauthorized', { status: 401 }));
    const platform = createPlatformAdapter('tauri');
    await platform.tokenStore.setToken('stale-native-token');

    const client = new HubClient({
      baseUrl: 'https://hub.example',
      platform,
      fetchImpl: failingFetch as unknown as typeof fetch,
    });
    client.setCsrfToken('stale-csrf');

    expect(client.getUploadPreviewUrl('abc123')).toBe(
      'https://hub.example/api/uploads/abc123/preview',
    );
    expect(client.getUploadMediaUrl('abc123')).toBe(
      'https://hub.example/api/uploads/abc123/preview?raw=1',
    );

    await expect(client.logout()).rejects.toThrow();
    expect(client.getCsrfToken()).toBeNull();
    expect(await platform.tokenStore.getToken()).toBeNull();
  });

  it('reconnects SSE with Last-Event-ID and after_seq until terminal event', async () => {
    const encoder = new TextEncoder();
    const requestLog: Array<{ url: string; lastEventId: string | null }> = [];
    let attempt = 0;

    const mockFetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      attempt += 1;
      const headers = new Headers(init?.headers);
      requestLog.push({
        url: String(input),
        lastEventId: headers.get('Last-Event-ID'),
      });

      const chunks =
        attempt === 1
          ? [': keepalive\n\n', 'id: 1\nevent: text.delta\ndata: {"delta":"Hel"}\n\n']
          : [
              'id: 2\nevent: text.delta\ndata: {"delta":"lo"}\n\n',
              'id: 3\nevent: run.completed\ndata: {"status":"completed"}\n\n',
            ];

      const stream = new ReadableStream<Uint8Array>({
        start(controller) {
          for (const chunk of chunks) {
            controller.enqueue(encoder.encode(chunk));
          }
          controller.close();
        },
      });

      return new Response(stream, {
        status: 200,
        headers: { 'Content-Type': 'text/event-stream' },
      });
    });

    const received: Array<{ id?: string; event: string; data: string }> = [];
    await streamSse({
      url: '/api/runs/run-42/events',
      fetchImpl: mockFetch as unknown as typeof fetch,
      baseBackoffMs: 1,
      maxBackoffMs: 5,
      terminalEvents: ['run.completed', 'run.failed'],
      onEvent: (frame) => received.push(frame),
    });

    expect(requestLog).toHaveLength(2);
    expect(requestLog[1].lastEventId).toBe('1');
    expect(requestLog[1].url).toContain('after_seq=1');
    expect(received.map((f) => f.event)).toEqual(['text.delta', 'text.delta', 'run.completed']);
  });

  it('preserves valid query string syntax when replacing an existing after_seq param', () => {
    expect(appendAfterSeq('/api/runs/1/events', '5')).toBe('/api/runs/1/events?after_seq=5');
    expect(appendAfterSeq('/api/runs/1/events?after_seq=5', '6')).toBe(
      '/api/runs/1/events?after_seq=6',
    );
    expect(appendAfterSeq('/api/runs/1/events?foo=1&after_seq=5', '6')).toBe(
      '/api/runs/1/events?foo=1&after_seq=6',
    );
    expect(appendAfterSeq('/api/runs/1/events?after_seq=5&foo=1', '6')).toBe(
      '/api/runs/1/events?foo=1&after_seq=6',
    );
  });

  it('streams 4-phase auto-resume handoff over POST SSE with CSRF token', async () => {
    const encoder = new TextEncoder();
    let seenCsrf: string | null = null;
    let seenBody = '';

    const mockFetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      expect(String(input)).toBe('https://hub.example/api/agents/toy/sessions/s1/handoff');
      expect(init?.method).toBe('POST');
      seenCsrf = new Headers(init?.headers).get('X-CSRF-Token');
      seenBody = String(init?.body ?? '');

      const frames = [
        'event: handoff.phase\ndata: {"event":"handoff.phase","phase":1,"total_phases":4}\n\n',
        'event: handoff.phase\ndata: {"event":"handoff.phase","phase":2,"total_phases":4}\n\n',
        'event: handoff.phase\ndata: {"event":"handoff.phase","phase":3,"total_phases":4}\n\n',
        'event: handoff.phase\ndata: {"event":"handoff.phase","phase":4,"total_phases":4}\n\n',
        'event: handoff.completed\ndata: {"event":"handoff.completed","phase":4,"total_phases":4,"new_session_id":"s2","seed_run_id":"run-seed"}\n\n',
      ];
      const stream = new ReadableStream<Uint8Array>({
        start(controller) {
          for (const f of frames) controller.enqueue(encoder.encode(f));
          controller.close();
        },
      });
      return new Response(stream, {
        status: 200,
        headers: { 'Content-Type': 'text/event-stream' },
      });
    });

    const client = new HubClient({
      baseUrl: 'https://hub.example/',
      platform: createPlatformAdapter('web'),
      fetchImpl: mockFetch as unknown as typeof fetch,
    });
    client.setCsrfToken('csrf-handoff');

    const events: string[] = [];
    const done = await client.autoResumeHandoff('toy', 's1', (ev) => events.push(ev.event));

    expect(seenCsrf).toBe('csrf-handoff');
    expect(JSON.parse(seenBody)).toEqual({ mode: 'auto_resume' });
    expect(events).toEqual([
      'handoff.phase',
      'handoff.phase',
      'handoff.phase',
      'handoff.phase',
      'handoff.completed',
    ]);
    expect(done?.new_session_id).toBe('s2');
    expect(done?.seed_run_id).toBe('run-seed');
  });
});

describe('Offline Demo Mode', () => {
  it('offline demo mode serves all 8 agents, token counters, crons, and VPS metrics without network calls', async () => {
    const networkSpy = vi.fn(() => {
      throw new Error('Network call attempted in offline demo mode!');
    });

    const client = new HubClient({
      fetchImpl: networkSpy as unknown as typeof fetch,
      demoMode: true,
    });

    const agents = await client.listAgents();
    expect(agents).toHaveLength(8);
    expect(agents.map((a) => a.id)).toEqual([
      'toy',
      'old',
      'coin',
      'candy',
      'pencil',
      'belya',
      'almaz',
      'ops',
    ]);

    const sessions = await client.listSessions('toy');
    expect(sessions.length).toBeGreaterThan(0);
    expect(sessions[0].usage.context_limit).toBeGreaterThan(0);
    expect(sessions[0].usage.context_tokens).toBeGreaterThan(0);

    const crons = await client.getCrons();
    expect(crons.counts.total).toBeGreaterThanOrEqual(4);
    expect(crons.counts.hermes).toBeGreaterThan(0);
    expect(crons.counts.c99).toBeGreaterThan(0);
    expect(crons.counts.systemd).toBeGreaterThan(0);
    expect(crons.counts.host_cron).toBeGreaterThan(0);

    const metrics = await client.getVpsMetrics();
    expect(metrics.agents_up).toBe(8);
    expect(metrics.mem_total_bytes).toBeGreaterThan(0);
    expect(metrics.units.length).toBeGreaterThan(0);

    const inbox = await client.getInbox();
    expect(inbox.items.length).toBeGreaterThan(0);
    expect(inbox.unread_count).toBeGreaterThan(0);

    // Exercise streaming run and 4-phase auto-resume handoff fully offline
    const started = await client.startRun('toy', sessions[0].id, {
      prompt: 'Check fleet health',
    });
    const runEvents: RunEvent[] = [];
    await client.streamRunEvents(started.run_id, (ev) => runEvents.push(ev));
    expect(runEvents.some((e) => e.event === 'text.delta')).toBe(true);
    expect(runEvents.some((e) => e.event === 'run.completed')).toBe(true);

    const phases: number[] = [];
    const finalHandoff = await client.autoResumeHandoff('toy', sessions[0].id, (ev) => {
      if (typeof ev.phase === 'number') phases.push(ev.phase);
    });
    expect(phases).toContain(1);
    expect(phases).toContain(4);
    expect(finalHandoff?.event).toBe('handoff.completed');
    expect(finalHandoff?.handoff_id).toBeTruthy();
    expect(finalHandoff?.new_session_id).toBeTruthy();

    const storedHandoff = await client.getHandoff(finalHandoff!.handoff_id!);
    expect(storedHandoff.mode).toBe('auto_resume');
    expect(storedHandoff.target_session_id).toBe(finalHandoff!.new_session_id);

    const listedHandoffs = await client.listHandoffs('toy');
    const listedMatch = listedHandoffs.find((h) => h.id === finalHandoff!.handoff_id);
    expect(listedMatch?.mode).toBe('auto_resume');
    expect(listedMatch?.target_session_id).toBe(finalHandoff!.new_session_id);

    expect(networkSpy).not.toHaveBeenCalled();
  });
});

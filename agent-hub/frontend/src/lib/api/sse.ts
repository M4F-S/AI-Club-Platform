import { HubApiError } from './types';

export interface SseFrame {
  id?: string;
  event: string;
  data: string;
  retry?: number;
}

export interface StreamSseOptions {
  url: string;
  method?: 'GET' | 'POST';
  headers?: Record<string, string>;
  body?: string;
  credentials?: RequestCredentials;
  fetchImpl?: typeof fetch;
  signal?: AbortSignal;
  initialAfterSeq?: number;
  reconnect?: boolean;
  maxReconnectAttempts?: number;
  baseBackoffMs?: number;
  maxBackoffMs?: number;
  terminalEvents?: readonly string[];
  onEvent: (frame: SseFrame) => void;
  onError?: (err: Error, attempt: number) => void;
  onReconnect?: (attempt: number, lastEventId: string | undefined) => void;
}

export function parseSseChunk(buffer: string): { frames: SseFrame[]; remainder: string } {
  const normalized = buffer.replace(/\r\n/g, '\n').replace(/\r/g, '\n');
  const blocks = normalized.split('\n\n');
  const remainder = blocks.pop() ?? '';
  const frames: SseFrame[] = [];

  for (const block of blocks) {
    if (!block.trim()) continue;
    let id: string | undefined;
    let event = 'message';
    let retry: number | undefined;
    const dataLines: string[] = [];

    for (const line of block.split('\n')) {
      if (!line || line.startsWith(':')) {
        continue;
      }
      const colonIdx = line.indexOf(':');
      const field = colonIdx === -1 ? line : line.slice(0, colonIdx);
      let value = colonIdx === -1 ? '' : line.slice(colonIdx + 1);
      if (value.startsWith(' ')) {
        value = value.slice(1);
      }

      if (field === 'id') {
        id = value;
      } else if (field === 'event') {
        event = value || 'message';
      } else if (field === 'data') {
        dataLines.push(value);
      } else if (field === 'retry') {
        const parsed = Number.parseInt(value, 10);
        if (!Number.isNaN(parsed) && parsed >= 0) {
          retry = parsed;
        }
      }
    }

    if (dataLines.length > 0 || id !== undefined || event !== 'message') {
      frames.push({
        id,
        event,
        data: dataLines.join('\n'),
        retry,
      });
    }
  }

  return { frames, remainder };
}

function appendAfterSeq(url: string, seq: string | undefined): string {
  if (!seq || !/^\d+$/.test(seq)) return url;
  const separator = url.includes('?') ? '&' : '?';
  const cleaned = url.replace(/([?&])after_seq=\d+(&?)/, (_match, prefix: string, suffix: string) => {
    if (prefix === '?' && suffix === '&') return '?';
    if (suffix === '&') return prefix;
    return '';
  });
  const joiner = cleaned.includes('?') ? (cleaned.endsWith('?') ? '' : '&') : separator;
  return `${cleaned}${joiner}after_seq=${encodeURIComponent(seq)}`;
}

function sleepWithAbort(ms: number, signal?: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) {
      reject(signal.reason ?? new DOMException('Aborted', 'AbortError'));
      return;
    }
    const timer = setTimeout(() => {
      signal?.removeEventListener('abort', onAbort);
      resolve();
    }, ms);
    const onAbort = (): void => {
      clearTimeout(timer);
      reject(signal?.reason ?? new DOMException('Aborted', 'AbortError'));
    };
    signal?.addEventListener('abort', onAbort, { once: true });
  });
}

async function readErrorDetail(response: Response): Promise<string> {
  try {
    const text = await response.text();
    if (!text) return response.statusText || 'Request failed';
    try {
      const parsed = JSON.parse(text) as { detail?: unknown };
      if (typeof parsed.detail === 'string') return parsed.detail;
    } catch {
      // Plain text error body.
    }
    return text.slice(0, 500);
  } catch {
    return response.statusText || 'Request failed';
  }
}

export async function streamSse(options: StreamSseOptions): Promise<void> {
  const fetchFn = options.fetchImpl ?? globalThis.fetch.bind(globalThis);
  const method = options.method ?? 'GET';
  const shouldReconnect = options.reconnect ?? method === 'GET';
  const maxAttempts = shouldReconnect ? Math.max(0, options.maxReconnectAttempts ?? 8) : 0;
  const baseBackoffMs = Math.max(1, options.baseBackoffMs ?? 500);
  const maxBackoffMs = Math.max(baseBackoffMs, options.maxBackoffMs ?? 15_000);
  const terminalSet = new Set(options.terminalEvents ?? []);

  let lastEventId: string | undefined =
    options.initialAfterSeq !== undefined && options.initialAfterSeq > 0
      ? String(options.initialAfterSeq)
      : undefined;
  let serverRetryMs: number | undefined;
  let attempt = 0;

  while (true) {
    if (options.signal?.aborted) {
      return;
    }

    const requestUrl = method === 'GET' ? appendAfterSeq(options.url, lastEventId) : options.url;
    const headers: Record<string, string> = {
      Accept: 'text/event-stream',
      ...(options.headers ?? {}),
    };
    if (lastEventId !== undefined) {
      headers['Last-Event-ID'] = lastEventId;
    }

    let sawTerminal = false;

    try {
      const response = await fetchFn(requestUrl, {
        method,
        headers,
        body: options.body,
        credentials: options.credentials,
        signal: options.signal,
      });

      if (!response.ok) {
        const detail = await readErrorDetail(response);
        const retryHeader = response.headers.get('Retry-After');
        const retryAfter = retryHeader ? Number.parseInt(retryHeader, 10) : undefined;
        throw new HubApiError(
          response.status,
          detail,
          Number.isFinite(retryAfter) ? retryAfter : undefined,
        );
      }

      if (!response.body) {
        if (!shouldReconnect || terminalSet.size === 0) {
          return;
        }
        throw new Error('SSE response had no readable stream body');
      }

      const reader = response.body.getReader();
      const decoder = new TextDecoder('utf-8');
      let buffer = '';

      try {
        while (true) {
          const { done, value } = await reader.read();
          if (done) break;
          buffer += decoder.decode(value, { stream: true });
          const parsed = parseSseChunk(buffer);
          buffer = parsed.remainder;

          for (const frame of parsed.frames) {
            if (frame.id !== undefined) {
              lastEventId = frame.id;
            }
            if (frame.retry !== undefined) {
              serverRetryMs = frame.retry;
            }
            options.onEvent(frame);
            if (terminalSet.has(frame.event)) {
              sawTerminal = true;
            }
          }

          if (sawTerminal) {
            await reader.cancel().catch(() => undefined);
            return;
          }
        }

        buffer += decoder.decode();
        if (buffer.trim()) {
          const trailing = parseSseChunk(`${buffer}\n\n`);
          for (const frame of trailing.frames) {
            if (frame.id !== undefined) {
              lastEventId = frame.id;
            }
            options.onEvent(frame);
            if (terminalSet.has(frame.event)) {
              sawTerminal = true;
            }
          }
        }
      } finally {
        reader.releaseLock();
      }

      if (sawTerminal || !shouldReconnect || terminalSet.size === 0) {
        return;
      }

      // Premature EOF before a terminal event; schedule reconnect.
      attempt += 1;
      if (attempt > maxAttempts) {
        return;
      }
      const delay = Math.min(maxBackoffMs, serverRetryMs ?? baseBackoffMs * 2 ** (attempt - 1));
      options.onReconnect?.(attempt, lastEventId);
      await sleepWithAbort(delay, options.signal);
    } catch (err) {
      if (options.signal?.aborted) {
        return;
      }
      if (err instanceof HubApiError && err.status >= 400 && err.status < 500) {
        throw err;
      }
      const error = err instanceof Error ? err : new Error(String(err));
      attempt += 1;
      options.onError?.(error, attempt);
      if (!shouldReconnect || attempt > maxAttempts) {
        throw error;
      }
      const delay = Math.min(maxBackoffMs, serverRetryMs ?? baseBackoffMs * 2 ** (attempt - 1));
      options.onReconnect?.(attempt, lastEventId);
      await sleepWithAbort(delay, options.signal);
    }
  }
}

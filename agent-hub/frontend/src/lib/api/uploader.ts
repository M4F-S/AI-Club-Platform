import {
  HubApiError,
  type AttachmentRef,
  type InitUploadResponse,
  type UploadChunkResponse,
  type UploadProgress,
} from './types';

export const DEFAULT_CHUNK_SIZE_BYTES = 5_242_880; // 5 MiB

export interface UploadFileChunkedParams {
  baseUrl: string;
  agentId: string;
  file: Blob;
  filename: string;
  mimeType?: string;
  sha256?: string;
  chunkSize?: number;
  maxChunkRetries?: number;
  credentials?: RequestCredentials;
  fetchImpl?: typeof fetch;
  signal?: AbortSignal;
  getHeaders: (mutating: boolean) => Promise<Record<string, string>>;
  onProgress?: (progress: UploadProgress) => void;
}

async function parseErrorDetail(response: Response): Promise<string> {
  try {
    const text = await response.text();
    if (!text) return response.statusText || 'Upload error';
    try {
      const json = JSON.parse(text) as { detail?: unknown };
      if (typeof json.detail === 'string') return json.detail;
    } catch {
      // Raw error text.
    }
    return text.slice(0, 500);
  } catch {
    return response.statusText || 'Upload error';
  }
}

function parseOffsetHeader(response: Response): number | null {
  const raw = response.headers.get('Upload-Offset');
  if (raw === null) return null;
  const trimmed = raw.trim();
  if (!/^\d+$/.test(trimmed)) return null;
  return Number.parseInt(trimmed, 10);
}

/**
 * Stream a file to `/api/uploads/*` using strict 5 MiB `Blob.prototype.slice()`
 * chunks with server-offset resume on 409 conflicts or transient failures.
 * Never base64-encodes or buffers the whole file in RAM.
 */
export async function uploadFileChunked(params: UploadFileChunkedParams): Promise<AttachmentRef> {
  const fetchFn = params.fetchImpl ?? globalThis.fetch.bind(globalThis);
  const baseUrl = params.baseUrl.replace(/\/+$/, '');
  const totalBytes = params.file.size;
  if (totalBytes <= 0) {
    throw new HubApiError(400, 'Cannot upload an empty file');
  }

  const mimeType = params.mimeType || params.file.type || 'application/octet-stream';
  const maxRetries = Math.max(1, params.maxChunkRetries ?? 3);

  const initHeaders = await params.getHeaders(true);
  const initResp = await fetchFn(`${baseUrl}/api/uploads/init`, {
    method: 'POST',
    credentials: params.credentials,
    signal: params.signal,
    headers: {
      'Content-Type': 'application/json',
      ...initHeaders,
    },
    body: JSON.stringify({
      agent_id: params.agentId,
      filename: params.filename,
      mime_type: mimeType,
      size_bytes: totalBytes,
      sha256: params.sha256 ?? '',
    }),
  });

  if (!initResp.ok) {
    throw new HubApiError(initResp.status, await parseErrorDetail(initResp));
  }

  const initData = (await initResp.json()) as InitUploadResponse;
  const uploadId = initData.upload_id;
  const serverChunkSize =
    typeof initData.chunk_size === 'number' && initData.chunk_size > 0
      ? initData.chunk_size
      : DEFAULT_CHUNK_SIZE_BYTES;
  const effectiveChunkSize = Math.min(
    params.chunkSize ?? serverChunkSize,
    DEFAULT_CHUNK_SIZE_BYTES,
  );

  let offset = typeof initData.offset === 'number' && initData.offset >= 0 ? initData.offset : 0;
  let chunkIndex = 0;
  let conflictStreak = 0;

  while (offset < totalBytes) {
    if (params.signal?.aborted) {
      throw params.signal.reason ?? new DOMException('Upload aborted', 'AbortError');
    }

    const end = Math.min(offset + effectiveChunkSize, totalBytes);
    const slice = params.file.slice(offset, end);
    let retries = 0;
    let advanced = false;

    while (!advanced) {
      const chunkHeaders = await params.getHeaders(true);
      try {
        const patchResp = await fetchFn(
          `${baseUrl}/api/uploads/${encodeURIComponent(uploadId)}`,
          {
            method: 'PATCH',
            credentials: params.credentials,
            signal: params.signal,
            headers: {
              'Content-Type': 'application/octet-stream',
              'Upload-Offset': String(offset),
              ...chunkHeaders,
            },
            body: slice,
          },
        );

        if (patchResp.status === 409) {
          const serverOffset = parseOffsetHeader(patchResp);
          conflictStreak += 1;
          if (serverOffset !== null && serverOffset <= totalBytes && conflictStreak <= maxRetries) {
            offset = serverOffset;
            advanced = true;
            break;
          }
          throw new HubApiError(409, await parseErrorDetail(patchResp));
        }

        if (!patchResp.ok) {
          const detail = await parseErrorDetail(patchResp);
          if (patchResp.status >= 500 && retries < maxRetries) {
            retries += 1;
            continue;
          }
          throw new HubApiError(patchResp.status, detail);
        }

        const headerOffset = parseOffsetHeader(patchResp);
        let nextOffset = headerOffset;
        if (nextOffset === null) {
          const json = (await patchResp.json()) as Partial<UploadChunkResponse>;
          nextOffset = typeof json.offset === 'number' ? json.offset : end;
        }
        if (nextOffset <= offset) {
          throw new HubApiError(502, `Upload offset did not advance (stuck at ${offset})`);
        }

        offset = nextOffset;
        conflictStreak = 0;
        chunkIndex += 1;
        params.onProgress?.({
          uploadId,
          loaded: Math.min(offset, totalBytes),
          total: totalBytes,
          percent: Math.min(100, Math.round((offset / totalBytes) * 100)),
          chunkIndex,
        });
        advanced = true;
      } catch (err) {
        if (params.signal?.aborted) {
          throw err;
        }
        if (err instanceof HubApiError && err.status >= 400 && err.status < 500) {
          throw err;
        }
        retries += 1;
        if (retries > maxRetries) {
          throw err;
        }
      }
    }
  }

  const completeHeaders = await params.getHeaders(true);
  const completeResp = await fetchFn(
    `${baseUrl}/api/uploads/${encodeURIComponent(uploadId)}/complete`,
    {
      method: 'POST',
      credentials: params.credentials,
      signal: params.signal,
      headers: {
        'Content-Type': 'application/json',
        ...completeHeaders,
      },
      body: '{}',
    },
  );

  if (!completeResp.ok) {
    throw new HubApiError(completeResp.status, await parseErrorDetail(completeResp));
  }

  return (await completeResp.json()) as AttachmentRef;
}

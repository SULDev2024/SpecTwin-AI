import type {components} from './schema';

export type Model<K extends keyof components['schemas']> = components['schemas'][K];
export type Bundle = Model<'WorkbenchData'>;
export type WorkspaceKey = 'latest' | 'pilot' | 'synthetic' | 'local';
export type Format = 'pdf' | 'json' | 'html' | 'docx' | 'md';

const configured = import.meta.env.VITE_API_BASE_URL as string | undefined;
export const apiBase = configured?.replace(/\/$/, '') || '';
if (apiBase) {
  const url = new URL(apiBase);
  if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password) {
    throw new Error('Invalid API base URL');
  }
}

export class ApiError extends Error {
  constructor(public code: string, public status = 0) { super(code); }
}

// Preserve exact backend integer tokens beyond JavaScript's safe numeric range.
export function parseExactJson(text: string): unknown {
  const safe = text.replace(/"(?:\\.|[^"\\])*"|-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?/g, token => {
    if (token.startsWith('"') || /[.eE]/.test(token) || Number.isSafeInteger(Number(token))) return token;
    return JSON.stringify(token);
  });
  return JSON.parse(safe);
}

export async function request<T>(path: string, options: RequestInit = {}, timeout = 60000): Promise<T> {
  const controller = new AbortController();
  let timedOut = false;
  const cancel = () => controller.abort();
  if (options.signal?.aborted) controller.abort();
  options.signal?.addEventListener('abort', cancel, {once: true});
  const timer = setTimeout(() => {timedOut = true; cancel();}, timeout);
  try {
    const headers = new Headers(options.headers);
    if (options.body && !(options.body instanceof FormData)) headers.set('Content-Type', 'application/json');
    const response = await fetch(apiBase + path, {...options, headers, credentials: 'omit', signal: controller.signal});
    if (!response.ok) {
      const error = await response.json().catch(() => ({})) as {code?: string};
      throw new ApiError(error.code || 'request_failed', response.status);
    }
    return parseExactJson(await response.text()) as T;
  } catch (error) {
    if (error instanceof ApiError) throw error;
    if (options.signal?.aborted && !timedOut) throw new DOMException('Obsolete request cancelled', 'AbortError');
    throw new ApiError(timedOut ? 'request_timeout' : 'backend_unavailable');
  } finally {
    clearTimeout(timer);
    options.signal?.removeEventListener('abort', cancel);
  }
}

export const getBundle = (key: WorkspaceKey, documentId: string, signal?: AbortSignal, runId = '') =>
  request<Bundle>(`/api/v1/workbench/workspaces/${key}${key === 'local' ? `?${new URLSearchParams({...documentId ? {document_id: documentId} : {}, ...runId ? {run_id: runId} : {}})}` : ''}`, {signal});
export const post = <T>(path: string, body: unknown) => request<T>(path, {method: 'POST', body: JSON.stringify(body)}, 180000);
export function upload(file: File, signal?: AbortSignal) {
  const body = new FormData(); body.append('file', file);
  return request<Model<'UploadResult'>>('/api/v1/documents/upload', {method: 'POST', body, signal});
}

export function validateFile(file: File): string | null {
  if (!/\.(pdf|docx|md|markdown|txt)$/i.test(file.name)) return 'unsupported_file';
  // Conservative browser limit; the server remains authoritative.
  if (file.size > 20 * 1024 * 1024) return 'file_too_large';
  if (file.size === 0) return 'empty_file';
  return null;
}

export function downloadPath(key: WorkspaceKey, id: string, format: Format) {
  const base = key === 'local' ? '/api/v1' : `/api/v1/workbench/workspaces/${key}`;
  return `${base}/reports/${encodeURIComponent(id)}/download?format=${format}`;
}

export async function download(key: WorkspaceKey, id: string, format: Format, preview = false) {
  if (!['pdf', 'json', 'html', 'docx', 'md'].includes(format)) throw new ApiError('invalid_format');
  const response = await fetch(apiBase + downloadPath(key, id, format), {
    credentials: 'omit', signal: AbortSignal.timeout(60000),
  });
  if (!response.ok) throw new ApiError('download_failed', response.status);
  const blob = await response.blob();
  if (preview && format === 'pdf' && !blob.type.includes('application/pdf')) throw new ApiError('invalid_format');
  const url = URL.createObjectURL(blob);
  if (preview) return url;
  const anchor = document.createElement('a');
  anchor.href = url; anchor.download = `SpecTwin-${id}.${format}`;
  document.body.append(anchor); anchor.click(); anchor.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
  return null;
}

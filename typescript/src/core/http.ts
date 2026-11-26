import { randomUUID } from "node:crypto";
import { Readable } from "node:stream";
import {
  APIError,
  AuthenticationError,
  ConnectionError,
  TimeoutError,
  errorFromResponse,
  retryAfterSeconds,
} from "./errors.js";
import { Page, PagePromise } from "./pagination.js";
import { BinaryResponse } from "./download.js";
import { resolveInput, type FileSource } from "./files.js";
import type { JsonObject, RequestOptions, RequestSpec, Transport } from "./types.js";
import { VERSION } from "../version.js";

export const DEFAULT_BASE_URL = "https://wellfriend.dev/api/v2";
export const KEYS_URL = "https://wellfriend.dev/dashboard/developer-api/keys";
/** One direct upload request carries at most 100 MiB; larger files use the resumable upload. */
export const DIRECT_UPLOAD_LIMIT = 100 * 1024 * 1024;
/** Network errors and these answers are retried; 520-524 are errors of the edge in front of the API. */
const RETRY_STATUS = new Set([408, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524]);
const BACKOFF_BASE_MS = 500;
const BACKOFF_CAP_MS = 8_000;
/** A Retry-After longer than this is not waited out: the error is raised instead. */
const MAX_RETRY_AFTER_SECONDS = 60;

export interface HttpConfig {
  apiKey: string;
  baseUrl: string;
  timeout: number;
  maxRetries: number;
  fetch: typeof globalThis.fetch;
  defaultHeaders: Record<string, string>;
  uploadThreshold: number;
}

/** A request body that can be produced again for every retry. */
export interface BodySource {
  size: number;
  contentType: string;
  open(): Readable;
  onChunk?: (bytes: number) => void;
}

export interface SendSpec {
  method: string;
  path: string;
  query?: object | undefined;
  json?: unknown;
  body?: BodySource | Uint8Array;
  headers?: Record<string, string | undefined>;
  /** May a failed attempt be sent again? */
  retryable: boolean;
  idempotencyKey?: string | undefined;
  auth?: boolean;
  options?: RequestOptions | undefined;
  /** Return the response with its body unread (streamed downloads). */
  stream?: boolean;
  accept?: string;
}

export const sleep = (ms: number, signal?: AbortSignal): Promise<void> =>
  new Promise((resolve, reject) => {
    if (signal?.aborted) return reject(signal.reason);
    const timer = setTimeout(() => { signal?.removeEventListener("abort", onAbort); resolve(); }, ms);
    const onAbort = () => { clearTimeout(timer); reject(signal?.reason); };
    signal?.addEventListener("abort", onAbort, { once: true });
  });

/** Full-jitter exponential backoff: a random wait up to min(8 s, 0.5 s * 2^attempt). */
export const backoff = (attempt: number): number => Math.random() * Math.min(BACKOFF_CAP_MS, BACKOFF_BASE_MS * 2 ** attempt);

export function userAgent(): string {
  const runtime = typeof process !== "undefined" && process.versions?.node ? `node/${process.versions.node}` : "unknown-runtime";
  return `wellfriend-sdk-typescript/${VERSION} ${runtime}`;
}

const headerSafe = (value: string): string => value.normalize("NFKD").replace(/[^\x20-\x7e]/g, "_");

function queryString(query: object | undefined): string {
  if (!query) return "";
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(query)) {
    if (value === undefined || value === null || value === "") continue;
    if (Array.isArray(value)) for (const item of value) params.append(key, String(item));
    else params.append(key, typeof value === "object" ? JSON.stringify(value) : String(value));
  }
  const text = params.toString();
  return text ? `?${text}` : "";
}

/** A deadline that restarts on every sign of progress; it aborts the request when it expires. */
class IdleTimer {
  timedOut = false;
  private timer: ReturnType<typeof setTimeout> | undefined;
  constructor(private readonly ms: number, private readonly controller: AbortController) {}
  arm(): void {
    this.clear();
    if (!Number.isFinite(this.ms) || this.ms <= 0) return;
    this.timer = setTimeout(() => {
      this.timedOut = true;
      this.controller.abort(new TimeoutError(`No response from the Wellfriend API for ${Math.round(this.ms / 1000)} s.`));
    }, this.ms);
    (this.timer as { unref?: () => void }).unref?.();
  }
  clear(): void {
    if (this.timer) clearTimeout(this.timer);
    this.timer = undefined;
  }
}

export class HttpClient implements Transport {
  readonly config: HttpConfig;

  constructor(config: HttpConfig) {
    this.config = config;
  }

  url(path: string, query?: object): string {
    return `${this.config.baseUrl}${path.startsWith("/") ? path : `/${path}`}${queryString(query)}`;
  }

  /** Sends one request with retries and returns the successful response. Errors are typed. */
  async send(spec: SendSpec): Promise<Response> {
    const options = spec.options ?? {};
    const maxRetries = Math.max(0, options.maxRetries ?? this.config.maxRetries);
    const timeout = options.timeout ?? this.config.timeout;
    if (spec.auth !== false && !this.config.apiKey) {
      throw new AuthenticationError({
        status: 401,
        code: "API_KEY_MISSING",
        message: `No API key. Pass { apiKey } to new Wellfriend() or set WELLFRIEND_API_KEY. Create a key at ${KEYS_URL}`,
      });
    }
    for (let attempt = 0; ; attempt++) {
      let response: Response;
      try {
        response = await this.attempt(spec, timeout, options);
      } catch (error) {
        const transient = error instanceof ConnectionError || error instanceof TimeoutError;
        if (!transient || !spec.retryable || attempt >= maxRetries || options.signal?.aborted) throw error;
        await sleep(backoff(attempt), options.signal);
        continue;
      }
      if (response.ok) return response;
      const error = errorFromResponse(response.status, response.headers, await readBody(response));
      if (!spec.retryable || attempt >= maxRetries || !RETRY_STATUS.has(response.status)) throw error;
      const after = retryAfterSeconds(response.headers.get("retry-after"));
      if (after !== undefined && after > MAX_RETRY_AFTER_SECONDS) throw error;
      await sleep(after !== undefined ? after * 1000 + Math.random() * 250 : backoff(attempt), options.signal);
    }
  }

  private async attempt(spec: SendSpec, timeout: number, options: RequestOptions): Promise<Response> {
    const controller = new AbortController();
    const idle = new IdleTimer(timeout, controller);
    const onAbort = () => controller.abort(options.signal?.reason);
    if (options.signal?.aborted) throw options.signal.reason;
    options.signal?.addEventListener("abort", onAbort, { once: true });
    const headers: Record<string, string> = {
      Accept: spec.accept ?? "application/json",
      "User-Agent": userAgent(),
      ...this.config.defaultHeaders,
    };
    if (spec.auth !== false && this.config.apiKey) headers.Authorization = `Bearer ${this.config.apiKey}`;
    if (spec.idempotencyKey) headers["Idempotency-Key"] = spec.idempotencyKey;
    for (const [name, value] of Object.entries(spec.headers ?? {})) if (value !== undefined) headers[name] = headerSafe(value);
    for (const [name, value] of Object.entries(options.headers ?? {})) headers[name] = value;
    let body: BodyInit | undefined;
    let streamed = false;
    if (spec.json !== undefined) {
      headers["Content-Type"] = "application/json";
      body = JSON.stringify(spec.json);
    } else if (spec.body instanceof Uint8Array) {
      headers["Content-Type"] ??= "application/octet-stream";
      body = spec.body as unknown as BodyInit;
    } else if (spec.body) {
      const source = spec.body;
      headers["Content-Type"] = source.contentType;
      headers["Content-Length"] = String(source.size);
      const node = source.open();
      // Every chunk handed to the connection restarts the idle timer, so a long upload never times out while it moves.
      body = (Readable.toWeb(node) as unknown as ReadableStream<Uint8Array>).pipeThrough(
        new TransformStream<Uint8Array, Uint8Array>({
          transform(chunk, sink) {
            idle.arm();
            source.onChunk?.(chunk.byteLength);
            sink.enqueue(chunk);
          },
          flush() {
            idle.arm();
          },
        }),
      ) as unknown as BodyInit;
      streamed = true;
    }
    idle.arm();
    let response: Response;
    try {
      response = await this.config.fetch(this.url(spec.path, spec.query), {
        method: spec.method,
        headers,
        body,
        signal: controller.signal,
        ...(streamed ? { duplex: "half" } : {}),
      } as RequestInit);
    } catch (error) {
      idle.clear();
      options.signal?.removeEventListener("abort", onAbort);
      if (idle.timedOut) throw new TimeoutError(`No response from the Wellfriend API within ${Math.round(timeout / 1000)} s.`, { cause: error });
      if (options.signal?.aborted) throw options.signal.reason;
      throw new ConnectionError(`The Wellfriend API could not be reached: ${describe(error)}`, { cause: error });
    }
    const cleanup = () => {
      idle.clear();
      options.signal?.removeEventListener("abort", onAbort);
    };
    if (!response.body) {
      cleanup();
      return response;
    }
    // From here on the same timer is an idle-read timer: it restarts on every chunk and never caps the whole body.
    idle.arm();
    const reader = response.body.getReader();
    const wrapped = new ReadableStream<Uint8Array>({
      async pull(sink) {
        try {
          const { done, value } = await reader.read();
          if (done) {
            cleanup();
            sink.close();
            return;
          }
          idle.arm();
          sink.enqueue(value);
        } catch (error) {
          cleanup();
          sink.error(idle.timedOut ? new TimeoutError("The download stalled.", { cause: error }) : options.signal?.aborted ? options.signal.reason : new ConnectionError(`The connection dropped: ${describe(error)}`, { cause: error }));
        }
      },
      cancel(reason) {
        cleanup();
        return reader.cancel(reason);
      },
    });
    return new Response(wrapped, { status: response.status, statusText: response.statusText, headers: response.headers });
  }

  /** Resolves a request spec of a generated method into a call. */
  async request(spec: RequestSpec): Promise<unknown> {
    const response = await this.send(await this.sendSpec(spec));
    return parseBody(response);
  }

  list<T>(spec: RequestSpec): PagePromise<T> {
    const fetchPage = async (cursor?: string): Promise<Page<T>> => {
      const query = { ...(spec.query as object | undefined), ...(cursor ? { cursor } : {}) };
      const body = (await this.request({ ...spec, query })) as { items?: T[]; nextCursor?: string | null } & JsonObject;
      const next = spec.paginated && typeof body?.nextCursor === "string" && body.nextCursor ? body.nextCursor : null;
      return new Page<T>(Array.isArray(body?.items) ? body.items : [], next, body, fetchPage);
    };
    return new PagePromise<T>(() => fetchPage(undefined));
  }

  async download(spec: RequestSpec): Promise<BinaryResponse> {
    const response = await this.send({ ...(await this.sendSpec(spec)), stream: true, accept: "*/*" });
    return BinaryResponse.from(response);
  }

  private async sendSpec(spec: RequestSpec): Promise<SendSpec> {
    const write = spec.method !== "GET" && spec.method !== "HEAD";
    let key: string | undefined;
    let json: unknown = spec.body;
    if (write && (spec.idempotent || spec.bodyIdempotencyKey)) {
      const bodyKey = json && typeof json === "object" ? (json as JsonObject).idempotencyKey : undefined;
      key = spec.options?.idempotencyKey ?? (typeof bodyKey === "string" ? bodyKey : undefined) ?? randomUUID();
      if (spec.bodyIdempotencyKey) json = { ...(json as object), idempotencyKey: key };
    }
    const send: SendSpec = {
      method: spec.method,
      path: spec.path,
      query: spec.query,
      retryable: !write || Boolean(spec.idempotent) || spec.method === "DELETE",
      idempotencyKey: key,
      auth: spec.auth,
      options: spec.options,
    };
    if (spec.file !== undefined) {
      const source = await resolveInput(spec.file, { filename: spec.fileParams?.filename, contentType: spec.fileParams?.contentType });
      if (source.kind !== "file") throw new TypeError("This method needs file content, not a stored document.");
      send.body = bodySource(source);
      send.headers = {
        "X-Wellfriend-Filename": spec.operationId === "documents.create" ? source.filename : undefined,
        "X-Wellfriend-Title": spec.operationId === "documents.create" ? spec.fileParams?.title : undefined,
        [spec.operationId === "uploads.parts.put" ? "X-Part-SHA256" : "X-Content-SHA256"]: spec.fileParams?.sha256,
      };
      if (spec.operationId === "esign.validate") send.body = { ...bodySource(source), contentType: "application/pdf" };
    } else if (json !== undefined && write) {
      send.json = json;
    }
    return send;
  }
}

export function bodySource(source: FileSource, onChunk?: (bytes: number) => void): BodySource {
  return { size: source.size, contentType: source.contentType, open: () => source.open(), ...(onChunk ? { onChunk } : {}) };
}

function describe(error: unknown): string {
  const cause = (error as { cause?: { code?: string; message?: string } })?.cause;
  return cause?.code ?? cause?.message ?? (error as Error)?.message ?? String(error);
}

async function readBody(response: Response): Promise<unknown> {
  const text = await response.text().catch(() => "");
  if (!text) return undefined;
  try {
    return JSON.parse(text);
  } catch {
    return text;
  }
}

export async function parseBody(response: Response): Promise<unknown> {
  if (response.status === 204) {
    await response.body?.cancel().catch(() => undefined);
    return undefined;
  }
  return readBody(response);
}

export { APIError };

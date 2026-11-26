import { DEFAULT_BASE_URL, DIRECT_UPLOAD_LIMIT, HttpClient } from "./core/http.js";
import { resolveInput, type FileSource } from "./core/files.js";
import { uploadSource, type UploadOptions } from "./core/uploads.js";
import type { BinaryResponse } from "./core/download.js";
import type { FileInput, RequestOptions } from "./core/types.js";
import {
  createResources,
  DocumentOperationsResource,
  DocumentsResource,
  EmbedSessionsResource,
  type EmbedSessionsCreateResponse,
  WebhooksResource,
  WorkflowsResource,
  type GeneratedResources,
} from "./generated/resources.js";
import type { ToolId, ToolParams } from "./generated/tools.js";
import type { Document, Quote } from "./models.js";
import { defineWorkflow, pipelineFor, type DefinedWorkflow, type Pipeline, type PipelineStep } from "./pipeline.js";
import { waitForOperation, type Context, type ToolResult, type WaitOptions } from "./result.js";
import { Tools } from "./tools.js";
import { verifyWebhook, type VerifyWebhookOptions, type WebhookHeaders, type WebhookSecret } from "./webhooks.js";
import type { WebhookEvent } from "./generated/webhook-events.js";
import { VERSION } from "./version.js";
import { WellfriendError } from "./core/errors.js";

export interface ClientOptions {
  /** Your API key. Default: the WELLFRIEND_API_KEY environment variable. */
  apiKey?: string | undefined;
  /** Default: the WELLFRIEND_BASE_URL environment variable, else https://wellfriend.dev/api/v2. */
  baseUrl?: string | undefined;
  /** Per-request timeout in milliseconds for connect, response headers and each idle read; never caps a whole streamed body. Default 60 000. */
  timeout?: number;
  /** Retries of a failed request (network errors, 408, 429, 500, 502-504, 520-524). Default 2. */
  maxRetries?: number;
  /** How long tool and pipeline calls wait for a result, in milliseconds. Default 15 minutes. */
  waitTimeout?: number;
  /** A custom fetch implementation (proxies, tests). */
  fetch?: typeof globalThis.fetch;
  /** Headers sent with every request. */
  defaultHeaders?: Record<string, string>;
  /** Files above this size (bytes) use the resumable upload. Default and maximum: 100 MiB. */
  uploadThreshold?: number;
}

const env = (name: string): string | undefined => {
  const value = typeof process !== "undefined" ? process.env?.[name] : undefined;
  return value && value.trim() ? value.trim() : undefined;
};

function baseUrlOf(value: string): string {
  let url: URL;
  try {
    url = new URL(value);
  } catch {
    throw new WellfriendError(`baseUrl is not a URL: ${value}`);
  }
  const loopback = ["localhost", "127.0.0.1", "[::1]"].includes(url.hostname);
  if (url.protocol !== "https:" && !(url.protocol === "http:" && loopback)) throw new WellfriendError("baseUrl must use https:// (http:// only for localhost).");
  return url.href.replace(/\/+$/, "");
}

/** `wf.documents`: the generated document methods plus `upload` and `download`. */
export class Documents extends DocumentsResource {
  private readonly context: Context;
  /** @internal */
  constructor(context: Context) {
    super(context.http);
    this.context = context;
  }

  /** Stores a file as a document (streamed; resumable above 100 MiB) and returns it. */
  async upload(input: FileInput, options: UploadOptions & { filename?: string; contentType?: string } = {}): Promise<Document> {
    const source = await resolveInput(input, { filename: options.filename, contentType: options.contentType });
    if (source.kind === "document") throw new WellfriendError("This input is already a stored document.");
    try {
      return await uploadSource(this.context.http, source as FileSource, options);
    } finally {
      await source.cleanup();
    }
  }

  /** Downloads a document version (the current one unless `versionId` is given) as a stream. */
  async download(documentId: string, options: RequestOptions & { versionId?: string } = {}): Promise<BinaryResponse> {
    let versionId = options.versionId;
    if (!versionId) versionId = (await this.get(documentId, options)).document.currentVersion?.id;
    if (!versionId) throw new WellfriendError(`Document ${documentId} has no stored version.`);
    return this.context.http.download({ operationId: "document-versions.download", method: "GET", path: `/documents/${encodeURIComponent(documentId)}/versions/${encodeURIComponent(versionId)}/content`, options });
  }
}

/** `wf.documentOperations`: the generated methods plus `wait`. */
export class DocumentOperations extends DocumentOperationsResource {
  private readonly context: Context;
  /** @internal */
  constructor(context: Context) {
    super(context.http);
    this.context = context;
  }

  /** Waits for an operation (`WF-JOB-...`) to finish and returns its result. */
  wait(operationId: string, options?: WaitOptions): Promise<ToolResult> {
    return waitForOperation(this.context, operationId, options);
  }
}

/** A TOOL embed session: one tool workspace in your page, charged like the API. */
export interface ToolEmbedSessionParams {
  /** The tool the page shows, for example "compress-pdf". */
  toolId: ToolId | (string & {});
  /** The origin of the page that embeds the tool (https://, or http:// for localhost). */
  parentOrigin: string;
  /** Option values the workspace opens with. */
  preset?: Record<string, unknown>;
  /** Options the user cannot change. */
  lockedParameters?: readonly string[];
  /** A stored document the workspace opens with. */
  source?: { documentId: string; versionId?: string };
  /** Your own labels and colours. */
  branding?: Record<string, string>;
  /** Your own reference, returned with the session and its events. */
  hostReference?: string;
  /** How long the session lives, in seconds. */
  ttlSeconds?: number;
}

/** `wf.embedSessions`: the generated methods plus `createTool`. */
export class EmbedSessions extends EmbedSessionsResource {
  /** Creates a TOOL embed session (`POST /api/v2/embed-sessions` with `surface: "TOOL"`); send its token and frame URL to your page. */
  createTool(params: ToolEmbedSessionParams, options?: RequestOptions): Promise<EmbedSessionsCreateResponse> {
    return this._transport.request({ operationId: "embed-sessions.create", method: "POST", path: "/embed-sessions", body: { surface: "TOOL", ...params }, idempotent: true, options }) as Promise<EmbedSessionsCreateResponse>;
  }
}

/** `wf.workflows`: the generated methods plus `define`. */
export class Workflows extends WorkflowsResource {
  private readonly context: Context;
  /** @internal */
  constructor(context: Context) {
    super(context.http);
    this.context = context;
  }

  /** A named workflow of tool steps in your account (created and published on first run); `.run(input)` starts a workflow run. */
  define(name: string, steps: readonly PipelineStep[]): DefinedWorkflow {
    return defineWorkflow(this.context, name, steps);
  }
}

/** `wf.webhooks`: the generated endpoint and delivery methods plus local signature verification. */
export class Webhooks extends WebhooksResource {
  /** Verifies a delivery's signature and timestamp and returns the typed event. Same as `verifyWebhook`. */
  verify(payload: string | Uint8Array, headers: WebhookHeaders, secret: WebhookSecret | readonly WebhookSecret[], options?: VerifyWebhookOptions): WebhookEvent {
    return verifyWebhook(payload, headers, secret, options);
  }
}

type Overridden = "documents" | "documentOperations" | "embedSessions" | "workflows" | "webhooks";
// eslint-disable-next-line @typescript-eslint/no-empty-object-type, @typescript-eslint/no-unsafe-declaration-merging
export interface Wellfriend extends Omit<GeneratedResources, Overridden> {}

export interface QuoteOptions extends RequestOptions {
  /** The page count of the file, for page-priced tools (ocr-pdf). */
  pages?: number;
  /** The file size in bytes. */
  sizeBytes?: number;
}

/**
 * The Wellfriend client.
 *
 * ```ts
 * const wf = new Wellfriend();
 * await wf.tools.compressPdf("in.pdf").then((r) => r.save("out.pdf"));
 * ```
 */
// eslint-disable-next-line @typescript-eslint/no-unsafe-declaration-merging
export class Wellfriend {
  static readonly VERSION = VERSION;
  /** One typed method per tool. */
  readonly tools: Tools;
  readonly documents: Documents;
  readonly documentOperations: DocumentOperations;
  readonly embedSessions: EmbedSessions;
  readonly workflows: Workflows;
  readonly webhooks: Webhooks;
  /** @internal */
  readonly _context: Context;

  constructor(options: ClientOptions = {}) {
    const http = new HttpClient({
      apiKey: (options.apiKey ?? env("WELLFRIEND_API_KEY") ?? "").trim(),
      baseUrl: baseUrlOf(options.baseUrl ?? env("WELLFRIEND_BASE_URL") ?? DEFAULT_BASE_URL),
      timeout: options.timeout ?? 60_000,
      maxRetries: options.maxRetries ?? 2,
      fetch: options.fetch ?? globalThis.fetch.bind(globalThis),
      defaultHeaders: options.defaultHeaders ?? {},
      uploadThreshold: Math.min(DIRECT_UPLOAD_LIMIT, options.uploadThreshold ?? DIRECT_UPLOAD_LIMIT),
    });
    this._context = { http, waitTimeout: options.waitTimeout ?? 15 * 60_000 };
    Object.assign(this, createResources(http));
    this.tools = new Tools(this._context);
    this.documents = new Documents(this._context);
    this.documentOperations = new DocumentOperations(this._context);
    this.embedSessions = new EmbedSessions(http);
    this.workflows = new Workflows(this._context);
    this.webhooks = new Webhooks(http);
  }

  /** The base URL requests go to. */
  get baseUrl(): string {
    return this._context.http.config.baseUrl;
  }

  /**
   * Several tools on one file, run on the server: the file is uploaded once and each step reads the
   * previous step's output where it is stored. At most 10 steps.
   *
   * ```ts
   * await wf.pipeline([{ tool: "compress-pdf" }, { tool: "rotate-pdf", params: { angle: 90 } }]).run("in.pdf");
   * ```
   */
  pipeline(steps: readonly PipelineStep[]): Pipeline {
    return pipelineFor(this._context, steps);
  }

  /** The price of one tool run, before you send it. Free; needs no key. */
  quote<T extends ToolId>(toolId: T, params?: ToolParams[T], options?: QuoteOptions): Promise<Quote>;
  /** The price of a pipeline, before you send it. */
  quote(steps: readonly PipelineStep[], options?: QuoteOptions): Promise<Quote>;
  async quote(target: string | readonly PipelineStep[], paramsOrOptions?: object, maybeOptions?: QuoteOptions): Promise<Quote> {
    const options = (Array.isArray(target) ? paramsOrOptions : maybeOptions) as QuoteOptions | undefined;
    const file = options?.pages !== undefined || options?.sizeBytes !== undefined ? { file: { ...(options.pages !== undefined ? { pages: options.pages } : {}), ...(options.sizeBytes !== undefined ? { sizeBytes: options.sizeBytes } : {}) } } : {};
    const body = Array.isArray(target)
      ? { steps: (target as PipelineStep[]).map((step, index) => ({ id: `step-${index + 1}`, toolId: step.tool, ...(step.params ? { parameters: step.params } : {}) })), ...file }
      : { toolId: target, ...(paramsOrOptions && Object.keys(paramsOrOptions).length ? { parameters: paramsOrOptions } : {}), ...file };
    const result = (await this._context.http.request({ operationId: "pricing.quote", method: "POST", path: "/quote", body, auth: false, options })) as { quote: Quote };
    return result.quote;
  }
}

import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { OperationFailedError, WaitTimeoutError } from "./core/errors.js";
import { parseBody, sleep, type HttpClient } from "./core/http.js";
import { BinaryResponse, isDirectoryTarget, writeStream } from "./core/download.js";
import { extractZip } from "./core/zip.js";
import type { ProgressEvent } from "./core/uploads.js";
import type { RequestOptions } from "./core/types.js";
import type { OperationData, OutputData, Output, Usage, WorkflowRun } from "./models.js";

/** @internal */
export interface Context {
  http: HttpClient;
  waitTimeout: number;
}

export interface WaitOptions extends RequestOptions {
  /** How long to wait, in milliseconds. Default: the client's `waitTimeout` (15 minutes). */
  waitTimeout?: number;
  onProgress?: (event: ProgressEvent) => void;
}

const FINAL = new Set(["completed", "failed", "cancelled", "canceled"]);

/** Polls `read` with backoff from 0.5 s to 5 s until `done`, or raises WaitTimeoutError. @internal */
export async function poll<T>(id: string, read: () => Promise<T>, done: (value: T) => boolean, limitMs: number, signal?: AbortSignal, onPoll?: (value: T) => void): Promise<T> {
  const started = Date.now();
  for (let delay = 500; ; delay = Math.min(5_000, delay * 1.5)) {
    const value = await read();
    onPoll?.(value);
    if (done(value)) return value;
    if (Date.now() - started + delay > limitMs) throw new WaitTimeoutError(id, (Date.now() - started) / 1000);
    await sleep(delay, signal);
  }
}

async function getJson<T>(context: Context, path: string, options?: RequestOptions): Promise<T> {
  return (await parseBody(await context.http.send({ method: "GET", path, retryable: true, options }))) as T;
}

/** Reads an operation. @internal */
export async function readOperation(context: Context, id: string, options?: RequestOptions): Promise<OperationData> {
  return (await getJson<{ operation: OperationData }>(context, `/document-operations/${encodeURIComponent(id)}`, options)).operation;
}

/** Waits for an operation to finish and returns its result; raises OperationFailedError when it failed. @internal */
export async function waitForOperation(context: Context, id: string, options: WaitOptions = {}): Promise<ToolResult> {
  const data = await poll(
    id,
    () => readOperation(context, id, options),
    (operation) => FINAL.has(operation.state),
    options.waitTimeout ?? context.waitTimeout,
    options.signal,
    (operation) => options.onProgress?.({ phase: "process", loaded: 0, state: operation.state }),
  );
  return resultFor(context, data, options);
}

/** The result of a finished operation. @internal */
export async function resultFor(context: Context, data: OperationData, options?: RequestOptions, run?: WorkflowRun): Promise<ToolResult> {
  if (data.state !== "completed") {
    const cancelled = data.state === "cancelled" || data.state === "canceled";
    throw new OperationFailedError({
      code: data.errorCode ?? (cancelled ? "OPERATION_CANCELLED" : "OPERATION_FAILED"),
      message: data.errorMessage ?? (cancelled ? "The operation was cancelled." : "The operation failed."),
      operation: data,
      runId: run?.id,
    });
  }
  const listed = await getJson<{ outputs: OutputData[] }>(context, `/document-operations/${encodeURIComponent(data.id)}/outputs`, options);
  const outputs = (listed.outputs ?? []).map(toOutput);
  return new ToolResult(context, new Operation(context, data), outputs, run);
}

function toOutput(output: OutputData): Output {
  return {
    index: output.index,
    documentId: output.documentId ?? null,
    versionId: output.versionId ?? null,
    filename: output.name,
    contentType: output.mimeType,
    sizeBytes: Number(output.sizeBytes),
  };
}

/** A document operation (a tool run). `wait()` resumes waiting for its result. */
export class Operation {
  /** The operation as the API last returned it. */
  readonly data: OperationData;
  private readonly context: Context;

  /** @internal */
  constructor(context: Context, data: OperationData) {
    this.context = context;
    this.data = data;
  }

  /** `WF-JOB-...` */
  get id(): string { return this.data.id; }
  get toolId(): string { return this.data.toolId; }
  get state(): string { return this.data.state; }
  /** True once completed, failed or cancelled. */
  get done(): boolean { return FINAL.has(this.data.state); }
  get outputDocumentId(): string | undefined { return this.data.outputDocumentId; }
  get outputVersionId(): string | undefined { return this.data.outputVersionId; }

  /** Reads the operation again. */
  async refresh(options?: RequestOptions): Promise<Operation> {
    return new Operation(this.context, await readOperation(this.context, this.id, options));
  }

  /** Waits until the operation finishes and returns its result. */
  wait(options?: WaitOptions): Promise<ToolResult> {
    return waitForOperation(this.context, this.id, options);
  }

  toJSON(): OperationData {
    return this.data;
  }
}

/**
 * The result of a tool or pipeline run. `outputs` lists the output files: one for most tools, every
 * file of the archive for tools that write several files (split-pdf, pdf-to-images), with the archive
 * itself as `archive`.
 */
export class ToolResult {
  readonly operation: Operation;
  readonly outputs: Output[];
  /** The ZIP holding every output, when the tool wrote several files. */
  readonly archive: Output | undefined;
  /** What the run cost, when the API reports it. */
  readonly usage: Usage | undefined;
  /** The workflow run, for a pipeline. */
  readonly run: WorkflowRun | undefined;
  private readonly context: Context;

  /** @internal */
  constructor(context: Context, operation: Operation, outputs: Output[], run?: WorkflowRun) {
    this.context = context;
    this.operation = operation;
    const parts = outputs.filter((output) => output.index > 0);
    const whole = outputs.find((output) => output.index === 0);
    this.archive = parts.length ? whole : undefined;
    this.outputs = parts.length ? parts : whole ? [whole] : [];
    if (!this.outputs.length && operation.outputDocumentId && operation.outputVersionId) {
      const result = operation.data.result ?? {};
      this.outputs = [{ index: 0, documentId: operation.outputDocumentId, versionId: operation.outputVersionId, filename: String(result.fileName ?? "output"), contentType: String(result.mimeType ?? "application/octet-stream"), sizeBytes: Number(result.sizeBytes ?? 0) }];
    }
    const usage = operation.data.result?.usage as Usage | undefined;
    this.usage = usage && typeof usage === "object" ? usage : undefined;
    this.run = run;
  }

  /** The one output (or the archive when there are several). */
  get output(): Output {
    const output = this.archive ?? this.outputs[0];
    if (!output) throw new Error("The operation reported no output.");
    return output;
  }

  /** Downloads one output as a stream. Default: the output, or the archive when there are several. */
  async download(output: Output = this.output, options?: RequestOptions): Promise<BinaryResponse> {
    if (!output.documentId || !output.versionId) throw new Error(`Output ${output.index} (${output.filename}) is inside the archive; save the result to a directory to extract it.`);
    return this.context.http.download({
      operationId: "document-versions.download",
      method: "GET",
      path: `/documents/${encodeURIComponent(output.documentId)}/versions/${encodeURIComponent(output.versionId)}/content`,
      options,
    });
  }

  /**
   * Streams the result to disk and returns the paths written. With one output, `path` is the file
   * (or a directory to save it in under its own name). With several outputs, a directory (an existing
   * one, or a path ending in "/") receives every file; any other path receives the ZIP archive.
   */
  async save(path: string, options?: RequestOptions): Promise<string[]> {
    if (this.archive && (await isDirectoryTarget(path))) {
      const scratch = await mkdtemp(join(tmpdir(), "wellfriend-"));
      try {
        const zip = join(scratch, "outputs.zip");
        await writeStream((await this.download(this.archive, options)).stream(), zip);
        return await extractZip(zip, path);
      } finally {
        await rm(scratch, { recursive: true, force: true });
      }
    }
    const output = this.output;
    const target = (await isDirectoryTarget(path)) ? join(path, output.filename) : path;
    await writeStream((await this.download(output, options)).stream(), target);
    return [target];
  }

  /** The output's bytes in memory (the archive when there are several). Prefer `save` or `stream` for large files. */
  async bytes(options?: RequestOptions): Promise<Uint8Array> {
    return (await this.download(this.output, options)).bytes();
  }

  /** The output as text (for text, Markdown, JSON or HTML outputs). */
  async text(options?: RequestOptions): Promise<string> {
    return new TextDecoder().decode(await this.bytes(options));
  }

  /** The output as a web stream. */
  async stream(options?: RequestOptions): Promise<ReadableStream<Uint8Array>> {
    return (await this.download(this.output, options)).stream();
  }

  toJSON(): { operation: OperationData; outputs: Output[]; archive?: Output; usage?: Usage } {
    return { operation: this.operation.data, outputs: this.outputs, ...(this.archive ? { archive: this.archive } : {}), ...(this.usage ? { usage: this.usage } : {}) };
  }
}

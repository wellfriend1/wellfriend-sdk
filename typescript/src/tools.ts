import { randomUUID } from "node:crypto";
import { WellfriendError } from "./core/errors.js";
import { parseBody } from "./core/http.js";
import { resolveInput, type FileSource } from "./core/files.js";
import { uploadSource } from "./core/uploads.js";
import type { FileInput, RequestOptions } from "./core/types.js";
import { GeneratedTools, TOOL_CATALOG, type ToolId, type ToolParams } from "./generated/tools.js";
import { Operation, resultFor, waitForOperation, type Context, type ToolResult } from "./result.js";
import type { InlineAsset, ToolCallOptions, ToolSpec } from "./tool-types.js";
import type { DocumentRef } from "./core/types.js";
import type { OperationData } from "./models.js";

/** Stores an input (or reads a stored one) and returns the version reference a tool reads. @internal */
export async function storeInput(context: Context, input: FileInput, options: ToolCallOptions = {}): Promise<DocumentRef> {
  const source = await resolveInput(input, { filename: options.filename });
  if (source.kind === "document") return { documentId: source.documentId, ...(source.versionId ? { versionId: source.versionId } : {}) };
  try {
    const document = await uploadSource(context.http, source as FileSource, { ...requestOptions(options), idempotencyKey: undefined, onProgress: options.onProgress });
    return { documentId: document.id, ...(document.currentVersion?.id ? { versionId: document.currentVersion.id } : {}) };
  } finally {
    await source.cleanup();
  }
}

function requestOptions(options: RequestOptions): RequestOptions {
  const { timeout, maxRetries, signal, headers } = options;
  return { ...(timeout !== undefined ? { timeout } : {}), ...(maxRetries !== undefined ? { maxRetries } : {}), ...(signal ? { signal } : {}), ...(headers ? { headers } : {}) };
}

function isInlineAsset(value: unknown): value is InlineAsset {
  return typeof value === "object" && value !== null && "content" in value && "fileName" in value;
}

/** `wf.tools`: one method per tool, plus `run` for any tool id and `catalog` / `spec` for the options. */
export class Tools extends GeneratedTools {
  private readonly context: Context;

  /** @internal */
  constructor(context: Context) {
    super();
    this.context = context;
  }

  /** The tool catalog this SDK was built from. */
  get catalog(): Readonly<Record<ToolId, ToolSpec>> {
    return TOOL_CATALOG;
  }

  /** One tool's inputs, options and asset files. */
  spec(toolId: string): ToolSpec | undefined {
    return (TOOL_CATALOG as Record<string, ToolSpec>)[toolId];
  }

  run<T extends ToolId>(toolId: T, input: FileInput | FileInput[], params?: ToolParams[T], options?: ToolCallOptions<T> & { wait?: true }): Promise<ToolResult>;
  run<T extends ToolId>(toolId: T, input: FileInput | FileInput[], params: ToolParams[T] | undefined, options: ToolCallOptions<T> & { wait: false }): Promise<Operation>;
  run(toolId: string, input: FileInput | FileInput[], params?: Record<string, unknown>, options?: ToolCallOptions): Promise<ToolResult | Operation>;
  async run(toolId: string, input: FileInput | FileInput[], params?: object, options: ToolCallOptions = {}): Promise<ToolResult | Operation> {
    const inputs = Array.isArray(input) ? input : [input];
    const spec = this.spec(toolId);
    if (!inputs.length) throw new WellfriendError(`${toolId} needs an input file.`);
    if (spec && (inputs.length < spec.minInputs || inputs.length > spec.maxInputs)) {
      const range = spec.minInputs === spec.maxInputs ? `${spec.minInputs}` : `${spec.minInputs} to ${spec.maxInputs}`;
      throw new WellfriendError(`${toolId} takes ${range} input file${spec.maxInputs === 1 ? "" : "s"}; got ${inputs.length}.`);
    }
    const refs: DocumentRef[] = [];
    for (const item of inputs) refs.push(await storeInput(this.context, item, options));
    const assets: Record<string, unknown> = {};
    for (const [name, value] of Object.entries(options.assets ?? {})) {
      if (value === undefined) continue;
      const assetSpec = spec?.assets.find((asset) => asset.name === name);
      if (isInlineAsset(value)) {
        assets[name] = { content: typeof value.content === "string" ? value.content : Buffer.from(value.content).toString("base64"), fileName: value.fileName };
      } else if (assetSpec?.source === "inline") {
        const source = await resolveInput(value as FileInput);
        if (source.kind !== "file") throw new WellfriendError(`The ${name} asset must be file content.`);
        const bytes = await source.readRange(0, source.size);
        await source.cleanup();
        assets[name] = { content: Buffer.from(bytes).toString("base64"), fileName: source.filename };
      } else {
        assets[name] = await storeInput(this.context, value as FileInput, { ...options, filename: undefined });
      }
    }
    const [primary, ...rest] = refs;
    const body = {
      ...primary,
      toolId,
      parameters: params ?? {},
      idempotencyKey: options.idempotencyKey ?? randomUUID(),
      ...(rest.length ? { inputs: rest } : {}),
      ...(Object.keys(assets).length ? { assets } : {}),
    };
    const response = await this.context.http.send({
      method: "POST",
      path: "/document-operations",
      json: body,
      retryable: true,
      idempotencyKey: body.idempotencyKey,
      options: requestOptions(options),
    });
    const created = ((await parseBody(response)) as { operation: OperationData }).operation;
    const operation = new Operation(this.context, created);
    if (options.wait === false) return operation;
    if (operation.done) return resultFor(this.context, created, requestOptions(options));
    return waitForOperation(this.context, operation.id, { ...requestOptions(options), waitTimeout: options.waitTimeout, onProgress: options.onProgress });
  }
}


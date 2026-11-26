import { createHash, randomUUID } from "node:crypto";
import { OperationFailedError, WellfriendError } from "./core/errors.js";
import { parseBody } from "./core/http.js";
import type { FileInput, RequestOptions } from "./core/types.js";
import type { ToolId, ToolParams } from "./generated/tools.js";
import type { OperationData, Workflow, WorkflowGraph, WorkflowRun } from "./models.js";
import { Operation, poll, readOperation, resultFor, waitForOperation, type Context, type ToolResult, type WaitOptions } from "./result.js";
import { storeInput } from "./tools.js";
import type { ToolCallOptions } from "./tool-types.js";

/** The most steps one pipeline may have. */
export const MAX_PIPELINE_STEPS = 10;

/** One pipeline step: `{ tool, params? }`. */
export type PipelineStep =
  | { [K in ToolId]: { tool: K; params?: ToolParams[K] } }[ToolId]
  | { tool: string; params?: Record<string, unknown> };

interface NormalizedStep {
  toolId: string;
  parameters?: Record<string, unknown>;
}

function normalize(steps: readonly PipelineStep[]): NormalizedStep[] {
  if (!Array.isArray(steps) || steps.length === 0) throw new WellfriendError("A pipeline needs at least one step.");
  if (steps.length > MAX_PIPELINE_STEPS) throw new WellfriendError(`A pipeline has at most ${MAX_PIPELINE_STEPS} steps; got ${steps.length}.`);
  return steps.map((step, index) => {
    const toolId = step && typeof step === "object" ? step.tool : undefined;
    if (typeof toolId !== "string" || !toolId) throw new WellfriendError(`Pipeline step ${index + 1} must be { tool, params? }.`);
    const params = step.params as Record<string, unknown> | undefined;
    return params && Object.keys(params).length ? { toolId, parameters: params } : { toolId };
  });
}

/** JSON with object keys sorted at every level and no whitespace: the same bytes in every language. */
export function canonicalJson(value: unknown): string {
  if (Array.isArray(value)) return `[${value.map(canonicalJson).join(",")}]`;
  if (value && typeof value === "object") {
    return `{${Object.keys(value).sort().filter((key) => (value as Record<string, unknown>)[key] !== undefined).map((key) => `${JSON.stringify(key)}:${canonicalJson((value as Record<string, unknown>)[key])}`).join(",")}}`;
  }
  return JSON.stringify(value);
}

/** The first 12 hex characters of the SHA-256 of the canonical step list. */
export function stepsHash(steps: readonly PipelineStep[]): string {
  return createHash("sha256").update(canonicalJson(normalize(steps))).digest("hex").slice(0, 12);
}

/** What each step node reads and writes: the version to process, and the version it made. */
const STEP_INPUT = { documentId: "string", versionId: "string" };
const STEP_OUTPUT = { outputDocumentId: "string", outputVersionId: "string" };
const STEP_MAPPINGS = [{ from: "outputDocumentId", to: "documentId" }, { from: "outputVersionId", to: "versionId" }];

/**
 * The workflow graph of a step list: one document-operation node per step (`step-1` ... `step-N`), each reading
 * the version the previous step made, then a completion node `done`.
 */
export function pipelineGraph(steps: readonly PipelineStep[]): WorkflowGraph {
  const normalized = normalize(steps);
  const ids = normalized.map((_, index) => `step-${index + 1}`);
  return {
    schemaVersion: "wellfriend-workflow/v2",
    startNodeId: ids[0]!,
    nodes: [
      ...normalized.map((step, index) => ({
        id: ids[index]!,
        type: "action" as const,
        action: "document-operations.create",
        configuration: { toolId: step.toolId, ...(step.parameters ? { parameters: step.parameters } : {}) },
        input: STEP_INPUT,
        output: STEP_OUTPUT,
      })),
      { id: "done", type: "completion" as const },
    ],
    edges: [
      ...ids.slice(1).map((id, index) => ({ from: ids[index]!, to: id, mappings: STEP_MAPPINGS })),
      { from: ids.at(-1)!, to: "done" },
    ],
  };
}

/** Run states: PENDING, RUNNING and WAITING continue; these three are final. */
const RUN_FINAL = new Set(["SUCCEEDED", "FAILED", "CANCELLED"]);

export interface PipelineRunOptions extends ToolCallOptions {
  /** Wait for the result (default). `false` returns the last step's started `Operation`. */
  wait?: boolean;
}

/** A started workflow run. `wait()` resumes waiting for its result. */
export class PipelineRun {
  readonly data: WorkflowRun;
  private readonly context: Context;

  /** @internal */
  constructor(context: Context, data: WorkflowRun) {
    this.context = context;
    this.data = data;
  }

  get id(): string { return this.data.id; }
  get state(): string { return this.data.state; }

  /** Waits until the run finishes and returns the result of its last step. */
  wait(options?: WaitOptions): Promise<ToolResult> {
    return waitForRun(this.context, this.id, options);
  }

  toJSON(): WorkflowRun {
    return this.data;
  }
}

async function readRun(context: Context, id: string, options?: RequestOptions): Promise<WorkflowRun> {
  const response = await context.http.send({ method: "GET", path: `/workflow-runs/${encodeURIComponent(id)}`, retryable: true, options });
  return ((await parseBody(response)) as { run: WorkflowRun }).run;
}

/** Waits for a workflow run and returns the result of its last tool step. @internal */
export async function waitForRun(context: Context, id: string, options: WaitOptions = {}): Promise<ToolResult> {
  const run = await poll(id, () => readRun(context, id, options), (value) => RUN_FINAL.has(value.state), options.waitTimeout ?? context.waitTimeout, options.signal, (value) => options.onProgress?.({ phase: "process", loaded: 0, state: value.state }));
  // The step nodes are step-1 ... step-N; the result is the operation of the last one.
  const index = (nodeId: string) => Number(/^step-(\d+)$/.exec(nodeId)?.[1] ?? 0);
  const stepRuns = (run.steps ?? []).filter((step) => index(step.nodeId) > 0).sort((a, b) => index(a.nodeId) - index(b.nodeId));
  if (run.state !== "SUCCEEDED") {
    const failed = stepRuns.find((step) => step.state === "FAILED");
    const stepError = failed?.error as { code?: string; message?: string } | undefined;
    const output = failed?.output as { errorCode?: string; errorMessage?: string } | undefined;
    const code = run.error?.code ?? stepError?.code ?? output?.errorCode ?? `RUN_${run.state}`;
    const message = output?.errorMessage || run.error?.message || stepError?.message || (run.state === "CANCELLED" ? "The pipeline run was cancelled." : `The pipeline run failed${failed ? ` at ${failed.nodeId}` : ""}.`);
    throw new OperationFailedError({ code, message, runId: run.id });
  }
  // A run that succeeded names its result operation (beside outputDocumentId and outputVersionId);
  // otherwise it is the last step's operation, whose public view is that step's output.
  const named = (run.output as { operationId?: unknown } | null | undefined)?.operationId;
  const operationId = (typeof named === "string" && named) || (stepRuns.at(-1)?.output as { id?: string } | undefined)?.id;
  if (!operationId) throw new OperationFailedError({ code: "RUN_OUTPUT_MISSING", message: "The pipeline run finished without an output.", runId: run.id });
  const operation: OperationData = await readOperation(context, operationId, options);
  return resultFor(context, operation, options, run);
}

/** A reusable workflow of tool steps. `run(input)` behaves like a tool call. */
export class DefinedWorkflow {
  readonly name: string;
  readonly steps: readonly PipelineStep[];
  private readonly context: Context;
  private readonly key: string;
  private workflow: Promise<Workflow> | undefined;

  /** @internal */
  constructor(context: Context, name: string, steps: readonly PipelineStep[], key: string) {
    normalize(steps);
    this.context = context;
    this.name = name;
    this.steps = steps;
    this.key = key;
  }

  /** Creates and publishes the workflow on first use; later calls reuse it. */
  ensure(options?: RequestOptions): Promise<Workflow> {
    this.workflow ??= this.create(options).catch((error) => {
      this.workflow = undefined;
      throw error;
    });
    return this.workflow;
  }

  private async create(options?: RequestOptions): Promise<Workflow> {
    const json = async <T>(method: string, path: string, body: unknown, idempotencyKey?: string): Promise<T> =>
      (await parseBody(await this.context.http.send({ method, path, json: body, retryable: true, idempotencyKey, options }))) as T;
    // The idempotency key is derived from the steps, so the same step list always finds the same workflow.
    const created = await json<{ workflow: Workflow }>("POST", "/workflows", { name: this.name, graph: pipelineGraph(this.steps), trigger: { type: "manual" }, idempotencyKey: this.key }, this.key);
    if (created.workflow.status === "PUBLISHED") return created.workflow;
    return (await json<{ workflow: Workflow }>("POST", `/workflows/${encodeURIComponent(created.workflow.id)}/publish`, {})).workflow;
  }

  /** Runs the steps on `input` and returns the last step's result (or the started run with `wait: false`). */
  run(input: FileInput, options?: PipelineRunOptions & { wait?: true }): Promise<ToolResult>;
  run(input: FileInput, options: PipelineRunOptions & { wait: false }): Promise<PipelineRun>;
  async run(input: FileInput, options: PipelineRunOptions = {}): Promise<ToolResult | PipelineRun> {
    const workflow = await this.ensure(options);
    const source = await storeInput(this.context, input, options);
    const idempotencyKey = options.idempotencyKey ?? randomUUID();
    const response = await this.context.http.send({
      method: "POST",
      path: `/workflows/${encodeURIComponent(workflow.id)}/runs`,
      json: { input: source, idempotencyKey },
      retryable: true,
      idempotencyKey,
      options,
    });
    const run = new PipelineRun(this.context, ((await parseBody(response)) as { run: WorkflowRun }).run);
    if (options.wait === false) return run;
    return run.wait(options);
  }
}

/**
 * Several tools on one file, run on the server. The input is uploaded once; step 1 is an operation on it,
 * and each later step is created at once with `source: { operationId: <previous step> }`, so the server
 * queues it when the step before completes (a failed step fails the rest with SOURCE_FAILED and gives
 * their request units back). The SDK waits on the last operation only.
 */
export class Pipeline {
  readonly steps: readonly PipelineStep[];
  private readonly context: Context;

  /** @internal */
  constructor(context: Context, steps: readonly PipelineStep[]) {
    normalize(steps);
    this.context = context;
    this.steps = steps;
  }

  /** Runs the steps on `input` and returns the last step's result (or its started `Operation` with `wait: false`). */
  run(input: FileInput, options?: PipelineRunOptions & { wait?: true }): Promise<ToolResult>;
  run(input: FileInput, options: PipelineRunOptions & { wait: false }): Promise<Operation>;
  async run(input: FileInput, options: PipelineRunOptions = {}): Promise<ToolResult | Operation> {
    const steps = normalize(this.steps);
    const source = await storeInput(this.context, input, options);
    // One key for the run; each step's key is derived from it, so a retried pipeline creates nothing twice.
    const runKey = options.idempotencyKey ?? randomUUID();
    const created: OperationData[] = [];
    for (const [index, step] of steps.entries()) {
      const idempotencyKey = `${runKey}:step-${index + 1}`;
      const from = index === 0 ? source : { source: { operationId: created[index - 1]!.id } };
      const response = await this.context.http.send({
        method: "POST",
        path: "/document-operations",
        json: { ...from, toolId: step.toolId, parameters: step.parameters ?? {}, idempotencyKey },
        retryable: true,
        idempotencyKey,
        options: { ...(options.timeout !== undefined ? { timeout: options.timeout } : {}), ...(options.maxRetries !== undefined ? { maxRetries: options.maxRetries } : {}), ...(options.signal ? { signal: options.signal } : {}), ...(options.headers ? { headers: options.headers } : {}) },
      });
      created.push(((await parseBody(response)) as { operation: OperationData }).operation);
    }
    const last = created.at(-1)!;
    if (options.wait === false) return new Operation(this.context, last);
    try {
      return await waitForOperation(this.context, last.id, { ...options, waitTimeout: options.waitTimeout });
    } catch (error) {
      throw await this.namedFailure(error, created, steps);
    }
  }

  /** Names the step that failed: the first one that did not complete. */
  private async namedFailure(error: unknown, created: OperationData[], steps: NormalizedStep[]): Promise<unknown> {
    if (!(error instanceof OperationFailedError)) return error;
    for (const [index, operation] of created.entries()) {
      const current = index === created.length - 1 && error.operation ? error.operation : await readOperation(this.context, operation.id).catch(() => operation);
      if (current.state === "failed" || current.state === "cancelled" || current.state === "canceled") {
        if (index < created.length - 1 && (current.errorCode === "SOURCE_FAILED" || current.errorCode === "SOURCE_CANCELED")) continue;
        return new OperationFailedError({
          code: current.errorCode ?? error.code,
          message: `Step ${index + 1} (${steps[index]!.toolId}) ${current.state === "failed" ? "failed" : "was cancelled"}: ${current.errorMessage ?? error.message}`,
          operation: current,
        });
      }
    }
    return error;
  }
}

/** The pipeline of a step list. @internal */
export function pipelineFor(context: Context, steps: readonly PipelineStep[]): Pipeline {
  return new Pipeline(context, steps);
}

/** A named workflow of steps; its key changes when the name or the steps change. @internal */
export function defineWorkflow(context: Context, name: string, steps: readonly PipelineStep[]): DefinedWorkflow {
  const key = `sdk-workflow-${createHash("sha256").update(canonicalJson({ name, steps: normalize(steps) })).digest("hex").slice(0, 12)}`;
  return new DefinedWorkflow(context, name, steps, key);
}

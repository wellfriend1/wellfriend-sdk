#!/usr/bin/env node
// The `wellfriend` command: every tool, pipelines, documents, operations, webhooks and any API call.
import { randomUUID } from "node:crypto";
import { readFileSync } from "node:fs";
import { mkdir, readFile, rm, writeFile, chmod } from "node:fs/promises";
import { homedir } from "node:os";
import { extname, join } from "node:path";
import { createInterface } from "node:readline";
import { Wellfriend } from "../client.js";
import { APIError, AuthenticationError, OperationFailedError, WaitTimeoutError, WebhookVerificationError, WellfriendError } from "../core/errors.js";
import { extensionOf, inputStem } from "../core/files.js";
import type { ProgressEvent } from "../core/uploads.js";
import { parseBody } from "../core/http.js";
import { TOOL_CATALOG, TOOL_IDS } from "../generated/tools.js";
import type { Operation, ToolResult } from "../result.js";
import type { PipelineStep } from "../pipeline.js";
import type { ToolSpec } from "../tool-types.js";
import { verifyWebhook } from "../webhooks.js";
import { VERSION } from "../version.js";

const EXIT = { ok: 0, failure: 1, usage: 2, auth: 3 } as const;

class UsageError extends Error {}

// ---------------------------------------------------------------- arguments
interface Parsed {
  positionals: string[];
  flags: Map<string, string[]>;
}

const BOOLEAN_FLAGS = new Set(["json", "quiet", "help", "version", "all", "no-wait", "no-download", "stdin"]);
const SHORT: Record<string, string> = { o: "output", h: "help", V: "version", q: "quiet", p: "param", d: "data" };

function parse(argv: string[]): Parsed {
  const positionals: string[] = [];
  const flags = new Map<string, string[]>();
  const add = (name: string, value: string) => flags.set(name, [...(flags.get(name) ?? []), value]);
  for (let index = 0; index < argv.length; index++) {
    const arg = argv[index]!;
    if (arg === "--") { positionals.push(...argv.slice(index + 1)); break; }
    let name: string | undefined;
    let value: string | undefined;
    if (arg.startsWith("--")) {
      const eq = arg.indexOf("=");
      name = eq > 0 ? arg.slice(2, eq) : arg.slice(2);
      if (eq > 0) value = arg.slice(eq + 1);
    } else if (/^-[A-Za-z]$/.test(arg)) {
      name = SHORT[arg[1]!];
      if (!name) throw new UsageError(`Unknown option ${arg}.`);
    } else {
      positionals.push(arg);
      continue;
    }
    if (name === "out") name = "output"; // --out is an alias of --output
    if (BOOLEAN_FLAGS.has(name)) { add(name, value ?? "true"); continue; }
    if (value === undefined) {
      value = argv[++index];
      if (value === undefined) throw new UsageError(`--${name} needs a value.`);
    }
    // --param and --step keep their order relative to each other (a --param belongs to the --step before it).
    if (name === "param" || name === "params" || name === "step") add("sequence", `${name}\u0000${value}`);
    add(name, value);
  }
  return { positionals, flags };
}

const flag = (parsed: Parsed, name: string): string | undefined => parsed.flags.get(name)?.at(-1);
const has = (parsed: Parsed, name: string): boolean => parsed.flags.has(name);

// ---------------------------------------------------------------- config (login)
function configDir(): string {
  if (process.env.WELLFRIEND_CONFIG_DIR) return process.env.WELLFRIEND_CONFIG_DIR;
  if (process.platform === "win32") return join(process.env.APPDATA ?? join(homedir(), "AppData", "Roaming"), "wellfriend");
  if (process.platform === "darwin") return join(homedir(), "Library", "Application Support", "wellfriend");
  return join(process.env.XDG_CONFIG_HOME ?? join(homedir(), ".config"), "wellfriend");
}
const configFile = () => join(configDir(), "config.json");

function storedKey(): string | undefined {
  try {
    const config = JSON.parse(readFileSync(configFile(), "utf8")) as { apiKey?: string };
    return config.apiKey || undefined;
  } catch {
    return undefined;
  }
}

// ---------------------------------------------------------------- output helpers
interface Io {
  json: boolean;
  quiet: boolean;
  out: (text: string) => void;
  err: (text: string) => void;
}

function print(io: Io, value: unknown, human?: () => string): void {
  if (io.json || !human) io.out(JSON.stringify(value, null, 2));
  else io.out(human());
}

function progress(io: Io): (event: ProgressEvent) => void {
  let lastState = "";
  return (event) => {
    if (io.quiet || io.json) return;
    if (event.phase === "upload" && event.total && event.loaded === event.total) io.err(`Uploaded ${size(event.total)}.`);
    else if (event.phase === "process" && event.state && event.state !== lastState) io.err(`Processing: ${event.state}`);
    lastState = event.state ?? lastState;
  };
}

function size(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}

/** Coerces a --param value with the tool's option type. */
function coerce(spec: ToolSpec | undefined, name: string, raw: string): unknown {
  const option = spec?.options.find((item) => item.name === name);
  const type = option?.type;
  if (type === "number") {
    const number = Number(raw);
    if (!Number.isFinite(number)) throw new UsageError(`${name} must be a number.`);
    return number;
  }
  if (type === "boolean" || (type === "enum" && option?.choices?.every((choice) => typeof choice === "boolean"))) {
    if (!/^(true|false|1|0|yes|no)$/i.test(raw)) throw new UsageError(`${name} must be true or false.`);
    return /^(true|1|yes)$/i.test(raw);
  }
  if (type === "array" || (!type && /^[[{]/.test(raw))) {
    try { return JSON.parse(raw); } catch { throw new UsageError(`${name} must be JSON.`); }
  }
  if (!type && /^-?\d+(\.\d+)?$/.test(raw)) return Number(raw);
  if (!type && /^(true|false)$/.test(raw)) return raw === "true";
  return raw;
}

function paramPairs(spec: ToolSpec | undefined, values: string[]): Record<string, unknown> {
  const params: Record<string, unknown> = {};
  for (const pair of values) {
    const eq = pair.indexOf("=");
    if (eq <= 0) throw new UsageError(`--param takes name=value; got "${pair}".`);
    const name = pair.slice(0, eq);
    params[name] = coerce(spec, name, pair.slice(eq + 1));
  }
  return params;
}

function toolParams(parsed: Parsed, toolId: string): Record<string, unknown> {
  const spec = (TOOL_CATALOG as Record<string, ToolSpec>)[toolId];
  const params = paramPairs(spec, parsed.flags.get("param") ?? []);
  const json = flag(parsed, "params");
  if (json) {
    try { Object.assign(params, JSON.parse(json)); } catch { throw new UsageError("--params must be a JSON object."); }
  }
  return params;
}

async function saveResult(io: Io, result: ToolResult, inputs: string[], toolId: string, output: string | undefined): Promise<string[]> {
  let target = output;
  if (target === "-") {
    if (process.stdout.isTTY) throw new UsageError("Refusing to write a file to the terminal; pass -o <file>.");
    const bytes = await result.bytes();
    process.stdout.write(bytes);
    return ["-"];
  }
  if (!target) {
    const out = result.output;
    const ext = extname(out.filename) || extensionOf(out.contentType) || "";
    target = `${inputStem(inputs[0] ?? "output")}-${toolId}${ext}`;
  }
  const saved = await result.save(target);
  if (!io.quiet && !io.json) for (const path of saved) io.err(`Saved ${path}`);
  return saved;
}

// ---------------------------------------------------------------- help
const MAIN_HELP = `Wellfriend command line ${VERSION}

Usage: wellfriend <command> [options]

Tools
  <tool> <input...> [-o out] [--param name=value ...]   Run a tool, e.g. wellfriend compress-pdf in.pdf -o out.pdf
  run <toolId> <input...> [...]                          The same, for any tool id
  tools [toolId]                                         List the tools, or show one tool's options
  pipeline <input> --step <tool> [--param k=v] ... [-o out]
  quote <toolId> [--param k=v] [--pages N] | quote --step <tool> ...

Resources
  documents list [--limit N] [--all] [--query text] | get <id> | download <id> [-o file] [--version id]
  operations get <id> | wait <id> [-o out]
  webhooks verify --secret whsec_... [--header "webhook-id: ..."] [--payload file]
  api <METHOD> <path> [--data json] [--query k=v]        Any other endpoint

Account
  login | logout | whoami     The key comes from WELLFRIEND_API_KEY, else the key stored by login

Options
  --json             Machine-readable output
  -q, --quiet        No progress on stderr
  --base-url URL     Default: WELLFRIEND_BASE_URL, then https://wellfriend.dev/api/v2
  --timeout SECONDS  Per-request timeout (default 60)
  -h, --help         Help for any command
  -V, --version      Print the version

Exit codes: 0 ok, 1 API or operation failure, 2 usage error, 3 authentication error.
`;

const COMMAND_HELP: Record<string, string> = {
  run: "Usage: wellfriend run <toolId> <input...> [-o out] [--param name=value ...] [--params json] [--asset name=path] [--no-wait] [--no-download]\n\nRuns any tool. Inputs are paths or stored document ids (doc_...). Binary results go to -o (default <input>-<tool>.<ext>); a directory receives every file of a multi-file result. --no-download keeps the result on the server and prints its document id.\n",
  pipeline: "Usage: wellfriend pipeline <input> --step <tool> [--param name=value ... | --params json] --step <tool> ... [-o out]\n\nRuns up to 10 tools in order on the server. Each --param or --params belongs to the --step before it.\n",
  quote: "Usage: wellfriend quote <toolId> [--param name=value ...] [--pages N] [--size BYTES]\n       wellfriend quote --step <tool> [--param ...] --step <tool> ... [--pages N]\n\nPrints what a run would cost (request units and credits). Needs no key.\n",
  documents: "Usage: wellfriend documents list [--limit N] [--all] [--query text]\n       wellfriend documents get <documentId>\n       wellfriend documents download <documentId> [-o file] [--version versionId]\n",
  operations: "Usage: wellfriend operations get <operationId>\n       wellfriend operations wait <operationId> [-o out]\n",
  webhooks: "Usage: wellfriend webhooks verify --secret whsec_... [--secret ...] [--header \"name: value\" ...] [--id ID --timestamp TS --signature SIG] [--payload file]\n\nVerifies a delivery's signature (the raw body comes from --payload or stdin) and prints the event. Exit code 1 when it does not verify.\n",
  api: "Usage: wellfriend api <METHOD> <path> [--data json|@file] [--query name=value ...] [--idempotency-key KEY] [-o file]\n\nCalls any endpoint under the base URL, e.g. wellfriend api GET /usage. A write gets an Idempotency-Key (a new one unless you give yours) and is retried safely. A file answer goes to -o.\n",
  login: "Usage: wellfriend login\n\nReads the key from stdin or a prompt, checks it and stores it in your config directory (readable only by you). Do not pass secrets through command arguments.\n",
  logout: "Usage: wellfriend logout\n\nRemoves the stored key.\n",
  whoami: "Usage: wellfriend whoami\n\nShows which key is in use and the account's usage this period.\n",
  tools: "Usage: wellfriend tools [toolId]\n",
};

function toolHelp(toolId: string): string {
  const spec = (TOOL_CATALOG as Record<string, ToolSpec>)[toolId];
  if (!spec) return `Usage: wellfriend ${toolId} <input...> [-o out] [--param name=value ...]\n`;
  const inputs = spec.minInputs === spec.maxInputs ? `${spec.minInputs}` : `${spec.minInputs} to ${spec.maxInputs}`;
  const lines = [`${spec.name} (${toolId}): ${spec.description}`, "", `Usage: wellfriend ${toolId} <input${spec.maxInputs > 1 ? "..." : ""}> [-o out] [--param name=value ...]`, "", `Inputs: ${inputs} file${spec.maxInputs === 1 ? "" : "s"} of ${spec.extensions.join(" ") || spec.accepts.join(", ")}`];
  if (spec.options.length) {
    lines.push("", "Parameters:");
    for (const option of spec.options) {
      const values = option.choices ? option.choices.join("|") : option.type + (option.min !== undefined || option.max !== undefined ? ` ${option.min ?? ""}..${option.max ?? ""}` : "");
      const extra = [option.default !== undefined ? `default ${String(option.default)}` : "", option.when ? `when ${option.when.field}=${option.when.values.join("|")}` : "", option.required && !option.when ? "required" : ""].filter(Boolean).join(", ");
      lines.push(`  ${option.name.padEnd(24)} ${values}${extra ? ` (${extra})` : ""}`, ...(option.description ? [`  ${"".padEnd(24)} ${option.description}`] : []));
    }
  }
  if (spec.assets.length) {
    lines.push("", "Asset files (--asset name=path):");
    for (const asset of spec.assets) lines.push(`  ${asset.name.padEnd(24)} ${asset.required ? "required" : "optional"}${asset.when ? `, when ${asset.when.field}=${asset.when.values.join("|")}` : ""}`);
  }
  return lines.join("\n") + "\n";
}

// ---------------------------------------------------------------- commands
async function readStdin(): Promise<Buffer> {
  const chunks: Buffer[] = [];
  for await (const chunk of process.stdin) chunks.push(chunk as Buffer);
  return Buffer.concat(chunks);
}

function client(parsed: Parsed): Wellfriend {
  const timeout = flag(parsed, "timeout");
  const retries = flag(parsed, "max-retries");
  return new Wellfriend({
    apiKey: (process.env.WELLFRIEND_API_KEY || undefined) ?? storedKey(),
    baseUrl: flag(parsed, "base-url"),
    ...(timeout ? { timeout: Number(timeout) * 1000 } : {}),
    ...(retries ? { maxRetries: Number(retries) } : {}),
  });
}

async function runTool(io: Io, parsed: Parsed, toolId: string, inputs: string[]): Promise<number> {
  if (!inputs.length) throw new UsageError(`wellfriend ${toolId} needs an input file. See wellfriend ${toolId} --help.`);
  const wf = client(parsed);
  const assets: Record<string, string> = {};
  for (const pair of parsed.flags.get("asset") ?? []) {
    const eq = pair.indexOf("=");
    if (eq <= 0) throw new UsageError(`--asset takes name=path; got "${pair}".`);
    assets[pair.slice(0, eq)] = pair.slice(eq + 1);
  }
  const options = { onProgress: progress(io), ...(Object.keys(assets).length ? { assets } : {}) };
  const params = toolParams(parsed, toolId);
  if (has(parsed, "no-wait")) {
    const operation = (await wf.tools.run(toolId, inputs.length === 1 ? inputs[0]! : inputs, params, { ...options, wait: false })) as Operation;
    print(io, operation.toJSON(), () => `Started ${operation.id} (${operation.state}). Wait with: wellfriend operations wait ${operation.id} -o <file>`);
    return EXIT.ok;
  }
  const result = (await wf.tools.run(toolId, inputs.length === 1 ? inputs[0]! : inputs, params, options)) as ToolResult;
  if (has(parsed, "no-download")) {
    print(io, result.toJSON(), () => result.outputs.map((output) => `${output.filename}: ${output.documentId ?? "in the archive"} ${output.versionId ?? ""}`).join("\n"));
    return EXIT.ok;
  }
  const saved = await saveResult(io, result, inputs, toolId, flag(parsed, "output"));
  print(io, { ...result.toJSON(), saved }, () => summary(result, saved));
  return EXIT.ok;
}

function summary(result: ToolResult, saved: string[]): string {
  const meta = (result.operation.data.result?.metadata ?? {}) as Record<string, unknown>;
  const saving = typeof meta.savedPercent === "number" ? `, ${meta.savedPercent}% smaller` : "";
  if (saved.length === 1 && saved[0] !== "-") return `${saved[0]} (${size(result.output.sizeBytes)}${saving})`;
  return saved.join("\n");
}

function pipelineSteps(parsed: Parsed): PipelineStep[] {
  const steps: Array<{ tool: string; params?: Record<string, unknown> }> = [];
  for (const entry of parsed.flags.get("sequence") ?? []) {
    const [kind, value] = entry.split("\u0000") as [string, string];
    if (kind === "step") steps.push({ tool: value });
    else {
      const step = steps.at(-1);
      if (!step) throw new UsageError(`--${kind} must follow the --step it belongs to.`);
      const spec = (TOOL_CATALOG as Record<string, ToolSpec>)[step.tool];
      let extra: Record<string, unknown>;
      if (kind === "params") {
        try { extra = JSON.parse(value) as Record<string, unknown>; } catch { throw new UsageError("--params must be a JSON object."); }
      } else extra = paramPairs(spec, [value]);
      step.params = { ...step.params, ...extra };
    }
  }
  if (!steps.length) throw new UsageError("Give at least one --step <tool>.");
  return steps as PipelineStep[];
}

async function login(io: Io, parsed: Parsed): Promise<number> {
  if (has(parsed, "key") || has(parsed, "api-key")) throw new UsageError("Do not pass secrets through command arguments: pipe the key on stdin or type it at the prompt.");
  let key: string | undefined;
  {
    if (!process.stdin.isTTY) key = (await readStdin()).toString("utf8").trim();
    else {
      const rl = createInterface({ input: process.stdin, output: process.stderr, terminal: true });
      key = await new Promise<string>((resolve) => {
        (rl as unknown as { _writeToOutput: (text: string) => void })._writeToOutput = (text: string) => { if (text.includes("API key")) process.stderr.write(text); };
        rl.question("API key (from https://wellfriend.dev/dashboard/developer-api/keys): ", (answer) => { rl.close(); process.stderr.write("\n"); resolve(answer.trim()); });
      });
    }
  }
  if (!key) throw new UsageError("No key given.");
  const wf = new Wellfriend({ apiKey: key, baseUrl: flag(parsed, "base-url") });
  await wf.usage.get();
  await mkdir(configDir(), { recursive: true, mode: 0o700 });
  await writeFile(configFile(), JSON.stringify({ apiKey: key }, null, 2) + "\n", { mode: 0o600 });
  await chmod(configFile(), 0o600).catch(() => undefined);
  print(io, { stored: configFile(), environment: key.includes("_test_") ? "test" : "live" }, () => `Logged in. The key is stored in ${configFile()}.`);
  return EXIT.ok;
}

async function main(argv: string[]): Promise<number> {
  const parsed = parse(argv);
  const io: Io = { json: has(parsed, "json"), quiet: has(parsed, "quiet"), out: (text) => process.stdout.write(text + "\n"), err: (text) => process.stderr.write(text + "\n") };
  const [command, ...rest] = parsed.positionals;
  if (has(parsed, "version") && !command) { io.out(VERSION); return EXIT.ok; }
  if (!command) { io.out(MAIN_HELP); return has(parsed, "help") ? EXIT.ok : EXIT.ok; }
  const isTool = (TOOL_IDS as readonly string[]).includes(command);
  if (has(parsed, "help")) {
    if (isTool) io.out(toolHelp(command));
    else if (command === "run" && rest[0]) io.out(toolHelp(rest[0]));
    else if (COMMAND_HELP[command]) io.out(COMMAND_HELP[command]!);
    else if (command === "help") io.out(rest[0] ? (COMMAND_HELP[rest[0]] ?? toolHelp(rest[0])) : MAIN_HELP);
    else throw new UsageError(`Unknown command "${command}". Run wellfriend --help.`);
    return EXIT.ok;
  }
  if (command === "help") { io.out(rest[0] ? (COMMAND_HELP[rest[0]] ?? toolHelp(rest[0])) : MAIN_HELP); return EXIT.ok; }
  if (isTool) return runTool(io, parsed, command, rest);
  switch (command) {
    case "run": {
      const [toolId, ...inputs] = rest;
      if (!toolId) throw new UsageError("wellfriend run needs a tool id. See wellfriend tools.");
      return runTool(io, parsed, toolId, inputs);
    }
    case "tools": {
      if (rest[0]) { io.out(toolHelp(rest[0])); return EXIT.ok; }
      print(io, TOOL_CATALOG, () => (TOOL_IDS as readonly string[]).map((id) => `${id.padEnd(22)} ${(TOOL_CATALOG as Record<string, ToolSpec>)[id]!.description}`).join("\n"));
      return EXIT.ok;
    }
    case "pipeline": {
      const [input, ...extra] = rest;
      if (!input || extra.length) throw new UsageError("wellfriend pipeline takes one input file. See wellfriend pipeline --help.");
      const steps = pipelineSteps(parsed);
      const result = await client(parsed).pipeline(steps).run(input, { onProgress: progress(io) });
      const saved = await saveResult(io, result, [input], steps.at(-1)!.tool, flag(parsed, "output"));
      print(io, { ...result.toJSON(), runId: result.run?.id, saved }, () => summary(result, saved));
      return EXIT.ok;
    }
    case "quote": {
      const pages = flag(parsed, "pages");
      const bytes = flag(parsed, "size");
      const options = { ...(pages ? { pages: Number(pages) } : {}), ...(bytes ? { sizeBytes: Number(bytes) } : {}) };
      const wf = client(parsed);
      const quote = parsed.flags.has("step") ? await wf.quote(pipelineSteps(parsed), options) : rest[0] ? await wf.quote(rest[0] as never, toolParams(parsed, rest[0]) as never, options) : (() => { throw new UsageError("wellfriend quote needs a tool id or --step."); })();
      print(io, quote, () => `${quote.requestUnits} request unit${quote.requestUnits === 1 ? "" : "s"}, ${quote.credits} credit${quote.credits === 1 ? "" : "s"} (with upload and download: ${quote.withTransfers.requestUnits} request units)`);
      return EXIT.ok;
    }
    case "documents": {
      const wf = client(parsed);
      const [action, id] = rest;
      if (action === "list") {
        const limit = Number(flag(parsed, "limit") ?? 20);
        const page = wf.documents.list({ limit: Math.min(100, limit), ...(flag(parsed, "query") ? { q: flag(parsed, "query") } : {}) });
        const items = has(parsed, "all") ? await page.toArray() : (await page).items;
        print(io, items, () => items.map((doc) => `${doc.id}  ${String(doc.currentVersion?.mimeType ?? "").padEnd(16)} ${doc.title}`).join("\n") || "No documents.");
        return EXIT.ok;
      }
      if (action === "get" && id) {
        const { document } = await wf.documents.get(id);
        print(io, document, () => `${document.id}  ${document.title}\n  version ${document.currentVersion?.id ?? "-"} (${document.currentVersion?.mimeType ?? "-"}, ${size(Number(document.currentVersion?.sizeBytes ?? 0))})`);
        return EXIT.ok;
      }
      if (action === "download" && id) {
        const file = await wf.documents.download(id, { ...(flag(parsed, "version") ? { versionId: flag(parsed, "version")! } : {}) });
        const output = flag(parsed, "output");
        if (!output && process.stdout.isTTY) {
          const path = await file.save(".", `${id}${extensionOf(file.contentType)}`);
          print(io, { saved: [path] }, () => `Saved ${path}`);
        } else if (!output || output === "-") {
          if (process.stdout.isTTY) throw new UsageError("Refusing to write a file to the terminal; pass -o <file>.");
          process.stdout.write(await file.bytes());
        } else {
          const path = await file.save(output, `${id}${extensionOf(file.contentType)}`);
          print(io, { saved: [path] }, () => `Saved ${path}`);
        }
        return EXIT.ok;
      }
      throw new UsageError(COMMAND_HELP.documents!);
    }
    case "operations": {
      const wf = client(parsed);
      const [action, id] = rest;
      if (action === "get" && id) {
        const { operation } = await wf.documentOperations.get(id);
        print(io, operation, () => `${operation.id}  ${operation.toolId}  ${operation.state}${operation.outputDocumentId ? `  output ${operation.outputDocumentId}/${operation.outputVersionId}` : ""}${operation.errorCode ? `  ${operation.errorCode}: ${operation.errorMessage ?? ""}` : ""}`);
        return EXIT.ok;
      }
      if (action === "wait" && id) {
        const result = await wf.documentOperations.wait(id, { onProgress: progress(io) });
        const output = flag(parsed, "output");
        const saved = output ? await result.save(output) : [];
        print(io, { ...result.toJSON(), saved }, () => (saved.length ? summary(result, saved) : `${result.operation.id} completed: ${result.outputs.map((item) => `${item.filename} (${item.documentId ?? "in archive"})`).join(", ")}`));
        return EXIT.ok;
      }
      throw new UsageError(COMMAND_HELP.operations!);
    }
    case "webhooks": {
      if (rest[0] !== "verify") throw new UsageError(COMMAND_HELP.webhooks!);
      const secrets = parsed.flags.get("secret") ?? (process.env.WELLFRIEND_WEBHOOK_SECRET ? [process.env.WELLFRIEND_WEBHOOK_SECRET] : []);
      if (!secrets.length) throw new UsageError("Give --secret (or set WELLFRIEND_WEBHOOK_SECRET).");
      const headers: Record<string, string> = {};
      for (const line of parsed.flags.get("header") ?? []) {
        const colon = line.indexOf(":");
        if (colon <= 0) throw new UsageError(`--header takes "name: value"; got "${line}".`);
        headers[line.slice(0, colon).trim().toLowerCase()] = line.slice(colon + 1).trim();
      }
      if (flag(parsed, "id")) headers["webhook-id"] = flag(parsed, "id")!;
      if (flag(parsed, "timestamp")) headers["webhook-timestamp"] = flag(parsed, "timestamp")!;
      if (flag(parsed, "signature")) headers["webhook-signature"] = flag(parsed, "signature")!;
      const payloadFile = flag(parsed, "payload");
      const payload = payloadFile && payloadFile !== "-" ? await readFile(payloadFile) : await readStdin();
      const event = verifyWebhook(payload, headers, secrets);
      print(io, event, () => `Verified ${event.type} (${event.id})`);
      return EXIT.ok;
    }
    case "api": {
      const [method, path] = rest;
      if (!method || !path) throw new UsageError(COMMAND_HELP.api!);
      // The key only ever goes to the configured base URL: a full URL to another host is refused.
      if (/^[a-z][a-z0-9+.-]*:/i.test(path) || path.startsWith("//")) throw new UsageError("wellfriend api takes a path under the base URL (for example /usage), not a full URL.");
      const wf = client(parsed);
      let body: unknown;
      const data = flag(parsed, "data");
      if (data) {
        const text = data.startsWith("@") ? await readFile(data.slice(1), "utf8") : data;
        try { body = JSON.parse(text); } catch { throw new UsageError("--data must be JSON (or @file)."); }
      }
      const query: Record<string, string> = {};
      for (const pair of parsed.flags.get("query") ?? []) {
        const eq = pair.indexOf("=");
        if (eq <= 0) throw new UsageError(`--query takes name=value; got "${pair}".`);
        query[pair.slice(0, eq)] = pair.slice(eq + 1);
      }
      const verb = method.toUpperCase();
      const write = verb !== "GET" && verb !== "HEAD";
      // A write carries an idempotency key (yours, or a new one), so it is safe to retry.
      const idempotencyKey = write ? (flag(parsed, "idempotency-key") ?? randomUUID()) : undefined;
      const response = await wf._context.http.send({
        method: verb,
        path: path.replace(/^\/?api\/v2(?=\/|$)/, "") || "/",
        query,
        ...(body !== undefined ? { json: body } : write ? { json: {} } : {}),
        retryable: true,
        idempotencyKey,
        auth: true,
      });
      const contentType = response.headers.get("content-type") ?? "";
      if (!/json|text/.test(contentType) && response.status !== 204) {
        const output = flag(parsed, "output");
        if (!output && process.stdout.isTTY) throw new UsageError("The answer is a file; pass -o <file>.");
        if (output && output !== "-") {
          const { writeStream } = await import("../core/download.js");
          await writeStream(response.body!, output);
          print(io, { saved: [output] }, () => `Saved ${output}`);
        } else process.stdout.write(Buffer.from(await response.arrayBuffer()));
        return EXIT.ok;
      }
      const value = await parseBody(response);
      io.out(typeof value === "string" ? value : JSON.stringify(value ?? null, null, 2));
      return EXIT.ok;
    }
    case "login":
      return login(io, parsed);
    case "logout":
      await rm(configFile(), { force: true });
      print(io, { removed: configFile() }, () => "Logged out.");
      return EXIT.ok;
    case "whoami": {
      const key = (process.env.WELLFRIEND_API_KEY || undefined) ?? storedKey();
      const source = process.env.WELLFRIEND_API_KEY ? "WELLFRIEND_API_KEY" : storedKey() ? configFile() : "none";
      const usage = await client(parsed).usage.get();
      const masked = key ? `${key.slice(0, key.indexOf("_", 9) + 1 || 10)}…${key.slice(-4)}` : "";
      const environment = key?.includes("_test_") ? "test" : "live";
      print(io, { key: masked, environment, source, usage }, () => `Key ${masked} (${environment}) from ${source}\nThis period: ${String(usage.requests ?? 0)} requests, ${String(usage.units ?? 0)} request units`);
      return EXIT.ok;
    }
    default:
      throw new UsageError(`Unknown command "${command}". Run wellfriend --help.`);
  }
}

function exitCodeOf(error: unknown): number {
  if (error instanceof UsageError) return EXIT.usage;
  if (error instanceof AuthenticationError) return EXIT.auth;
  if (error instanceof WebhookVerificationError || error instanceof OperationFailedError || error instanceof WaitTimeoutError || error instanceof APIError || error instanceof WellfriendError) return EXIT.failure;
  if (error instanceof TypeError || (error as NodeJS.ErrnoException)?.code === "ENOENT") return EXIT.usage;
  return EXIT.failure;
}

main(process.argv.slice(2)).then(
  (code) => { process.exitCode = code; },
  (error: unknown) => {
    const code = exitCodeOf(error);
    const json = process.argv.includes("--json");
    const message = error instanceof Error ? error.message : String(error);
    if (json) {
      const detail = error instanceof APIError ? { status: error.status, code: error.code, referenceId: error.referenceId, details: error.details } : error instanceof OperationFailedError ? { code: error.code, operationId: error.operation?.id, runId: error.runId } : {};
      process.stderr.write(JSON.stringify({ error: { type: (error as Error)?.name ?? "Error", message, ...detail } }) + "\n");
    } else {
      process.stderr.write(`wellfriend: ${message}\n`);
      if (code === EXIT.auth) process.stderr.write("Log in with `wellfriend login` or set WELLFRIEND_API_KEY.\n");
    }
    process.exitCode = code;
  },
);


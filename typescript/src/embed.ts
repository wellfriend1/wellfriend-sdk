// The browser loader of the Wellfriend tool embed (`wellfriend-document-sdk/embed`): one Wellfriend
// tool workspace in your page, from a session your server created with
// `wf.embedSessions.create({ surface: "TOOL", toolId, parentOrigin })`.
//
//   const embed = new WellfriendToolEmbed({ container, session, beforeRun, buttons });
//   embed.on("runCompleted", ({ outputVersionId }) => saveToMyCase(caseId, outputVersionId));

export const WELLFRIEND_EMBED_PROTOCOL = "wellfriend.embed.v1";
export const TOOL_EMBED_EVENTS = Object.freeze(["ready", "fileSelected", "paramsChanged", "runStarted", "runCompleted", "runFailed", "buttonClicked"] as const);
export const TOOL_EMBED_METHODS = Object.freeze(["setParameters", "getParameters", "loadVersion", "run", "reset"] as const);
const PAYLOAD_LIMIT = 16_384;

export type ToolEmbedEventName = (typeof TOOL_EMBED_EVENTS)[number];
export type ToolEmbedMethodName = (typeof TOOL_EMBED_METHODS)[number];
export interface ToolEmbedSession { sessionId: string; surface: "TOOL"; toolId: string; token: string; frameUrl: string; parentOrigin: string; expiresAt: string; protocol: "wellfriend.embed.v1" }
export interface ToolEmbedButton { id: string; label: string }
export type BeforeRunAnswer = { allow: false; reason?: string } | { allow?: true; parameters?: Record<string, unknown> };
export interface ToolEmbedOptions {
  container: HTMLElement;
  session: ToolEmbedSession;
  baseUrl?: string;
  title?: string;
  className?: string;
  beforeRun?: (input: { parameters: Record<string, unknown> }) => BeforeRunAnswer | Promise<BeforeRunAnswer>;
  buttons?: ToolEmbedButton[];
}

type Payload = Record<string, unknown>;
interface Message { protocol: string; sessionId: string; requestId: string; kind: string; name: string; payload: Payload }

function requestId(prefix: string): string {
  return `${prefix}_${crypto.getRandomValues(new Uint32Array(3)).join("_")}`;
}

function validButton(button: ToolEmbedButton | undefined): button is ToolEmbedButton {
  return Boolean(button) && typeof button!.id === "string" && /^[A-Za-z0-9_-]{1,40}$/.test(button!.id) && typeof button!.label === "string" && button!.label.trim().length > 0 && button!.label.length <= 40;
}

function validMessage(value: unknown, sessionId: string): value is Message {
  if (!value || typeof value !== "object" || Array.isArray(value)) return false;
  const message = value as Partial<Message>;
  if (message.protocol !== WELLFRIEND_EMBED_PROTOCOL || message.sessionId !== sessionId) return false;
  if (typeof message.requestId !== "string" || !message.requestId || message.requestId.length > 128) return false;
  if (!["event", "request", "response", "error"].includes(String(message.kind)) || typeof message.name !== "string") return false;
  if (!message.payload || typeof message.payload !== "object" || Array.isArray(message.payload)) return false;
  try {
    return JSON.stringify(message.payload).length <= PAYLOAD_LIMIT;
  } catch {
    return false;
  }
}

export class WellfriendToolEmbed {
  readonly iframe: HTMLIFrameElement;
  readonly session: ToolEmbedSession;
  private readonly beforeRun: ToolEmbedOptions["beforeRun"];
  private readonly buttons: ToolEmbedButton[];
  private readonly listeners = new Map<string, Set<(payload: Payload) => void>>();
  private readonly pending = new Map<string, { resolve: (value: Payload) => void; reject: (error: Error) => void; timer: ReturnType<typeof setTimeout> }>();
  private readonly frameOrigin: string;
  private readonly ready: Promise<void>;
  private markReady!: () => void;
  private destroyed = false;

  constructor({ container, session, baseUrl = "https://wellfriend.dev", title = "Wellfriend tool", className = "", beforeRun, buttons = [] }: ToolEmbedOptions) {
    if (session?.protocol !== WELLFRIEND_EMBED_PROTOCOL || session?.surface !== "TOOL") throw new Error("This is not a Wellfriend TOOL embed session.");
    if (window.location.origin !== session.parentOrigin) throw new Error("This page origin does not match the embed session.");
    this.session = session;
    this.beforeRun = beforeRun;
    this.buttons = buttons.filter(validButton);
    const frameUrl = new URL(session.frameUrl, baseUrl);
    this.frameOrigin = frameUrl.origin;
    frameUrl.hash = `token=${encodeURIComponent(session.token)}`;
    this.iframe = document.createElement("iframe");
    this.iframe.title = title;
    this.iframe.className = className;
    this.iframe.referrerPolicy = "no-referrer";
    this.iframe.allow = "clipboard-write";
    this.iframe.setAttribute("sandbox", "allow-scripts allow-same-origin allow-downloads allow-forms");
    this.iframe.src = frameUrl.toString();
    this.ready = new Promise((resolve) => { this.markReady = resolve; });
    this.receive = this.receive.bind(this);
    window.addEventListener("message", this.receive);
    container.replaceChildren(this.iframe);
  }

  on(name: ToolEmbedEventName, listener: (payload: Payload) => void): () => boolean {
    const set = this.listeners.get(name) ?? new Set();
    set.add(listener);
    this.listeners.set(name, set);
    return () => set.delete(listener);
  }

  setParameters(parameters: Payload): Promise<Payload> { return this.command("setParameters", { parameters }); }
  getParameters(): Promise<Payload> { return this.command("getParameters"); }
  loadVersion(version: { documentId: string; versionId: string }): Promise<Payload> { return this.command("loadVersion", version); }
  run(): Promise<Payload> { return this.command("run"); }
  reset(): Promise<Payload> { return this.command("reset"); }
  addButton(button: ToolEmbedButton): Promise<Payload> { return validButton(button) ? this.command("addButton", { ...button }) : Promise.reject(new Error("A button needs an id and a label of at most 40 characters.")); }
  removeButton(id: string): Promise<Payload> { return this.command("removeButton", { id }); }
  callMethod(name: ToolEmbedMethodName, args: Payload = {}): Promise<Payload> { return (TOOL_EMBED_METHODS as readonly string[]).includes(name) ? this.command("callMethod", { name, args }) : Promise.reject(new Error(`Unknown method: ${name}`)); }

  destroy(): void {
    if (this.destroyed) return;
    this.destroyed = true;
    window.removeEventListener("message", this.receive);
    for (const item of this.pending.values()) { clearTimeout(item.timer); item.reject(new Error("The embed was destroyed.")); }
    this.pending.clear();
    this.listeners.clear();
    this.iframe.remove();
  }

  private async command(name: string, payload: Payload = {}, timeoutMs = 10_000): Promise<Payload> {
    if (this.destroyed) throw new Error("The embed has been destroyed.");
    await this.ready;
    const id = requestId("cmd");
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => { this.pending.delete(id); reject(new Error(`Embed command timed out: ${name}`)); }, timeoutMs);
      this.pending.set(id, { resolve, reject, timer });
      this.post({ requestId: id, kind: "command", name, payload });
    });
  }

  private post(message: { requestId: string; kind: string; name: string; payload: Payload }): void {
    this.iframe.contentWindow?.postMessage({ protocol: WELLFRIEND_EMBED_PROTOCOL, sessionId: this.session.sessionId, ...message }, this.frameOrigin);
  }

  private receive(event: MessageEvent): void {
    if (event.source !== this.iframe.contentWindow || event.origin !== this.frameOrigin || !validMessage(event.data, this.session.sessionId)) return;
    const message = event.data;
    if (message.kind === "event") {
      if (message.name === "ready") {
        this.post({ requestId: requestId("cfg"), kind: "command", name: "configure", payload: { beforeRun: Boolean(this.beforeRun), buttons: this.buttons } });
        this.markReady();
      }
      for (const listener of this.listeners.get(message.name) ?? []) listener({ ...message.payload });
      return;
    }
    if (message.kind === "request" && message.name === "beforeRun") {
      void this.answer(message.requestId, message.payload);
      return;
    }
    const pending = this.pending.get(message.requestId);
    if (!pending) return;
    clearTimeout(pending.timer);
    this.pending.delete(message.requestId);
    if (message.kind === "error") pending.reject(new Error(String(message.payload.message ?? message.payload.code ?? "Embed command failed.")));
    else pending.resolve({ ...message.payload });
  }

  private async answer(id: string, payload: Payload): Promise<void> {
    let answer: BeforeRunAnswer = { allow: true };
    try {
      if (this.beforeRun) answer = await this.beforeRun({ parameters: { ...((payload.parameters as Payload) ?? {}) } });
    } catch (error) {
      answer = { allow: false, reason: error instanceof Error ? error.message : "The page stopped the run." };
    }
    this.post({ requestId: id, kind: "response", name: "beforeRun", payload: { ...answer } });
  }
}

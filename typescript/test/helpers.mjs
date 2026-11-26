// A local mock of the Wellfriend API for the offline tests.
import http from "node:http";
import { deflateRawSync } from "node:zlib";

/**
 * Starts a server whose `routes` map "METHOD /path" (path after /api/v2, no query) to handlers.
 * A handler gets (request, response, call number of that route) and may be an array of handlers
 * used in turn (the last one repeats).
 */
export async function mockApi(routes) {
  const requests = [];
  const counts = new Map();
  const server = http.createServer(async (req, res) => {
    const chunks = [];
    for await (const chunk of req) chunks.push(chunk);
    const url = new URL(req.url, "http://localhost");
    const route = `${req.method} ${url.pathname.replace(/^\/api\/v2/, "")}`;
    const body = Buffer.concat(chunks);
    let json;
    try { json = JSON.parse(body.toString("utf8")); } catch {}
    const request = { method: req.method, path: url.pathname.replace(/^\/api\/v2/, ""), query: Object.fromEntries(url.searchParams), headers: req.headers, body, json, route };
    requests.push(request);
    const match = Object.keys(routes).find((key) => key === route) ?? Object.keys(routes).find((key) => new RegExp(`^${key.replace(/\{[^}]+\}/g, "[^/]+")}$`).test(route));
    if (!match) return send(res, 404, { error: { code: "NOT_FOUND", message: `No mock for ${route}`, referenceId: "ref_mock", retryable: false } });
    const n = counts.get(match) ?? 0;
    counts.set(match, n + 1);
    const handler = Array.isArray(routes[match]) ? routes[match][Math.min(n, routes[match].length - 1)] : routes[match];
    try {
      await handler(request, res, n);
    } catch (error) {
      if (!res.headersSent) send(res, 500, { error: { code: "MOCK_FAILED", message: String(error), referenceId: "ref_mock", retryable: false } });
    }
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const { port } = server.address();
  return {
    url: `http://127.0.0.1:${port}/api/v2`,
    requests,
    of: (route) => requests.filter((request) => new RegExp(`^${route.replace(/\{[^}]+\}/g, "[^/]+")}$`).test(request.route)),
    close: () => new Promise((resolve) => { server.closeAllConnections?.(); server.close(resolve); }),
  };
}

export function send(res, status, value, headers = {}) {
  res.writeHead(status, { "content-type": "application/json", ...headers });
  res.end(value === undefined ? "" : JSON.stringify(value));
}

export const apiError = (status, code, message, extra = {}) => (req, res) => send(res, status, { error: { code, message, referenceId: "ref_test123", retryable: status >= 500 || status === 429, ...extra } }, extra.headers ?? {});

export const documentOf = (id, filename = "in.pdf", mimeType = "application/pdf") => ({
  id, title: filename, lifecycleState: "READY", environment: "test",
  currentVersion: { id: `ver_${id.slice(4)}`, versionNumber: 1, mimeType, sizeBytes: "10", createdAt: "2026-11-24T00:00:00Z" },
  createdAt: "2026-11-24T00:00:00Z", updatedAt: "2026-11-24T00:00:00Z",
});

export const operationOf = (state, extra = {}) => ({
  id: "WF-JOB-1", toolId: "compress-pdf", state, documentId: "doc_input0001", inputVersionId: "ver_input0001", parameters: {}, result: {}, createdAt: "2026-11-24T00:00:00Z",
  ...(state === "completed" ? { outputDocumentId: "doc_input0001", outputVersionId: "ver_output001", outputKind: "version" } : {}),
  ...extra,
});

/** A minimal ZIP (deflated entries) for multi-output tests. */
export function zipOf(files) {
  const locals = [];
  const centrals = [];
  let offset = 0;
  for (const [name, content] of Object.entries(files)) {
    const data = deflateRawSync(Buffer.from(content));
    const nameBytes = Buffer.from(name);
    const local = Buffer.alloc(30);
    local.writeUInt32LE(0x04034b50, 0); local.writeUInt16LE(20, 4); local.writeUInt16LE(8, 8);
    local.writeUInt32LE(data.length, 18); local.writeUInt32LE(Buffer.byteLength(content), 22); local.writeUInt16LE(nameBytes.length, 26);
    const central = Buffer.alloc(46);
    central.writeUInt32LE(0x02014b50, 0); central.writeUInt16LE(20, 4); central.writeUInt16LE(20, 6); central.writeUInt16LE(8, 10);
    central.writeUInt32LE(data.length, 20); central.writeUInt32LE(Buffer.byteLength(content), 24); central.writeUInt16LE(nameBytes.length, 28); central.writeUInt32LE(offset, 42);
    locals.push(local, nameBytes, data);
    centrals.push(central, nameBytes);
    offset += 30 + nameBytes.length + data.length;
  }
  const directory = Buffer.concat(centrals);
  const end = Buffer.alloc(22);
  end.writeUInt32LE(0x06054b50, 0); end.writeUInt16LE(Object.keys(files).length, 8); end.writeUInt16LE(Object.keys(files).length, 10);
  end.writeUInt32LE(directory.length, 12); end.writeUInt32LE(offset, 16);
  return Buffer.concat([...locals, directory, end]);
}

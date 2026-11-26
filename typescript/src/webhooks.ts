import { createHmac, createPublicKey, timingSafeEqual, verify as verifySignature } from "node:crypto";
import { WebhookVerificationError } from "./core/errors.js";
import type { WebhookEvent } from "./generated/webhook-events.js";

/** Reject deliveries signed more than this many seconds before or after now. */
export const WEBHOOK_TOLERANCE_SECONDS = 300;

/**
 * A signing secret: `whsec_...` for the default HMAC-SHA256 endpoints, or `{ publicKey }` (standard
 * base64 of the raw 32-byte key) for an endpoint created with signatureScheme ED25519.
 */
export type WebhookSecret = string | { publicKey: string };

/** Request headers: a `Headers` object, or a plain object such as Node's `req.headers`. */
export type WebhookHeaders = Headers | Record<string, string | string[] | undefined>;

export interface VerifyWebhookOptions {
  /** Seconds of clock difference to accept (default 300). */
  tolerance?: number;
  /** The current time (for tests). */
  now?: Date | number;
}

function header(headers: WebhookHeaders, name: string): string | undefined {
  if (typeof (headers as Headers).get === "function") return (headers as Headers).get(name) ?? undefined;
  for (const [key, value] of Object.entries(headers as Record<string, string | string[] | undefined>)) {
    if (key.toLowerCase() === name) return Array.isArray(value) ? value.join(" ") : value;
  }
  return undefined;
}

function decodeBase64(text: string): Buffer {
  const normalized = text.trim().replace(/=+$/, "").replace(/-/g, "+").replace(/_/g, "/");
  if (!/^[A-Za-z0-9+/]*$/.test(normalized)) throw new Error("not base64");
  return Buffer.from(normalized, "base64");
}

/** The HMAC key of a `whsec_` secret: standard base64, or the unpadded base64url form of older endpoints. */
function hmacKey(secret: string): Buffer {
  const key = decodeBase64(secret.trim().replace(/^whsec_/, ""));
  if (key.length < 16) throw new WebhookVerificationError("The webhook secret must be whsec_ followed by the base64 of at least 16 bytes.");
  return key;
}

const ED25519_SPKI_PREFIX = Buffer.from("302a300506032b6570032100", "hex");

/**
 * Verifies a webhook delivery (Standard Webhooks: `webhook-id`, `webhook-timestamp` and
 * `webhook-signature` over `{id}.{timestamp}.{raw body}`) and returns the typed event.
 * Pass the raw body exactly as received. Pass several secrets during a rotation.
 * Throws WebhookVerificationError when the signature or timestamp does not check out.
 */
export function verifyWebhook(payload: string | Uint8Array, headers: WebhookHeaders, secret: WebhookSecret | readonly WebhookSecret[], options: VerifyWebhookOptions = {}): WebhookEvent {
  const body = typeof payload === "string" ? Buffer.from(payload, "utf8") : Buffer.from(payload.buffer, payload.byteOffset, payload.byteLength);
  const id = header(headers, "webhook-id");
  const timestamp = header(headers, "webhook-timestamp");
  const signatures = header(headers, "webhook-signature");
  if (!id || !timestamp || !signatures) throw new WebhookVerificationError("The webhook-id, webhook-timestamp and webhook-signature headers are required.");
  if (!/^\d{1,15}$/.test(timestamp)) throw new WebhookVerificationError("The webhook-timestamp header is not a Unix time.");
  const now = options.now === undefined ? Date.now() : options.now instanceof Date ? options.now.getTime() : options.now;
  const tolerance = options.tolerance ?? WEBHOOK_TOLERANCE_SECONDS;
  if (Math.abs(Math.floor(now / 1000) - Number(timestamp)) > tolerance) throw new WebhookVerificationError(`The webhook timestamp is more than ${tolerance} seconds from the current time.`);
  const signed = Buffer.concat([Buffer.from(`${id}.${timestamp}.`, "utf8"), body]);
  const candidates = signatures.trim().split(/\s+/).map((entry) => {
    const comma = entry.indexOf(",");
    return comma < 0 ? { version: "", value: "" } : { version: entry.slice(0, comma), value: entry.slice(comma + 1) };
  });
  const secrets = (Array.isArray(secret) ? secret : [secret]) as WebhookSecret[];
  if (!secrets.length) throw new WebhookVerificationError("No webhook secret was given.");
  let matched = false;
  for (const entry of secrets) {
    if (typeof entry === "string") {
      const expected = createHmac("sha256", hmacKey(entry)).update(signed).digest();
      for (const candidate of candidates) {
        if (candidate.version !== "v1") continue;
        let supplied: Buffer;
        try { supplied = decodeBase64(candidate.value); } catch { continue; }
        if (supplied.length === expected.length && timingSafeEqual(supplied, expected)) matched = true;
      }
    } else if (entry && typeof entry.publicKey === "string") {
      const raw = decodeBase64(entry.publicKey);
      if (raw.length !== 32) throw new WebhookVerificationError("An Ed25519 public key is 32 bytes.");
      const key = createPublicKey({ key: Buffer.concat([ED25519_SPKI_PREFIX, raw]), format: "der", type: "spki" });
      for (const candidate of candidates) {
        if (candidate.version !== "v1a") continue;
        let supplied: Buffer;
        try { supplied = decodeBase64(candidate.value); } catch { continue; }
        if (supplied.length === 64 && verifySignature(null, signed, key, supplied)) matched = true;
      }
    }
    if (matched) break;
  }
  if (!matched) throw new WebhookVerificationError("No webhook signature matches the secret.");
  try {
    return JSON.parse(body.toString("utf8")) as WebhookEvent;
  } catch (error) {
    throw new WebhookVerificationError("The webhook body is not JSON.");
  }
}

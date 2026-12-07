import { z } from "zod";

/** A failed API call. `error` is the API's stable code; `detail` names the input and the problem. */
export class ApiError extends Error {
  readonly status: number; // HTTP status; 0 when no response arrived
  readonly error: string;
  readonly detail: string;
  // Whole seconds from a refusal's Retry-After header (429); null when absent or malformed.
  readonly retryAfterSeconds: number | null;

  constructor(status: number, error: string, detail: string, retryAfterSeconds: number | null = null) {
    super(`${error} (HTTP ${status}): ${detail}`);
    this.name = "ApiError";
    this.status = status;
    this.error = error;
    this.detail = detail;
    this.retryAfterSeconds = retryAfterSeconds;
  }
}

/** Retry-After as positive whole seconds; null for a missing, zero, date-form or garbled value. */
function retryAfterSecondsOf(response: Response): number | null {
  const raw = response.headers.get("Retry-After")?.trim() ?? "";
  if (!/^\d+$/.test(raw)) return null;
  const seconds = Number(raw);
  return seconds > 0 ? seconds : null;
}

export const errorBodySchema = z.object({ error: z.string(), detail: z.string() });

export function apiBaseUrl(): string {
  const apiUrl = process.env.NEXT_PUBLIC_API_URL;
  if (!apiUrl) {
    throw new Error("NEXT_PUBLIC_API_URL: not set; copy web/.env.example to web/.env.local");
  }
  return apiUrl.replace(/\/+$/, "");
}

function parseJson(text: string): { ok: true; value: unknown } | { ok: false } {
  try {
    return { ok: true, value: JSON.parse(text) as unknown };
  } catch {
    return { ok: false };
  }
}

function describeIssues(error: z.ZodError): string {
  return error.issues
    .map((issue) => `${issue.path.map(String).join(".") || "(body)"}: ${issue.message}`)
    .join("; ");
}

type Received = { response: Response; body: { ok: true; value: unknown } | { ok: false } };

/** Send the request; throw ApiError for no response or a non-2xx status. */
async function send(path: string, init?: RequestInit): Promise<Received> {
  const url = `${apiBaseUrl()}${path}`;
  const headers = new Headers(init?.headers);
  headers.set("Accept", "application/json");
  let response: Response;
  try {
    response = await fetch(url, { ...init, headers });
  } catch (error) {
    const reason = error instanceof Error ? error.message : String(error);
    throw new ApiError(0, "network_error", `${url}: ${reason}`);
  }
  const body = parseJson(await response.text());
  if (!response.ok) throw errorFrom(path, response, body);
  return { response, body };
}

/** The ApiError for a non-2xx response: the server's {error, detail}, else "bad_response". */
function errorFrom(path: string, response: Response, body: Received["body"]): ApiError {
  const errorBody = body.ok ? errorBodySchema.safeParse(body.value) : null;
  if (errorBody?.success) {
    return new ApiError(response.status, errorBody.data.error, errorBody.data.detail, retryAfterSecondsOf(response));
  }
  return new ApiError(
    response.status,
    "bad_response",
    `${path}: HTTP ${response.status} with a body that is not {error, detail}`,
  );
}

/**
 * Fetch a binary body (audio) whose Content-Type starts with `expectedType`. Throws ApiError as
 * fetchJson does, or "bad_response" when the body is some other type.
 */
export async function fetchBlob(path: string, expectedType: string, init?: RequestInit): Promise<Blob> {
  const url = `${apiBaseUrl()}${path}`;
  let response: Response;
  try {
    response = await fetch(url, init);
  } catch (error) {
    const reason = error instanceof Error ? error.message : String(error);
    throw new ApiError(0, "network_error", `${url}: ${reason}`);
  }
  if (!response.ok) throw errorFrom(path, response, parseJson(await response.text()));
  const contentType = response.headers.get("Content-Type") ?? "";
  if (!contentType.startsWith(expectedType)) {
    throw new ApiError(response.status, "bad_response", `${path}: expected ${expectedType}, got ${contentType || "no content type"}`);
  }
  return response.blob();
}

/** Send a request whose success has no body (204 by default, or 202 Accepted). Throws
 * ApiError as fetchJson does, or "bad_response" for any other success status. */
export async function fetchNoContent(path: string, init?: RequestInit, expectedStatus: 202 | 204 = 204): Promise<void> {
  const { response } = await send(path, init);
  if (response.status !== expectedStatus) {
    throw new ApiError(response.status, "bad_response", `${path}: expected HTTP ${expectedStatus}, got ${response.status}`);
  }
}

/**
 * Fetch `path` from the Brain API and validate the JSON body with `schema`.
 * Throws ApiError: the server's {error, detail} on a non-2xx status, "bad_response" when the
 * body isn't JSON or doesn't match, "network_error" when no response arrives.
 */
export async function fetchJson<T>(
  path: string,
  schema: z.ZodType<T>,
  init?: RequestInit,
): Promise<T> {
  const { response, body } = await send(path, init);
  if (!body.ok) {
    throw new ApiError(response.status, "bad_response", `${path}: response body is not JSON`);
  }
  const parsed = schema.safeParse(body.value);
  if (!parsed.success) {
    throw new ApiError(response.status, "bad_response", `${path}: ${describeIssues(parsed.error)}`);
  }
  return parsed.data;
}

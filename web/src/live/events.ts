import { z } from "zod";

export const changeEventSchema = z.object({
  table: z.string(),
  op: z.enum(["INSERT", "UPDATE", "DELETE"]),
  id: z.string(),
  call_id: z.string().nullable(),
}).strict();
export const resyncSchema = z.object({ reason: z.string() }).strict();
export const helloSchema = z.object({}).strict();
export type ChangeEvent = z.infer<typeof changeEventSchema>;
export type LiveStatus = "connecting" | "live" | "reconnecting";

export function parseEvent<T>(event: Event, schema: z.ZodType<T>): T | null {
  try {
    if (!(event instanceof MessageEvent) || typeof event.data !== "string") throw new Error("expected text MessageEvent");
    const payload: unknown = JSON.parse(event.data);
    return schema.parse(payload);
  } catch (error) {
    console.error("SSE event: invalid payload", error);
    return null;
  }
}


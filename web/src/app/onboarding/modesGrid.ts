// Representative non-emergency calls under additive scoring; Python verifies these
// numbers against the engine and Vitest verifies every displayed outcome.
import type { OwnerMode } from "@/api/owner";

export type Outcome = "ring" | "message" | "decline";
export type GridRow = "vip" | "contact" | "other";
export const GRID_ROWS: readonly GridRow[] = ["vip", "contact", "other"];
export const GRID_MODES: readonly OwnerMode[] = ["normal", "busy", "dnd"];

/** [needs owner now, later today, routine], after identity/reason clarification. */
export const ROW_SCORES: Record<GridRow, readonly [number, number, number]> = {
  "vip": [0.89, 0.8, 0.8],
  "contact": [0.89, 0.6, 0.6],
  "other": [0.75, 0.3, 0.3],
};

/** [ring minimum, message minimum]. */
export const MODE_THRESHOLDS: Record<OwnerMode, readonly [number, number]> = {
  "normal": [0.5, 0.2],
  "busy": [0.75, 0.2],
  "dnd": [0.9, 0.2],
};

export function outcomeFor(score: number, mode: OwnerMode): Outcome {
  const [ring, message] = MODE_THRESHOLDS[mode];
  if (score >= ring) return "ring";
  return score >= message ? "message" : "decline";
}

type Triple = readonly [Outcome, Outcome, Outcome];
export const MODES_GRID: Record<OwnerMode, Record<GridRow, Triple>> = {
  normal: { vip: ["ring", "ring", "ring"], contact: ["ring", "ring", "ring"], other: ["ring", "message", "message"] },
  busy: { vip: ["ring", "ring", "ring"], contact: ["ring", "message", "message"], other: ["ring", "message", "message"] },
  dnd: { vip: ["message", "message", "message"], contact: ["message", "message", "message"], other: ["message", "message", "message"] },
};

export const OUTCOME_LABELS: Record<Outcome, string> = { ring: "Rings you", message: "Message", decline: "Declined" };
export const ROW_LABELS: Record<GridRow, string> = { vip: "VIPs", contact: "Your contacts", other: "Everyone else" };
export const OTHER_ROW_INFO =
  "Shown for callers who give their full name and a reason. Approved numbers and companies start like saved contacts. Emergencies and unwanted sales affect the result. Delivery requests can be handled using your instructions.";

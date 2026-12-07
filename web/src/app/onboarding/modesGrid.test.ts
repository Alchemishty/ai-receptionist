import { describe, expect, it } from "vitest";

import { GRID_MODES, GRID_ROWS, MODES_GRID, outcomeFor, ROW_SCORES } from "./modesGrid";

describe("modes grid (redesign spec §6)", () => {
  it("every cell follows from the engine's scores and thresholds (fails if the copy promises a ring the engine doesn't make)", () => {
    for (const mode of GRID_MODES) {
      for (const row of GRID_ROWS) {
        expect(MODES_GRID[mode][row]).toEqual(ROW_SCORES[row].map((score) => outcomeFor(score, mode)));
      }
    }
  });

  it("matches the approved table (fails if a cell silently changes)", () => {
    expect(MODES_GRID.normal.other).toEqual(["ring", "message", "message"]);
    expect(MODES_GRID.busy.contact).toEqual(["ring", "message", "message"]);
    expect(MODES_GRID.dnd.vip).toEqual(["message", "message", "message"]);
  });
});

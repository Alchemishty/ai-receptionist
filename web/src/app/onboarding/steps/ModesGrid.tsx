"use client";
// The condensed modes explanation (redesign spec §6, step 2): pick a mode, see who rings you.
import type { OwnerMode } from "@/api/owner";
import { MODE_LABELS } from "@/app/owner/ModeSwitch";

import { GRID_MODES, GRID_ROWS, MODES_GRID, OTHER_ROW_INFO, OUTCOME_LABELS, ROW_LABELS } from "../modesGrid";

const SUBJECT: Record<string, string> = { him: "he", her: "she", them: "they" };

export function ModesGrid({ mode, onModeChange, pronounObject }: { mode: OwnerMode; onModeChange: (mode: OwnerMode) => void; pronounObject: string }) {
  const onlyWho = SUBJECT[pronounObject] ?? "you";
  const columns = [
    { title: "Needs you now", example: `“Only ${onlyWho} can answer this”` },
    { title: "Later today", example: "“Call me back before 5”" },
    { title: "Not urgent", example: "“Just catching up”" },
  ];
  return (
    <div className="modes">
      <div className="segmented" role="radiogroup" aria-label="Mode">
        {GRID_MODES.map((option) => (
          <button key={option} type="button" role="radio" aria-checked={option === mode} onClick={() => onModeChange(option)}>
            {MODE_LABELS[option]}
          </button>
        ))}
      </div>
      <table className="modes-grid">
        <thead>
          <tr>
            <td />
            {columns.map((column) => (
              <th key={column.title} scope="col">
                {column.title}
                <span className="modes-grid__example">{column.example}</span>
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {GRID_ROWS.map((row) => (
            <tr key={row}>
              <th scope="row">
                {ROW_LABELS[row]}
                {row === "other" && (
                  <span className="info" tabIndex={0} aria-label={OTHER_ROW_INFO}>
                    i
                    <span className="info__tip" role="tooltip">
                      {OTHER_ROW_INFO}
                    </span>
                  </span>
                )}
              </th>
              {MODES_GRID[mode][row].map((outcome, index) => (
                <td key={index} className={`modes-grid__cell modes-grid__cell--${outcome}`} data-testid={`cell-${row}-${index}`}>
                  {OUTCOME_LABELS[outcome]}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
      <p className="modes__legend">
        <span>
          <span className="key key--ring" aria-hidden="true" />
          Rings you <span className="muted">while they hold</span>
        </span>
        <span>
          <span className="key key--message" aria-hidden="true" />
          Message <span className="muted">waits quietly</span>
        </span>
      </p>
      <p className="muted">Emergencies are prioritised. Requests we can resolve are handled for you. You&apos;re told about missed rings and calls we handle or decline.</p>
    </div>
  );
}

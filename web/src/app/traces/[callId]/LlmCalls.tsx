"use client";
// Every LLM call row as a dense table. A row expands to its system text, messages and output;
// a missing output (timeout, refusal, error) says so instead of rendering blank.
import { useState } from "react";

import { formatCostUsd } from "../TraceTable";
import { formatJson, type LlmCallView } from "./sections";

const MISSING = "—";
const OK_RESULT = "ok";

function costCell(costUsd: number | null): string {
  return costUsd === null ? "unpriced" : formatCostUsd(costUsd);
}

function OutputBlock({ output }: { output: LlmCallView["output"] }) {
  if (output === null) return <p className="muted">no output</p>;
  return <pre className="code-block">{typeof output === "string" ? output : formatJson(output)}</pre>;
}

function CallDetails({ call }: { call: LlmCallView }) {
  return (
    <div className="llm-details">
      <h4>System</h4>
      <pre className="code-block">{call.system_text}</pre>
      <h4>Messages</h4>
      <pre className="code-block">{formatJson(call.messages)}</pre>
      <h4>Output</h4>
      <OutputBlock output={call.output} />
      {call.stop_reason !== null && <p className="muted mono">stop_reason: {call.stop_reason}</p>}
    </div>
  );
}

function LlmCallRow({ call, showTurn, columnCount }: { call: LlmCallView; showTurn: boolean; columnCount: number }) {
  const [isExpanded, setIsExpanded] = useState(false);
  return (
    <>
      <tr>
        {showTurn && <td className="mono numeric">{call.turn_index}</td>}
        <td>{call.role}</td>
        <td className="mono">{call.model}</td>
        <td className="mono">{call.prompt_version}</td>
        <td>
          <span className={call.result === OK_RESULT ? "badge badge--pass" : "badge badge--fail"}>{call.result}</span>
        </td>
        <td className="mono numeric">{call.latency_ms}</td>
        <td className="mono numeric">{call.first_token_ms ?? MISSING}</td>
        <td className="mono numeric">{`${call.tokens_in} / ${call.tokens_out} / ${call.cache_read_tokens}`}</td>
        <td className="mono numeric">{costCell(call.cost_usd)}</td>
        <td>{call.fallback_used ? "yes" : "no"}</td>
        <td>
          <button type="button" className="link-button" aria-expanded={isExpanded} onClick={() => setIsExpanded(!isExpanded)}>
            {isExpanded ? "Hide" : "Show"}
          </button>
        </td>
      </tr>
      {isExpanded && (
        <tr className="detail-row">
          <td colSpan={columnCount}>
            <CallDetails call={call} />
          </td>
        </tr>
      )}
    </>
  );
}

/** By turn, then start time; the API lists rows in write order, where a cancelled row comes last. */
export function sortLlmCalls(calls: readonly LlmCallView[]): LlmCallView[] {
  return [...calls].sort(
    (first, second) =>
      first.turn_index - second.turn_index || Date.parse(first.started_at) - Date.parse(second.started_at),
  );
}

export function LlmCalls({ calls, showTurn }: { calls: readonly LlmCallView[]; showTurn: boolean }) {
  if (calls.length === 0) return <p className="muted">No LLM calls.</p>;
  const columnCount = showTurn ? 11 : 10;
  return (
    <div className="table-scroll">
      <table className="data-table">
        <thead>
          <tr>
            {showTurn && (
              <th scope="col" className="numeric">
                Turn
              </th>
            )}
            <th scope="col">Role</th>
            <th scope="col">Model</th>
            <th scope="col">Prompt</th>
            <th scope="col">Result</th>
            <th scope="col" className="numeric">Latency ms</th>
            <th scope="col" className="numeric">First token ms</th>
            <th scope="col" className="numeric">Tokens in / out / cache</th>
            <th scope="col" className="numeric">Cost</th>
            <th scope="col">Fallback</th>
            <th scope="col">Details</th>
          </tr>
        </thead>
        <tbody>
          {sortLlmCalls(calls).map((call) => (
            <LlmCallRow key={call.llm_call_id} call={call} showTurn={showTurn} columnCount={columnCount} />
          ))}
        </tbody>
      </table>
    </div>
  );
}

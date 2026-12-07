"use client";
// Developer › Traces (redesign spec §9): calls on the left, the selected call's steps on the
// right, a pass/fail on each step and a verdict for the call, mostly from the keyboard.
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import { getTrace, getTraceList, postLabel, type TraceDetail, type TraceListItem } from "@/api/traces";
import { useLiveResource } from "@/app/owner/useLiveResource";
import { describeLoadError } from "@/app/traces/TraceList";
import { callerLabel, formatCostUsd } from "@/app/traces/TraceTable";
import { formatIst } from "@/lib/time";

import { EvalScores } from "./EvalScores";
import { StepBody } from "./StepBody";
import { buildSteps, callVerdict, latestStepVerdicts, type Step } from "./steps";

const LIST_TABLES = ["calls", "trace_labels"] as const;
const DETAIL_TABLES = ["trace_labels", "calls", "call_turns"] as const;
const LABELLER_STORAGE_KEY = "traceLabeller";
type ListFilter = "unlabelled" | "has_fail" | "all";
const FILTERS: readonly { value: ListFilter; label: string }[] = [
  { value: "unlabelled", label: "Unlabelled" },
  { value: "has_fail", label: "Has a fail" },
  { value: "all", label: "All" },
];

function readLabeller(): string {
  try {
    return window.localStorage.getItem(LABELLER_STORAGE_KEY) ?? "";
  } catch {
    return "";
  }
}

function isTyping(target: EventTarget | null): boolean {
  return target instanceof HTMLElement && (target.isContentEditable || ["INPUT", "TEXTAREA", "SELECT"].includes(target.tagName));
}

export function TraceReview({ callId }: { callId: string | null }) {
  const router = useRouter();
  const [filter, setFilter] = useState<ListFilter>("all");
  const loadList = useCallback(() => getTraceList(filter === "all" ? {} : { label: filter }), [filter]);
  const { resource: list, refetch } = useLiveResource(loadList, LIST_TABLES);
  const previousFilter = useRef(filter);
  useEffect(() => {
    if (previousFilter.current === filter) return;
    previousFilter.current = filter;
    refetch();
  }, [filter, refetch]);
  const rows = useMemo(() => (list.status === "loaded" ? list.value.rows : []), [list]);
  const select = useCallback((id: string) => router.push(`/developer/traces/${encodeURIComponent(id)}`), [router]);

  useEffect(() => {
    function onKey(event: KeyboardEvent): void {
      if (isTyping(event.target) || event.metaKey || event.ctrlKey || event.altKey) return;
      const at = rows.findIndex((row) => row.call_id === callId);
      let target: TraceListItem | undefined;
      if (event.key === "j") target = rows[Math.min(at + 1, rows.length - 1)];
      else if (event.key === "k") target = rows[Math.max(at - 1, 0)];
      else if (event.key === "n") target = rows.find((row, index) => index > at && row.latest_label === null && row.labelled_steps === 0);
      else return;
      event.preventDefault();
      if (target) select(target.call_id);
    }
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [rows, callId, select]);

  return (
    <div className="review">
      <section className="review__list" aria-label="Calls">
        <div className="segmented segmented--small" role="radiogroup" aria-label="Show">
          {FILTERS.map((option) => (
            <button key={option.value} type="button" role="radio" aria-checked={filter === option.value} onClick={() => setFilter(option.value)}>
              {option.label}
            </button>
          ))}
        </div>
        {list.status === "loading" && <p className="muted">Loading calls…</p>}
        {list.status === "failed" && <p role="alert" className="error">Couldn&apos;t load calls: {list.message}</p>}
        {list.status === "loaded" && rows.length === 0 && <p className="muted">No calls here.</p>}
        <ul className="review__rows">
          {rows.map((row) => (
            <li key={row.call_id}>
              <ListRow row={row} isSelected={row.call_id === callId} />
            </li>
          ))}
        </ul>
        <p className="keys">
          <kbd>j</kbd>/<kbd>k</kbd> next or previous call · <kbd>n</kbd> next unlabelled
        </p>
      </section>
      <section className="review__detail" aria-label="Call review">
        {callId === null ? <p className="muted">Pick a call to review its steps.</p> : <CallReview key={callId} callId={callId} />}
      </section>
    </div>
  );
}

function ListRow({ row, isSelected }: { row: TraceListItem; isSelected: boolean }) {
  const verdict = row.latest_label?.verdict ?? null;
  return (
    <Link
      href={`/developer/traces/${encodeURIComponent(row.call_id)}`}
      className={isSelected ? "review-row review-row--selected" : "review-row"}
      aria-current={isSelected ? "true" : undefined}
    >
      <span className={`dot dot--${verdict ?? (row.has_failed_step ? "fail" : "none")}`} aria-label={verdict ? `Call ${verdict}` : "No verdict"} />
      <span className="review-row__text">
        <span className="review-row__who">{callerLabel(row)}</span>
        <span className="muted">
          {row.resolution?.replaceAll("_", " ") ?? "unfinished"} · {formatIst(row.started_at)}
        </span>
      </span>
      <span className="muted review-row__count">{row.labelled_steps > 0 ? `${row.labelled_steps} labelled` : ""}</span>
    </Link>
  );
}

function CallReview({ callId }: { callId: string }) {
  const load = useCallback(() => getTrace(callId), [callId]);
  const { resource, refetch } = useLiveResource(load, DETAIL_TABLES, callId);
  const [selectedKey, setSelectedKey] = useState<string | null>(null);
  const [openKeys, setOpenKeys] = useState<ReadonlySet<string>>(new Set());
  const [notes, setNotes] = useState<Record<string, string>>({});
  const [labeller, setLabeller] = useState(readLabeller);
  const [error, setError] = useState<string | null>(null);
  const noteInputs = useRef(new Map<string, HTMLInputElement>());

  const trace = resource.status === "loaded" ? resource.value : null;
  const steps = useMemo(() => (trace ? buildSteps(trace) : []), [trace]);
  const verdicts = useMemo(() => (trace ? latestStepVerdicts(trace.labels) : new Map<string, "pass" | "fail">()), [trace]);

  const label = useCallback(
    (verdict: "pass" | "fail", step: Step | null) => {
      if (!labeller.trim()) {
        setError("Add your name as the labeller first.");
        return;
      }
      setError(null);
      try {
        window.localStorage.setItem(LABELLER_STORAGE_KEY, labeller.trim());
      } catch {
        // Not remembered; the label is still sent.
      }
      const note = step ? (notes[step.key] ?? "") : "";
      const target = step && step.kind ? { step_kind: step.kind, step_ref: step.ref } : {};
      postLabel(callId, { verdict, note, labeller: labeller.trim(), ...target }).then(refetch, (failure: unknown) => setError(describeLoadError(failure)));
    },
    [callId, labeller, notes, refetch],
  );

  const toggle = useCallback((key: string) => {
    setOpenKeys((keys) => {
      const next = new Set(keys);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  }, []);

  useEffect(() => {
    function onKey(event: KeyboardEvent): void {
      if (isTyping(event.target) || event.metaKey || event.ctrlKey || event.altKey) return;
      const labelable = steps.filter((step) => step.kind !== null);
      const at = labelable.findIndex((step) => step.key === selectedKey);
      const selected = labelable[at] ?? null;
      if (event.key === "ArrowDown" || event.key === "ArrowUp") {
        const moveTo = event.key === "ArrowDown" ? labelable[Math.min(at + 1, labelable.length - 1)] : labelable[Math.max(at - 1, 0)];
        if (moveTo) setSelectedKey(moveTo.key);
      } else if (event.key === "p") label("pass", selected);
      else if (event.key === "f") label("fail", selected);
      else if (event.key === "Enter" && selected) toggle(selected.key);
      else if (event.key === "/" && selected) {
        setOpenKeys((keys) => new Set(keys).add(selected.key));
        setTimeout(() => noteInputs.current.get(selected.key)?.focus(), 0);
      } else return;
      event.preventDefault();
    }
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [steps, selectedKey, label, toggle]);

  if (resource.status === "loading") return <p className="muted">Loading call…</p>;
  if (resource.status === "failed") return <p role="alert" className="error">Couldn&apos;t load call: {resource.message}</p>;
  const detail = resource.value;
  const verdict = callVerdict(detail.labels);
  const hasFailedStep = [...verdicts.values()].includes("fail");

  return (
    <div className="call-review">
      <header className="call-review__header">
        <div>
          <h1 className="call-review__title">{callerLabel(detail.call)}</h1>
          <p className="muted">
            {detail.call.entry_point.replaceAll("_", " ")} · {formatIst(detail.call.started_at)} ·{" "}
            {detail.call.resolution?.replaceAll("_", " ") ?? "unfinished"} · {formatCostUsd(detail.total_llm_cost_usd)} · <MedianReply trace={detail} />
          </p>
        </div>
        <div className="call-review__verdict">
          <label className="field field--inline">
            <span>Labeller</span>
            <input type="text" value={labeller} maxLength={80} onChange={(event) => setLabeller(event.target.value)} />
          </label>
          <span className="muted">Call verdict</span>
          <button type="button" className="verdict verdict--pass" aria-pressed={verdict === "pass"} onClick={() => label("pass", null)}>
            Pass
          </button>
          <button type="button" className="verdict verdict--fail" aria-pressed={verdict === "fail"} onClick={() => label("fail", null)}>
            Fail
          </button>
          {hasFailedStep && verdict !== "fail" && <span className="muted">A step failed: fail the call?</span>}
        </div>
      </header>
      <p className="keys">
        <kbd>↑</kbd>/<kbd>↓</kbd> move between steps · <kbd>p</kbd> pass · <kbd>f</kbd> fail · <kbd>Enter</kbd> expand · <kbd>/</kbd> note. With no
        step selected, <kbd>p</kbd> and <kbd>f</kbd> set the call verdict.
      </p>
      {error && <p role="alert" className="error">{error}</p>}
      <EvalScores callId={callId} scores={detail.eval_scores ?? []} isPassed={verdict === "pass"} />
      <ol className="steps">
        {steps.map((step, index) => {
          const isNewTurn = index === 0 || steps[index - 1]?.turnIndex !== step.turnIndex;
          const heading = isNewTurn ? (step.turnIndex === null ? "After the call" : step.turnIndex === 0 ? "Greeting" : `Turn ${step.turnIndex}`) : null;
          const stepVerdict = verdicts.get(step.key) ?? null;
          const isOpen = openKeys.has(step.key);
          return (
            <li key={step.key}>
              {heading && <h2 className="steps__turn">{heading}</h2>}
              <div className={`step${step.key === selectedKey ? " step--selected" : ""}${step.kind === null ? " step--info" : ""}`} data-testid={`step-${step.key}`}>
                <div className="step__head">
                  <button
                    type="button"
                    className="step__title"
                    aria-expanded={isOpen}
                    onClick={() => {
                      setSelectedKey(step.key);
                      toggle(step.key);
                    }}
                  >
                    {step.title}
                  </button>
                  {step.kind === null ? (
                    <span className="muted">info only</span>
                  ) : (
                    <span className="step__verdict">
                      <button
                        type="button"
                        className="verdict verdict--pass"
                        aria-label={`Pass: ${step.title}`}
                        aria-pressed={stepVerdict === "pass"}
                        onClick={() => {
                          setSelectedKey(step.key);
                          label("pass", step);
                        }}
                      >
                        ✓
                      </button>
                      <button
                        type="button"
                        className="verdict verdict--fail"
                        aria-label={`Fail: ${step.title}`}
                        aria-pressed={stepVerdict === "fail"}
                        onClick={() => {
                          setSelectedKey(step.key);
                          label("fail", step);
                        }}
                      >
                        ✗
                      </button>
                    </span>
                  )}
                </div>
                {isOpen && (
                  <div className="step__body">
                    <StepBody detail={step.detail} />
                    {step.kind !== null && (
                      <label className="field">
                        <span>Note for this step (sent with the next pass or fail)</span>
                        <input
                          ref={(element) => {
                            if (element) noteInputs.current.set(step.key, element);
                            else noteInputs.current.delete(step.key);
                          }}
                          type="text"
                          maxLength={2000}
                          value={notes[step.key] ?? ""}
                          onChange={(event) => setNotes({ ...notes, [step.key]: event.target.value })}
                        />
                      </label>
                    )}
                  </div>
                )}
              </div>
            </li>
          );
        })}
      </ol>
      <details className="raw-events">
        <summary>Raw event log ({detail.events.length})</summary>
        <pre className="code-block">{JSON.stringify(detail.events, null, 2)}</pre>
      </details>
    </div>
  );
}

function MedianReply({ trace }: { trace: TraceDetail }) {
  const replies = trace.timeline
    .flatMap((turn) => turn.agent.map((line) => line.latency_ms.responder_first_token_ms))
    .filter((value): value is number => typeof value === "number")
    .sort((a, b) => a - b);
  if (replies.length === 0) return <>no reply latency</>;
  return <>median reply {replies[Math.floor(replies.length / 2)]} ms</>;
}

"use client";
// Reset to demo: asks first, then clears every call, rule, memory and contact and loads the
// demo owner. Refused (409) while a call is live; the server's reason is shown. The inline
// control (Your setup) and the top bar's dialog share one reset flow through useResetDemo.
import { useEffect, useState } from "react";

import { resetDemo } from "@/api/onboarding";
import { describeLoadError } from "@/app/traces/TraceList";

export const RESET_QUESTION =
  "Reset to demo? This deletes every call, rule, memory and contact and the owner's setup, reloads the sample contacts and starts onboarding again.";

type ResetState = { isSending: boolean; message: string | null; error: string | null };

const IDLE: ResetState = { isSending: false, message: null, error: null };

export function useResetDemo(onReset?: () => void): ResetState & { reset: () => void } {
  const [state, setState] = useState<ResetState>(IDLE);

  function reset(): void {
    setState({ isSending: true, message: null, error: null });
    resetDemo().then(
      (result) => {
        setState({ isSending: false, message: `Reset done: ${result.imported} sample contacts are loaded. Setup starts again on Try it.`, error: null });
        onReset?.();
      },
      (error: unknown) => setState({ isSending: false, message: null, error: describeLoadError(error) }),
    );
  }

  return { ...state, reset };
}

export function ResetDemo({ onReset }: { onReset?: () => void }) {
  const [isAsking, setIsAsking] = useState(false);
  const state = useResetDemo(onReset);

  function confirm(): void {
    setIsAsking(false);
    state.reset();
  }

  return (
    <div className="reset-demo">
      {isAsking ? (
        <p role="group" aria-label="Confirm reset">
          {RESET_QUESTION}{" "}
          <button type="button" onClick={confirm}>
            Yes, reset
          </button>{" "}
          <button type="button" onClick={() => setIsAsking(false)}>
            Cancel
          </button>
        </p>
      ) : (
        <button type="button" disabled={state.isSending} onClick={() => setIsAsking(true)}>
          {state.isSending ? "Resetting…" : "Reset to demo"}
        </button>
      )}
      {state.message !== null && <p>{state.message}</p>}
      {state.error !== null && (
        <p role="alert" className="error">
          {state.error}
        </p>
      )}
    </div>
  );
}

/** A modal confirmation for Reset to demo, opened from the top bar's Setup menu. Escape or
 * Cancel closes it (not while the reset is in flight); a refusal stays visible in the dialog. */
export function ResetDemoDialog({ onClose, onReset }: { onClose: () => void; onReset: () => void }) {
  const state = useResetDemo(onReset);
  const { isSending } = state;

  useEffect(() => {
    function closeOnEscape(event: KeyboardEvent): void {
      if (event.key === "Escape" && !isSending) onClose();
    }
    document.addEventListener("keydown", closeOnEscape);
    return () => document.removeEventListener("keydown", closeOnEscape);
  }, [isSending, onClose]);

  return (
    <div className="modal-backdrop" onMouseDown={(event) => event.target === event.currentTarget && !isSending && onClose()}>
      <div role="alertdialog" aria-modal="true" aria-labelledby="reset-dialog-title" aria-describedby="reset-dialog-question" className="modal reset-demo">
        <h2 id="reset-dialog-title" className="section-title">
          Reset to demo
        </h2>
        <p id="reset-dialog-question">{RESET_QUESTION}</p>
        {state.error !== null && (
          <p role="alert" className="error">
            {state.error}
          </p>
        )}
        <div className="modal__actions">
          <button type="button" onClick={onClose} disabled={isSending} autoFocus>
            Cancel
          </button>
          <button type="button" className="danger" onClick={state.reset} disabled={isSending}>
            {isSending ? "Resetting…" : "Yes, reset"}
          </button>
        </div>
      </div>
    </div>
  );
}

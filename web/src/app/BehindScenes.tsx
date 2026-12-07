"use client";
// The Behind the scenes switch (redesign spec §5): one setting for the whole app, remembered per
// browser. Storage can be missing or throw (private windows, blocked site data): the switch then
// works for the session and starts off.
import { createContext, useCallback, useContext, useSyncExternalStore, type ReactNode } from "react";

export const BEHIND_SCENES_KEY = "behind-the-scenes";

type BehindScenes = { isOn: boolean; setIsOn: (isOn: boolean) => void };

const BehindScenesContext = createContext<BehindScenes>({ isOn: false, setIsOn: () => undefined });

// The session's value when storage can't be written; null until the switch is first used.
let sessionValue: boolean | null = null;
const listeners = new Set<() => void>();

function readStored(): boolean {
  if (sessionValue !== null) return sessionValue;
  try {
    return window.localStorage.getItem(BEHIND_SCENES_KEY) === "on";
  } catch {
    return false;
  }
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

/** Forget the session value (tests start each case from storage). */
export function resetBehindScenesForTests(): void {
  sessionValue = null;
}

export function BehindScenesProvider({ children }: { children: ReactNode }) {
  // The server (and hydration) renders "off"; the stored choice applies right after.
  const isOn = useSyncExternalStore(subscribe, readStored, () => false);
  const setIsOn = useCallback((next: boolean) => {
    sessionValue = next;
    try {
      window.localStorage.setItem(BEHIND_SCENES_KEY, next ? "on" : "off");
    } catch {
      // Not remembered; still applies for this session.
    }
    for (const listener of listeners) listener();
  }, []);
  return <BehindScenesContext.Provider value={{ isOn, setIsOn }}>{children}</BehindScenesContext.Provider>;
}

export function useBehindScenes(): BehindScenes {
  return useContext(BehindScenesContext);
}

export function BehindScenesSwitch() {
  const { isOn, setIsOn } = useBehindScenes();
  return (
    <button type="button" role="switch" aria-checked={isOn} className="scenes-switch" onClick={() => setIsOn(!isOn)}>
      <span className="scenes-switch__track" aria-hidden="true">
        <span className="scenes-switch__thumb" />
      </span>
      Behind the scenes
    </button>
  );
}

import { createContext } from "react";

import type { ChangeEvent, LiveStatus } from "./events";

export type LiveCallbacks = { onChange: (event: ChangeEvent) => void; onResync: () => void };
export type LiveConnection = {
  status: LiveStatus;
  subscribe: (callbacks: LiveCallbacks) => () => void;
};
export const LiveChangesContext = createContext<LiveConnection | null>(null);

import type { ReactNode } from "react";

import { SubNav } from "../SubNav";

const LINKS = [
  { href: "/developer", label: "Traces" },
  { href: "/developer/typed-call", label: "Typed call" },
  { href: "/developer/system", label: "System" },
] as const;

export default function DeveloperLayout({ children }: { children: ReactNode }) {
  return (
    <div className="area area--wide">
      <SubNav label="Developer" links={LINKS} />
      {children}
    </div>
  );
}

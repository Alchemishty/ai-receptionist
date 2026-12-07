import type { ReactNode } from "react";

import { SubNav } from "../SubNav";

const LINKS = [
  { href: "/dashboard", label: "Calls" },
  { href: "/dashboard/memory", label: "Rules & memory" },
  { href: "/dashboard/setup", label: "Your setup" },
] as const;

export default function DashboardLayout({ children }: { children: ReactNode }) {
  return (
    <div className="area">
      <SubNav label="Dashboard" links={LINKS} />
      {children}
    </div>
  );
}

"use client";
// The top bar: the three areas, the Behind the scenes switch, and a setup menu.
import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import { useCallback, useEffect, useRef, useState } from "react";

import { BehindScenesSwitch } from "./BehindScenes";
import { ResetDemoDialog } from "./onboarding/ResetDemo";

export const AREAS = [
  { href: "/", label: "Try it" },
  { href: "/dashboard", label: "Dashboard" },
  { href: "/developer", label: "Developer" },
] as const;

export function areaFor(pathname: string): string {
  if (pathname.startsWith("/dashboard")) return "/dashboard";
  if (pathname.startsWith("/developer")) return "/developer";
  return "/";
}

export function TopBar() {
  const current = areaFor(usePathname() ?? "/");
  return (
    <header className="top-bar">
      <Link href="/" className="top-bar__brand">
        Receptionist
      </Link>
      <nav aria-label="Main" className="top-bar__areas">
        {AREAS.map((area) => (
          <Link key={area.href} href={area.href} aria-current={current === area.href ? "page" : undefined}>
            {area.label}
          </Link>
        ))}
      </nav>
      <div className="top-bar__tools">
        <BehindScenesSwitch />
        <SetupMenu />
      </div>
    </header>
  );
}

function SetupMenu() {
  const router = useRouter();
  const [isOpen, setIsOpen] = useState(false);
  const [isConfirmingReset, setIsConfirmingReset] = useState(false);
  const closeResetDialog = useCallback(() => setIsConfirmingReset(false), []);
  const menu = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!isOpen) return;
    function close(event: MouseEvent | KeyboardEvent) {
      if (event instanceof KeyboardEvent ? event.key === "Escape" : !menu.current?.contains(event.target as Node)) {
        setIsOpen(false);
      }
    }
    document.addEventListener("mousedown", close);
    document.addEventListener("keydown", close);
    return () => {
      document.removeEventListener("mousedown", close);
      document.removeEventListener("keydown", close);
    };
  }, [isOpen]);
  return (
    <div className="setup-menu" ref={menu}>
      <button type="button" aria-haspopup="menu" aria-expanded={isOpen} onClick={() => setIsOpen(!isOpen)} className="icon-button">
        Setup
      </button>
      {isOpen && (
        <div role="menu" className="setup-menu__list">
          <Link role="menuitem" href="/dashboard/setup" onClick={() => setIsOpen(false)}>
            Edit setup
          </Link>
          <button
            type="button"
            role="menuitem"
            onClick={() => {
              setIsOpen(false);
              setIsConfirmingReset(true);
            }}
          >
            Reset to demo
          </button>
        </div>
      )}
      {isConfirmingReset && (
        <ResetDemoDialog
          onClose={closeResetDialog}
          onReset={() => {
            setIsConfirmingReset(false);
            router.push("/");
          }}
        />
      )}
    </div>
  );
}

"use client";
// The links inside an area (Dashboard, Developer), with the current page marked.
import Link from "next/link";
import { usePathname } from "next/navigation";

export function SubNav({ label, links }: { label: string; links: readonly { href: string; label: string }[] }) {
  const pathname = usePathname() ?? "";
  const current = [...links].sort((a, b) => b.href.length - a.href.length).find((link) => pathname.startsWith(link.href))?.href;
  return (
    <nav aria-label={label} className="sub-nav">
      {links.map((link) => (
        <Link key={link.href} href={link.href} aria-current={current === link.href ? "page" : undefined}>
          {link.label}
        </Link>
      ))}
    </nav>
  );
}

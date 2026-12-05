"use client";

import { Radar, Rocket, Users } from "lucide-react";
import Link from "next/link";
import { usePathname } from "next/navigation";
import { cn } from "@/components/ui/cn";

const LINKS = [
  { href: "/runs", label: "Runs", icon: Rocket },
  { href: "/leads", label: "Leads", icon: Users },
] as const;

/** 232px wide, collapsing to an icon rail below 1024px. */
export function Sidebar() {
  const pathname = usePathname();
  return (
    <nav
      aria-label="Primary"
      className="sticky top-0 flex h-screen w-14 shrink-0 flex-col gap-1 border-r bg-card p-2 lg:w-[232px] lg:p-3"
    >
      <div className="mb-3 flex h-10 items-center justify-center gap-2 font-semibold lg:justify-start lg:px-2">
        <Radar className="size-5 text-primary" aria-hidden />
        <span className="hidden lg:inline">LeadGen</span>
      </div>
      {LINKS.map(({ href, label, icon: Icon }) => {
        const active = pathname === href || pathname.startsWith(`${href}/`);
        return (
          <Link
            key={href}
            href={href}
            title={label}
            aria-current={active ? "page" : undefined}
            className={cn(
              "flex h-9 items-center justify-center gap-2.5 rounded-lg text-muted-foreground transition-colors hover:bg-muted hover:text-foreground lg:justify-start lg:px-2.5",
              active && "bg-muted font-medium text-foreground",
            )}
          >
            <Icon className="size-4" aria-hidden />
            <span className="sr-only lg:not-sr-only">{label}</span>
          </Link>
        );
      })}
    </nav>
  );
}

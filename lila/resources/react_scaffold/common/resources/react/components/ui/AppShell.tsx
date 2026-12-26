import { useEffect, useState, type ReactNode } from "react";
import { Link, useLila, useT } from "@lila";
import { Drawer } from "./Dialog";
import { ProgressBar } from "./Feedback";
import { Icon, type IconName } from "./Icon";
import { ThemeToggle } from "./Theme";
import { Toaster } from "./Toast";

export type NavItem = { href: string; label: ReactNode; icon?: IconName; exact?: boolean } | { section: ReactNode };

export interface AppShellProps {
  nav: NavItem[];
  /** Name at the top of the menu (default: the project name). */
  brand?: string;
  home?: string;
  /** Name of the person signed in. */
  user?: string;
  onLogout?: () => void;
  /** Links that change ?lang=, e.g. ["es", "en"]. */
  languages?: string[];
  children: ReactNode;
}

/** Project name of the page (<meta property="og:site_name">). */
export function siteName(fallback = "Lila") {
  if (typeof document === "undefined") return fallback;
  return document.querySelector<HTMLMetaElement>('meta[property="og:site_name"]')?.content || fallback;
}

/** Side menu + content (a drawer on small screens). Used by the user pages and the admin panel. */
export function AppShell({ nav, brand = siteName(), home = "/", user, onLogout, languages, children }: AppShellProps) {
  const t = useT();
  const { url } = useLila().page;
  const [open, setOpen] = useState(false);
  useEffect(() => setOpen(false), [url]);

  const menu = (
    <>
      <nav className="flex flex-1 flex-col gap-0.5 overflow-y-auto px-3 py-2" aria-label={t("menu", "Menu")}>
        {nav.map((item, i) =>
          "section" in item ? (
            <p key={i} className="px-3 pb-1.5 pt-5 text-xs font-medium text-dim">{item.section}</p>
          ) : (
            <Link key={item.href} href={item.href} exact={item.exact} className="nav-link">
              <Icon name={item.icon || "chevron-right"} className="h-[18px] w-[18px]" />
              <span className="truncate">{item.label}</span>
            </Link>
          ),
        )}
      </nav>
      <div className="flex flex-col gap-0.5 border-t border-line px-3 py-3">
        {languages && (
          <div className="flex items-center gap-1 px-3 pb-2 text-xs text-dim">
            <Icon name="globe" className="mr-1 h-3.5 w-3.5" />
            {/* Full reload: the server switches the locale. */}
            {languages.map((code) => {
              const current = typeof document !== "undefined" && document.documentElement.lang === code;
              return (
                <a key={code} href={`?lang=${code}`} hrefLang={code} aria-current={current || undefined}
                  className={`rounded-md px-1.5 py-1 uppercase hover:bg-soft hover:text-ink${current ? " font-semibold text-ink" : ""}`}>{code}</a>
              );
            })}
          </div>
        )}
        {user && (
          <div className="flex items-center gap-3 px-3 py-2 text-sm">
            <span className="grid h-7 w-7 shrink-0 place-items-center rounded-full bg-soft text-xs font-semibold text-ink" aria-hidden="true">
              {user.trim().charAt(0).toUpperCase()}
            </span>
            <span className="truncate font-medium text-ink">{user}</span>
          </div>
        )}
        {onLogout && (
          <button type="button" className="nav-link" onClick={onLogout}>
            <Icon name="log-out" className="h-[18px] w-[18px]" />{t("logout", "Log Out")}
          </button>
        )}
      </div>
    </>
  );

  return (
    <div className="min-h-screen lg:grid lg:grid-cols-[15.5rem_minmax(0,1fr)]">
      <ProgressBar />
      <aside className="sticky top-0 hidden h-screen flex-col border-r border-line bg-surface lg:flex">
        <div className="flex h-16 shrink-0 items-center justify-between gap-2 px-5">
          <Link href={home} className="flex min-w-0 items-center gap-2.5 font-semibold text-ink">
            <img src="/img/lila-128.webp" alt="" width={24} height={24} />
            <span className="truncate">{brand}</span>
          </Link>
          <ThemeToggle />
        </div>
        {menu}
      </aside>

      <header className="sticky top-0 z-40 flex h-14 items-center gap-2 border-b border-line bg-surface px-3 lg:hidden">
        <button type="button" className="btn btn-ghost btn-icon text-ink" onClick={() => setOpen(true)} aria-label={t("menu", "Menu")}>
          <Icon name="menu" className="h-5 w-5" />
        </button>
        <Link href={home} className="flex-1 truncate font-semibold text-ink">{brand}</Link>
        <ThemeToggle />
      </header>
      <Drawer open={open} onClose={() => setOpen(false)} side="left" title={brand} bare>{menu}</Drawer>

      <main className="mx-auto flex w-full max-w-6xl flex-col gap-6 px-4 py-6 sm:px-8 sm:py-10">{children}</main>
      <Toaster />
    </div>
  );
}

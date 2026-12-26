// Frame of the pages behind the sign-in: add your own pages to `nav`.
import type { ReactNode } from "react";
import { http, useT, visit } from "@lila";
import { AppShell as Shell, type NavItem } from "./ui/AppShell";
import type { SessionUser } from "./Auth";

export default function AppShell({ user, children }: { user: SessionUser; children: ReactNode }) {
  const t = useT();
  const nav: NavItem[] = [
    // view:dashboard
    { href: "/dashboard", label: t("home", "Home"), icon: "home" },
    // /view
    // view:profile
    { href: "/profile", label: t("profile", "Profile"), icon: "user" },
    // /view
  ];
  const logout = async () => {
    try {
      await http("/logout", { method: "POST" });
    } finally {
      await visit("/login", { replace: true });
    }
  };
  return <Shell nav={nav} home="/dashboard" user={user.name} onLogout={logout} languages={["es", "en", "pt"]}>{children}</Shell>;
}

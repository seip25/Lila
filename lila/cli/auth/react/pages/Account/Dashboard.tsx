// view:profile
import { Link, useT } from "@lila";
// /view
// view:!profile
import { useT } from "@lila";
// /view
import type { ReactElement } from "react";
import AppShell from "../../components/AppShell";
import { PageHeader } from "../../components/ui/PageHeader";
import type { SessionUser } from "../../components/Auth";
// view:profile
import { Badge, Card } from "../../components/ui";
// /view

// view:profile
interface TwoFactorInfo {
  enabled: boolean;
  backup_codes_remaining: number;
}
// /view

// GET /dashboard (login_required) -> react_render(request, "Account/Dashboard", {"user": session, "two_factor": ...})
export default function Dashboard({
  user,
  // view:profile
  two_factor,
  // /view
}: {
  user: SessionUser;
  // view:profile
  two_factor?: TwoFactorInfo;
  // /view
}) {
  const t = useT();
  // view:profile
  const enabled = Boolean(two_factor?.enabled);
  // /view
  return (
    <>
      <PageHeader title={`${t("welcome", "Welcome")}, ${user.name}`} subtitle={user.email} />

      {/* view:profile */}
      <Card
        title={
          <span className="flex items-center gap-2">
            {t("two_factor_auth", "Two-step verification")}
            <Badge tone={enabled ? "success" : "warning"} soft>
              {enabled ? t("enabled", "Active") : t("disabled", "Off")}
            </Badge>
          </span>
        }
        description={
          enabled
            ? `${t("two_factor_active_desc", "Your account is protected with Google Authenticator.")} (${two_factor?.backup_codes_remaining ?? 0} ${t("recovery_codes_left", "recovery codes left")})`
            : t("two_factor_off_desc", "Scan a QR code with Google Authenticator to require a 6-digit code at sign-in.")
        }
        actions={
          <Link href="/profile" className="btn btn-outline">
            {enabled ? t("manage", "Manage") : t("activate", "Turn on")}
          </Link>
        }
      />
      {/* /view */}
    </>
  );
}

Dashboard.layout = (page: ReactElement<{ user: SessionUser }>) => <AppShell user={page.props.user}>{page}</AppShell>;

// view:profile
import { Link, useT } from "@lila";
// /view
// view:!profile
import { useT } from "@lila";
// /view
import type { ReactElement } from "react";
import AppShell from "../../components/AppShell";
import type { SessionUser } from "../../components/Auth";
// view:profile
import { Badge, Card } from "../../components/ui";
// /view
// view:!profile
import { Card } from "../../components/ui";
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
    <div className="space-y-6">
      <Card>
        <h1 className="mb-2 text-3xl font-black tracking-tight">
          {t("welcome", "Welcome")}, {user.name}!
        </h1>
        <p className="text-sm text-muted-foreground">{user.email}</p>
      </Card>

      {/* view:profile */}
      <Card
        title={
          <span className="flex items-center gap-2">
            <span>🔐 {t("two_factor_auth", "Google Authenticator (2FA)")}</span>
            <Badge tone={enabled ? "success" : "warning"} soft>
              {enabled ? t("enabled", "Active") : t("disabled", "Off")}
            </Badge>
          </span>
        }
        description={
          enabled
            ? `${t("two_factor_active_desc", "Your account is protected with Google Authenticator.")} (${two_factor?.backup_codes_remaining ?? 0} ${t("recovery_codes_left", "recovery codes left")})`
            : t("two_factor_off_desc", "Add an extra layer of protection to your account with Google Authenticator.")
        }
        actions={
          <Link href="/profile" className="btn-primary btn-sm">
            {enabled ? t("manage_2fa", "Manage 2FA") : t("enable_2fa", "Enable 2FA")}
          </Link>
        }
      />
      {/* /view */}
    </div>
  );
}

Dashboard.layout = (page: ReactElement<{ user: SessionUser }>) => <AppShell user={page.props.user}>{page}</AppShell>;

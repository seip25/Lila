import { http, useForm, useT, visit } from "@lila";
import { useState, type ReactElement } from "react";
import AppShell from "../../components/AppShell";
import type { SessionUser } from "../../components/Auth";
import { Badge, Button, Card, Form, Input, Modal, SubmitButton, toast } from "../../components/ui";

interface TwoFactorInfo {
  enabled: boolean;
  backup_codes_remaining: number;
}

// POST /profile, /profile/2fa/*, and /delete-account
export default function Profile({
  user,
  two_factor,
}: {
  user: SessionUser;
  two_factor?: TwoFactorInfo;
}) {
  const t = useT();
  const form = useForm({ name: user.name || "", password: "", password_2: "" });
  const [confirming, setConfirming] = useState(false);
  const [setupData, setSetupData] = useState<{ qr_svg: string; secret: string } | null>(null);
  const [backupCodes, setBackupCodes] = useState<string[] | null>(null);
  const enabled = Boolean(two_factor?.enabled);

  const startSetup = async () => {
    try {
      const res = await http("/profile/2fa/setup", { method: "POST", body: {} });
      if (res?.success) {
        setBackupCodes(null);
        setSetupData({ qr_svg: res.qr_svg, secret: res.secret });
      }
    } catch (err: any) {
      toast.error(err?.data?.msg || "Could not start 2FA setup");
    }
  };

  return (
    <div className="space-y-6">
      <Card title={t("profile", "Profile")}>
        <Form
          form={form}
          action="/profile"
          initial={form.data}
          className="max-w-lg"
          successToast
          // password_2 is optional: send null instead of "" (min_length=8).
          transform={(data) => ({ ...data, password_2: data.password_2 || null })}
          onSuccess={() => {
            form.setData("password", "");
            form.setData("password_2", "");
            // Reload the props (new name in the header) keeping this page state.
            visit("/profile", { replace: true, preserveScroll: true });
          }}
        >
          <Input name="name" label={t("name", "Name")} required minLength={2} maxLength={50} />
          <Input label={t("email", "Email")} value={user.email} disabled readOnly />
          <Input name="password_2" type="password" label={`${t("new_password", "New password")} (${t("optional", "optional")})`} minLength={8} autoComplete="new-password" />
          <Input name="password" type="password" label={`${t("password", "Password")} (${t("current", "current")})`} required autoComplete="current-password" />
          <SubmitButton className="w-auto">{t("save", "Save")}</SubmitButton>
        </Form>
      </Card>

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
            : t("two_factor_off_desc", "Scan a QR code with Google Authenticator to require a 6-digit code at sign-in.")
        }
        actions={
          !enabled ? (
            <Button size="sm" onClick={startSetup}>
              {t("enable_2fa", "Enable Google Authenticator")}
            </Button>
          ) : null
        }
      >
        {enabled ? (
          <div className="grid gap-4 md:grid-cols-2">
            <Form
              action="/profile/2fa/backup-codes"
              initial={{ password: "", code: "" }}
              onSuccess={(res) => {
                setBackupCodes(res?.backup_codes || []);
                toast.success(res?.msg || "Recovery codes regenerated");
              }}
            >
              <Input name="password" type="password" label={t("password", "Current password")} required autoComplete="current-password" />
              <Input name="code" label={t("authenticator_code", "6-Digit Code")} required autoComplete="one-time-code" placeholder="123456" />
              <SubmitButton variant="outline" className="w-auto">Regenerate Recovery Codes</SubmitButton>
            </Form>
            <Form
              action="/profile/2fa/disable"
              initial={{ password: "", code: "" }}
              onSuccess={(res) => {
                toast.success(res?.msg || "2FA disabled");
                visit("/profile", { replace: true, preserveScroll: true });
              }}
            >
              <Input name="password" type="password" label={t("password", "Current password")} required autoComplete="current-password" />
              <Input name="code" label={t("authenticator_code", "6-Digit or Recovery Code")} required autoComplete="one-time-code" placeholder="123456" />
              <SubmitButton variant="danger" className="w-auto">Disable 2FA</SubmitButton>
            </Form>
          </div>
        ) : null}
      </Card>

      <Modal
        open={Boolean(setupData || backupCodes)}
        onClose={() => {
          const hadCodes = Boolean(backupCodes);
          setSetupData(null);
          setBackupCodes(null);
          if (hadCodes) visit("/profile", { replace: true, preserveScroll: true });
        }}
        title={backupCodes ? "Save Recovery Codes" : "Set up Google Authenticator"}
        size="sm"
      >
        {backupCodes ? (
          <div className="space-y-3">
            <p className="text-xs text-muted-foreground">Save these single-use recovery codes now. They will not be shown again.</p>
            <pre className="rounded-xl border border-border bg-muted/40 p-3 font-mono text-xs">{backupCodes.join("\n")}</pre>
            <Button
              onClick={() => {
                setBackupCodes(null);
                visit("/profile", { replace: true, preserveScroll: true });
              }}
            >
              Done
            </Button>
          </div>
        ) : setupData ? (
          <div className="space-y-4">
            <div className="flex justify-center rounded-xl border border-border bg-white p-2" dangerouslySetInnerHTML={{ __html: setupData.qr_svg }} />
            <code className="block break-all rounded-lg border border-border bg-muted/40 p-2 text-center text-xs font-bold">{setupData.secret}</code>
            <Form
              action="/profile/2fa/enable"
              initial={{ code: "" }}
              onSuccess={(res) => {
                setSetupData(null);
                setBackupCodes(res?.backup_codes || []);
                toast.success(res?.msg || "2FA enabled");
              }}
            >
              <Input name="code" label="6-Digit Verification Code" required autoComplete="one-time-code" placeholder="123456" />
              <SubmitButton>Verify &amp; Enable 2FA</SubmitButton>
            </Form>
          </div>
        ) : null}
      </Modal>

      <Card title={<span className="text-danger">{t("danger_zone", "Danger zone")}</span>}
        description={t("once_you_delete_your_account_there_is_no_going_back", "Once you delete your account, there is no going back.")}>
        <Button variant="danger" onClick={() => setConfirming(true)}>{t("delete account", "Delete account")}</Button>
      </Card>

      <Modal open={confirming} onClose={() => setConfirming(false)} title={t("delete account", "Delete account")} size="sm">
        <Form
          action="/delete-account"
          initial={{ password: "" }}
          onSuccess={(data) => {
            toast.success(data?.msg || data?.message || "OK");
            visit("/login", { replace: true });
          }}
        >
          <Input name="password" type="password" label={t("password", "Password")} required autoComplete="current-password" />
          <SubmitButton variant="danger">{t("delete account", "Delete account")}</SubmitButton>
        </Form>
      </Modal>
    </div>
  );
}

Profile.layout = (page: ReactElement<{ user: SessionUser }>) => <AppShell user={page.props.user}>{page}</AppShell>;

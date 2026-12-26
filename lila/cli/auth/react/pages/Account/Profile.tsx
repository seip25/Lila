import { http, useForm, useT, visit } from "@lila";
import { useState, type ReactElement } from "react";
import AppShell from "../../components/AppShell";
import { PageHeader } from "../../components/ui/PageHeader";
import { RecoveryCodes, TwoFactorSetup } from "../../components/ui/TwoFactor";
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
      toast.error(err?.data?.msg || t("error", "Error"));
    }
  };

  const closeSetup = () => {
    const hadCodes = Boolean(backupCodes);
    setSetupData(null);
    setBackupCodes(null);
    if (hadCodes) visit("/profile", { replace: true, preserveScroll: true });
  };

  return (
    <>
      <PageHeader title={t("profile", "Profile")} subtitle={t("manage_profile_desc", "Manage your account details and security settings.")} />

      <Card title={t("your_details", "Your details")}>
        <Form
          form={form}
          action="/profile"
          initial={form.data}
          className="grid gap-4 sm:grid-cols-2"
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
          <Input name="name" label={t("full_name", "Name")} autoComplete="name" required minLength={2} maxLength={50} />
          <Input label={t("email", "Email")} value={user.email} disabled readOnly />
          <Input name="password_2" type="password" label={`${t("new_password", "New password")} (${t("optional", "optional").toLowerCase()})`} minLength={8} autoComplete="new-password" />
          <Input name="password" type="password" label={t("current_password", "Current password")} hint={t("current_password_help", "We ask for it to save any change.")} required autoComplete="current-password" />
          <div className="flex justify-end sm:col-span-2"><SubmitButton className="w-auto">{t("save", "Save")}</SubmitButton></div>
        </Form>
      </Card>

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
          !enabled ? (
            <Button variant="outline" onClick={startSetup}>
              {t("activate", "Turn on")}
            </Button>
          ) : null
        }
      >
        {enabled ? (
          <div className="grid gap-8 border-t border-line pt-5 md:grid-cols-2">
            <Form
              action="/profile/2fa/backup-codes"
              initial={{ password: "", code: "" }}
              onSuccess={(res) => {
                setBackupCodes(res?.backup_codes || []);
                toast.success(res?.msg || t("saved", "Saved"));
              }}
            >
              <h3 className="font-semibold">{t("new_recovery_codes", "New recovery codes")}</h3>
              <Input name="password" type="password" label={t("current_password", "Current password")} required autoComplete="current-password" />
              <Input name="code" label={t("six_digit_code", "6-digit code")} required autoComplete="one-time-code" placeholder="123456" />
              <SubmitButton variant="outline" className="w-auto">{t("generate_codes", "Generate codes")}</SubmitButton>
            </Form>
            <Form
              action="/profile/2fa/disable"
              initial={{ password: "", code: "" }}
              onSuccess={(res) => {
                toast.success(res?.msg || t("saved", "Saved"));
                visit("/profile", { replace: true, preserveScroll: true });
              }}
            >
              <h3 className="font-semibold">{t("turn_off_2fa", "Turn off two-step verification")}</h3>
              <Input name="password" type="password" label={t("current_password", "Current password")} required autoComplete="current-password" />
              <Input name="code" label={t("authenticator_code", "6-Digit or Recovery Code")} required autoComplete="one-time-code" placeholder="123456" />
              <SubmitButton variant="danger" className="w-auto">{t("turn_off", "Turn off")}</SubmitButton>
            </Form>
          </div>
        ) : null}
      </Card>

      <Modal
        open={Boolean(setupData || backupCodes)}
        onClose={closeSetup}
        title="Google Authenticator"
        size="sm"
      >
        {backupCodes ? (
          <RecoveryCodes codes={backupCodes}>
            <Button className="flex-1" onClick={closeSetup}>{t("done", "Done")}</Button>
          </RecoveryCodes>
        ) : setupData ? (
          <TwoFactorSetup
            qr={setupData.qr_svg}
            secret={setupData.secret}
            action="/profile/2fa/enable"
            onSuccess={(res) => {
              setSetupData(null);
              setBackupCodes(res?.backup_codes || []);
            }}
          />
        ) : null}
      </Modal>

      <Card
        title={t("delete account", "Delete account")}
        description={t("once_you_delete_your_account_there_is_no_going_back", "Once you delete your account, there is no going back.")}
        actions={<Button variant="outline" className="text-danger" onClick={() => setConfirming(true)}>{t("delete account", "Delete account")}</Button>}
      />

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
    </>
  );
}

Profile.layout = (page: ReactElement<{ user: SessionUser }>) => <AppShell user={page.props.user}>{page}</AppShell>;

import type { ReactNode } from "react";
import { useT } from "@lila";
import { Button } from "./Button";
import { Form, Input, SubmitButton } from "./Form";
import { Icon } from "./Icon";
import { toast } from "./Toast";

async function copy(text: string, done: string) {
  try {
    await navigator.clipboard.writeText(text);
    toast.success(done);
  } catch {
    // Without https the browser has no clipboard: the text can still be selected.
  }
}

/** QR + key + 6-digit code of Google Authenticator. `action` receives {code}. */
export function TwoFactorSetup({ qr, secret, action, onSuccess }: { qr: string; secret: string; action: string; onSuccess: (data: any) => void }) {
  const t = useT();
  return (
    <div className="flex flex-col gap-4">
      <p className="text-sm text-dim">{t("scan_qr", "Scan the code with Google Authenticator, or type this key in the app:")}</p>
      <div className="self-center rounded-xl border border-line bg-white p-3" dangerouslySetInnerHTML={{ __html: qr }} />
      <div className="flex items-center gap-2 rounded-lg bg-soft py-1 pl-3 pr-1">
        <code className="min-w-0 flex-1 break-all font-mono text-sm">{secret}</code>
        <Button variant="ghost" size="icon" className="text-dim" onClick={() => copy(secret, t("copied", "Copied"))} aria-label={t("copy", "Copy")}>
          <Icon name="copy" />
        </Button>
      </div>
      <Form action={action} initial={{ code: "" }} onSuccess={onSuccess}>
        <Input name="code" label={t("six_digit_code", "6-digit code")} required inputMode="numeric" autoComplete="one-time-code" placeholder="123456" className="font-mono tracking-widest" />
        <SubmitButton>{t("confirm_enable_2fa", "Verify and activate")}</SubmitButton>
      </Form>
    </div>
  );
}

/** Recovery codes, shown once. `children` = the button to continue. */
export function RecoveryCodes({ codes, children }: { codes: string[]; children: ReactNode }) {
  const t = useT();
  return (
    <div className="flex flex-col gap-4">
      <p role="alert" className="rounded-xl bg-warning/10 px-4 py-3 text-sm text-ink">
        {t("save_recovery_codes", "Save these recovery codes now: each one works once and they are not shown again.")}
      </p>
      <ul className="grid grid-cols-2 gap-2 text-center font-mono text-sm">
        {codes.map((code) => <li key={code} className="rounded-lg bg-soft px-3 py-2">{code}</li>)}
      </ul>
      <div className="flex gap-2">
        <Button variant="outline" className="flex-1" onClick={() => copy(codes.join("\n"), t("copied", "Copied"))}>
          <Icon name="copy" />{t("copy", "Copy")}
        </Button>
        {children}
      </div>
    </div>
  );
}

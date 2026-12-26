// view:password|register
import { Link, useT, visit } from "@lila";
// /view
// view:!password|register
import { useT, visit } from "@lila";
// /view
import { useState } from "react";
import { Form, Input, SubmitButton } from "../../components/ui";
import { AuthCard, nextUrl, OAuthButtons, type Provider } from "../../components/Auth";

// GET /login -> react_render(request, "Auth/Login", {"providers": [...]})
// GET /login/2fa -> react_render(request, "Auth/Login", {"providers": [], "requires_2fa": True, "email": ...})
// POST /login -> {"success", "msg"} or {"success": true, "requires_2fa": true, "redirect": "/login/2fa"}
export default function Login({
  providers = [],
  requires_2fa = false,
  email = "",
}: {
  providers?: Provider[];
  requires_2fa?: boolean;
  email?: string;
}) {
  const t = useT();
  const [step2fa, setStep2fa] = useState(Boolean(requires_2fa));
  const [pendingEmail, setPendingEmail] = useState(email);

  if (step2fa) {
    return (
      <AuthCard
        title={t("two_factor_auth", "Two-Factor Verification")}
        subtitle={
          pendingEmail
            ? `${t("enter_authenticator_code", "Enter the 6-digit code from Google Authenticator or a recovery code")} (${pendingEmail})`
            : t("enter_authenticator_code", "Enter the 6-digit code from Google Authenticator or a recovery code")
        }
        footer={
          <button type="button" className="lila-link" onClick={() => setStep2fa(false)}>
            {t("back_to_login", "Back to sign in")}
          </button>
        }
      >
        <Form action="/login/2fa" initial={{ code: "" }} redirect={nextUrl("/dashboard")}>
          <Input
            name="code"
            label={t("authenticator_code", "Authenticator or Recovery Code")}
            required
            autoComplete="one-time-code"
            placeholder="123456"
            className="font-mono tracking-widest"
          />
          <SubmitButton loadingText={t("verifying", "Verifying...")}>
            {t("verify", "Verify & Sign In")}
          </SubmitButton>
        </Form>
      </AuthCard>
    );
  }

  return (
    <AuthCard
      title={t("login", "Welcome Back")}
      subtitle={t("sign_in_desc", "Sign in to your account")}
      // view:register
      footer={
        <>
          {t("dont_have_account", "Don't have an account?")}{" "}
          <Link href="/register" className="lila-link">{t("create account", "Create account")}</Link>
        </>
      }
      // /view
    >
      <OAuthButtons providers={providers} />
      <Form
        action="/login"
        initial={{ email: "", password: "" }}
        onSuccess={(data) => {
          if (data?.requires_2fa) {
            setStep2fa(true);
            return;
          }
          visit(data?.redirect || nextUrl("/dashboard"), { replace: true });
        }}
      >
        <Input
          name="email"
          type="email"
          label={t("email", "Email Address")}
          required
          autoComplete="username"
          placeholder="you@example.com"
          onChange={(e: any) => setPendingEmail(e.target.value)}
        />
        <Input
          name="password"
          type="password"
          label={t("password", "Password")}
          required
          autoComplete="current-password"
          // view:password
          aside={<Link href="/forgot-password" className="lila-link text-sm">{t("forgot your password", "Forgot password?")}</Link>}
          // /view
        />
        <SubmitButton loadingText={t("loading", "Loading...")}>{t("sign_in", "Sign In")}</SubmitButton>
      </Form>
    </AuthCard>
  );
}

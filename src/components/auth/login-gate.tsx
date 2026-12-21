import { useEffect, useState, type FormEvent } from "react"
import { useTranslation } from "react-i18next"
import { Lock, ShieldCheck } from "lucide-react"

import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import {
  AuthRequestError,
  MIN_PASSWORD_LENGTH,
  login,
  setupPassword,
  type AuthStatus,
} from "@/lib/auth"

interface LoginGateProps {
  /** Latest server-side gate state (`/api/v1/auth/status`). */
  status: AuthStatus
  /** Called after setup/login succeeds and the session token is stored. */
  onAuthenticated: () => void
}

/**
 * Full-screen password gate with two views:
 * - `configured === false`: first-run "set a password" form (any peer; first run only);
 * - `configured === true`: "unlock" form with remaining-attempt hints and a
 *   lockout countdown driven by the server's `retryAfter`.
 */
export function LoginGate({ status, onAuthenticated }: LoginGateProps) {
  const { t } = useTranslation()
  const configured = status.configured
  const [password, setPassword] = useState("")
  const [confirmPassword, setConfirmPassword] = useState("")
  const [error, setError] = useState<string | null>(null)
  const [submitting, setSubmitting] = useState(false)
  const [lockedSeconds, setLockedSeconds] = useState(() =>
    status.locked ? Math.max(1, Math.ceil(status.retryAfter)) : 0,
  )

  // Keep the countdown in sync with the server across gate re-checks: the
  // server is authoritative about whether this IP is still locked (a fresh
  // /auth/status probe may lift the lock earlier than the local ticker).
  useEffect(() => {
    setLockedSeconds(status.locked ? Math.max(1, Math.ceil(status.retryAfter)) : 0)
  }, [status])

  useEffect(() => {
    if (lockedSeconds <= 0) return
    const timer = setTimeout(() => {
      setLockedSeconds((seconds) => Math.max(0, seconds - 1))
    }, 1000)
    return () => clearTimeout(timer)
  }, [lockedSeconds])

  const locked = lockedSeconds > 0

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (submitting || locked) return
    setError(null)

    if (password.length < MIN_PASSWORD_LENGTH) {
      setError(t("auth.passwordTooShort", { count: MIN_PASSWORD_LENGTH }))
      return
    }
    if (!configured && password !== confirmPassword) {
      setError(t("auth.passwordMismatch"))
      return
    }

    setSubmitting(true)
    try {
      if (configured) {
        await login(password)
      } else {
        await setupPassword(password)
      }
      setPassword("")
      setConfirmPassword("")
      onAuthenticated()
    } catch (err) {
      if (err instanceof AuthRequestError) {
        if (err.status === 429) {
          setLockedSeconds(Math.max(1, Math.ceil(err.retryAfter ?? 60)))
        } else if (err.status === 401) {
          setError(
            typeof err.remaining === "number"
              ? t("auth.incorrectWithRemaining", { count: err.remaining })
              : t("auth.incorrect"),
          )
        } else if (err.status === 403) {
          setError(t("auth.setupLoopbackOnly"))
        } else if (err.status === 409) {
          setError(t("auth.stateChanged"))
        } else if (err.status === 0) {
          setError(t("auth.networkError"))
        } else {
          setError(err.message || t("auth.genericError"))
        }
      } else {
        setError(err instanceof Error ? err.message : t("auth.genericError"))
      }
    } finally {
      setSubmitting(false)
    }
  }

  const message = locked ? t("auth.locked", { seconds: lockedSeconds }) : error

  return (
    <div className="flex h-full items-center justify-center bg-background px-4">
      <div className="w-full max-w-sm rounded-xl border bg-card p-6 text-card-foreground shadow-sm">
        <div className="mb-6 flex flex-col items-center gap-2 text-center">
          <div className="flex h-11 w-11 items-center justify-center rounded-full bg-primary/10 text-primary">
            {configured ? (
              <Lock className="h-5 w-5" aria-hidden />
            ) : (
              <ShieldCheck className="h-5 w-5" aria-hidden />
            )}
          </div>
          <h1 className="text-xl font-semibold">
            {configured ? t("auth.loginTitle") : t("auth.setupTitle")}
          </h1>
          <p className="text-sm text-muted-foreground">
            {configured ? t("auth.loginSubtitle") : t("auth.setupSubtitle")}
          </p>
        </div>

        <form onSubmit={handleSubmit} className="space-y-4" noValidate>
          <div className="space-y-1.5">
            <Label htmlFor="auth-password">{t("auth.passwordLabel")}</Label>
            <Input
              id="auth-password"
              type="password"
              autoFocus
              autoComplete={configured ? "current-password" : "new-password"}
              value={password}
              placeholder={t("auth.passwordPlaceholder", { count: MIN_PASSWORD_LENGTH })}
              onChange={(event) => setPassword(event.target.value)}
              disabled={submitting}
              aria-invalid={message ? true : undefined}
            />
          </div>

          {!configured && (
            <div className="space-y-1.5">
              <Label htmlFor="auth-password-confirm">{t("auth.confirmLabel")}</Label>
              <Input
                id="auth-password-confirm"
                type="password"
                autoComplete="new-password"
                value={confirmPassword}
                placeholder={t("auth.confirmPlaceholder")}
                onChange={(event) => setConfirmPassword(event.target.value)}
                disabled={submitting}
                aria-invalid={message ? true : undefined}
              />
            </div>
          )}

          {message && (
            <p role="alert" className="text-sm text-destructive">
              {message}
            </p>
          )}

          <Button type="submit" className="w-full" disabled={submitting || locked}>
            {submitting
              ? t("auth.submitting")
              : configured
                ? t("auth.loginButton")
                : t("auth.setupButton")}
          </Button>
        </form>

        <p className="mt-4 text-center text-xs text-muted-foreground">
          {configured ? t("auth.forgotHint") : t("auth.privacyNote")}
        </p>
      </div>
    </div>
  )
}

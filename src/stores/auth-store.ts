import { create } from "zustand"

import { clearSessionToken } from "@/lib/auth-session"

interface AuthStoreState {
  /**
   * Bumped whenever the active session became invalid (a 401 response or an
   * SSE stream error). `App.tsx` watches it and re-checks `/auth/status`.
   */
  epoch: number
  invalidate: () => void
}

export const useAuthStore = create<AuthStoreState>((set) => ({
  epoch: 0,
  invalidate: () => set((state) => ({ epoch: state.epoch + 1 })),
}))

/**
 * Drop the locally stored session token and ask the login gate to re-check
 * with the server. Used by the transport layer when a request returns 401 —
 * a definitive server verdict that the presented token is invalid.
 */
export function notifyUnauthorized(): void {
  clearSessionToken()
  useAuthStore.getState().invalidate()
}

/**
 * Ask the login gate to re-check with the server WITHOUT touching the stored
 * token. Used on ambiguous signals (an SSE stream error may be a transient
 * network blip or a server restart, not an auth failure): the App-level
 * `/auth/status` verdict is the authority — it clears the token and shows the
 * gate only when the server actually rejects the session.
 */
export function notifyAuthRecheck(): void {
  useAuthStore.getState().invalidate()
}

/**
 * UI languages offered by the app. Shared between the welcome-screen
 * switcher and Settings → Interface so both stay in sync with the
 * bundles registered in `src/i18n/index.ts`.
 */
export interface UiLanguage {
  value: string
  label: string
}

export const UI_LANGUAGES: UiLanguage[] = [
  { value: "en", label: "English" },
  { value: "it", label: "Italiano" },
  { value: "zh", label: "中文" },
  { value: "ru", label: "Русский" },
]

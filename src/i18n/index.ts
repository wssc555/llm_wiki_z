import i18n from "i18next"
import { initReactI18next } from "react-i18next"
import en from "./en.json"
import it from "./it.json"
import zh from "./zh.json"
import ru from "./ru.json"

const SUPPORTED = ["en", "it", "zh", "ru"] as const

/**
 * First-launch language: follow the OS/browser locale when it matches a
 * supported bundle. A persisted choice still wins — App.tsx applies the
 * saved language right after init.
 */
function detectLanguage(): string {
  if (typeof navigator === "undefined") return "en"
  const candidates = [navigator.language, ...(navigator.languages ?? [])]
  for (const candidate of candidates) {
    if (!candidate) continue
    const base = candidate.toLowerCase().split("-")[0]
    if ((SUPPORTED as readonly string[]).includes(base)) return base
  }
  return "en"
}

i18n.use(initReactI18next).init({
  resources: {
    en: { translation: en },
    it: { translation: it },
    zh: { translation: zh },
    ru: { translation: ru },
  },
  lng: detectLanguage(),
  fallbackLng: "en",
  interpolation: { escapeValue: false },
})

export default i18n

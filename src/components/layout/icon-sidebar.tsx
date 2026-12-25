import { useState } from "react"
import {
  FileText, FolderOpen, Search, Network, ClipboardCheck, Settings, ArrowLeftRight, ClipboardList, Globe, MessageSquare, Sparkles,
  ScrollText, PanelLeftClose, PanelLeftOpen,
} from "lucide-react"
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip"
import { useWikiStore } from "@/stores/wiki-store"
import { useReviewStore } from "@/stores/review-store"
import { useResearchStore } from "@/stores/research-store"
import { useUpdateStore, hasAvailableUpdate } from "@/stores/update-store"
import { useTranslation } from "react-i18next"
import logoImg from "@/assets/logo.jpg"
import type { WikiState } from "@/stores/wiki-store"
import {
  isResearchPanelVisible,
  nextResearchPanelNavState,
} from "./research-panel-nav"
import { useBackendConnection } from "@/lib/backend-connection"

type NavView = WikiState["activeView"]

const NAV_ITEMS: { view: NavView; icon: typeof FileText; labelKey: string }[] = [
  { view: "chat", icon: MessageSquare, labelKey: "nav.chat" },
  { view: "wiki", icon: FileText, labelKey: "nav.wiki" },
  { view: "sources", icon: FolderOpen, labelKey: "nav.sources" },
  { view: "search", icon: Search, labelKey: "nav.search" },
  { view: "graph", icon: Network, labelKey: "nav.graph" },
  { view: "lint", icon: ClipboardCheck, labelKey: "nav.lint" },
  { view: "review", icon: ClipboardList, labelKey: "nav.review" },
  { view: "usageLog", icon: ScrollText, labelKey: "nav.usageLog" },
]

const NAV_EXPANDED_KEY = "llm-wiki:nav-expanded"

interface NavButtonProps {
  expanded: boolean
  icon: typeof FileText
  label: string
  /** Optional richer text for the collapsed-state tooltip. */
  tooltipLabel?: string
  active?: boolean
  onClick?: () => void
  /** Count badge; undefined/0 renders nothing. */
  badge?: number
  badgeClassName?: string
  /** Small red dot pinned to the icon's top-right corner. */
  iconDot?: boolean
}

/**
 * Sidebar nav entry. Collapsed: icon-only button wrapped in a tooltip.
 * Expanded: icon + description text on one row, badge pushed to the
 * far edge; the tooltip is unnecessary once the label is visible.
 */
function NavButton({
  expanded,
  icon: Icon,
  label,
  tooltipLabel,
  active,
  onClick,
  badge,
  badgeClassName = "bg-primary text-primary-foreground",
  iconDot,
}: NavButtonProps) {
  const stateCls = active
    ? "bg-accent text-accent-foreground"
    : "text-muted-foreground hover:bg-accent/50 hover:text-accent-foreground"

  if (!expanded) {
    return (
      <Tooltip>
        <TooltipTrigger
          onClick={onClick}
          className={`relative flex h-10 w-10 items-center justify-center rounded-md transition-colors ${stateCls}`}
        >
          <span className="relative">
            <Icon className="h-5 w-5" />
            {iconDot && (
              <span
                className="absolute -right-0.5 -top-0.5 h-2 w-2 rounded-full bg-red-500 ring-2 ring-muted/50"
                title={label}
              />
            )}
          </span>
          {badge != null && badge > 0 && (
            <span className={`absolute -right-0.5 -top-0.5 flex h-4 min-w-4 items-center justify-center rounded-full px-1 text-[10px] font-bold ${badgeClassName}`}>
              {badge > 99 ? "99+" : badge}
            </span>
          )}
        </TooltipTrigger>
        <TooltipContent side="right">
          {tooltipLabel ?? label}
          {badge != null && badge > 0 && ` (${badge})`}
        </TooltipContent>
      </Tooltip>
    )
  }

  return (
    <button
      type="button"
      onClick={onClick}
      className={`flex h-10 w-full items-center gap-3 rounded-md px-2.5 text-left transition-colors ${stateCls}`}
    >
      <span className="relative shrink-0">
        <Icon className="h-5 w-5" />
        {iconDot && (
          <span
            className="absolute -right-0.5 -top-0.5 h-2 w-2 rounded-full bg-red-500 ring-2 ring-muted/50"
            title={label}
          />
        )}
      </span>
      <span className="truncate text-sm">{label}</span>
      {badge != null && badge > 0 && (
        <span className={`ml-auto flex h-4 min-w-4 items-center justify-center rounded-full px-1 text-[10px] font-bold ${badgeClassName}`}>
          {badge > 99 ? "99+" : badge}
        </span>
      )}
    </button>
  )
}

interface IconSidebarProps {
  onSwitchProject: () => void
}

export function IconSidebar({ onSwitchProject }: IconSidebarProps) {
  const { t } = useTranslation()
  const [expanded, setExpanded] = useState(
    () => localStorage.getItem(NAV_EXPANDED_KEY) === "true",
  )
  const activeView = useWikiStore((s) => s.activeView)
  const setActiveView = useWikiStore((s) => s.setActiveView)
  const pendingCount = useReviewStore((s) => s.items.filter((i) => !i.resolved).length)
  const researchPanelOpen = useResearchStore((s) => s.panelOpen)
  const researchActiveCount = useResearchStore((s) => s.tasks.filter((t) => t.status !== "done" && t.status !== "error").length)
  const toggleResearchPanel = useResearchStore((s) => s.setPanelOpen)
  // Use `hasAvailableUpdate` (ignores dismiss state) rather than
  // `shouldShowUpdateBanner`. The dot is a passive signpost — it
  // should keep marking the gear as long as the update exists, even
  // after the user closes the more aggressive top banner. Without
  // this split, dismissing the banner would silently lose the only
  // remaining indicator that an update is available, so the user
  // never finds their way back to it.
  const updateAvailable = useUpdateStore((s) => hasAvailableUpdate(s))
  const backendConnection = useBackendConnection()
  const backendLabel = t(`sidebar.backend.${backendConnection.status}`)
  const backendDotClass = backendConnection.status === "connected"
    ? "bg-emerald-500"
    : backendConnection.status === "checking"
      ? "bg-amber-400 animate-pulse"
      : "bg-red-500"

  function handleResearchPanelToggle() {
    const next = nextResearchPanelNavState(activeView, researchPanelOpen)
    if (next.activeView !== activeView) setActiveView(next.activeView)
    toggleResearchPanel(next.researchPanelOpen)
  }

  function toggleExpanded() {
    setExpanded((value) => {
      const next = !value
      localStorage.setItem(NAV_EXPANDED_KEY, String(next))
      return next
    })
  }

  return (
    <TooltipProvider delay={300}>
      <div
        className={`flex h-full flex-col border-r bg-muted/50 py-2 transition-[width] duration-150 ${
          expanded ? "w-44 items-stretch" : "w-12 items-center"
        }`}
      >
        {/* Logo */}
        <div
          className={`mb-2 flex items-center ${
            expanded ? "gap-2 px-2" : "justify-center"
          }`}
        >
          <img
            src={logoImg}
            alt="LLM Wiki"
            className="h-8 w-8 shrink-0 rounded-[22%]"
          />
          {expanded && (
            <span className="truncate text-sm font-semibold">
              {t("app.title")}
            </span>
          )}
        </div>
        {/* Top: main nav items + Deep Research */}
        <div className={`flex flex-1 flex-col gap-1 ${expanded ? "px-2" : "items-center"}`}>
          {NAV_ITEMS.map(({ view, icon, labelKey }) => (
            <NavButton
              key={view}
              expanded={expanded}
              icon={icon}
              label={t(labelKey)}
              active={activeView === view}
              onClick={() => setActiveView(view)}
              badge={view === "review" ? pendingCount : undefined}
            />
          ))}
          {/* Deep Research — same row as other nav items */}
          <NavButton
            expanded={expanded}
            icon={Globe}
            label={t("research.title")}
            active={isResearchPanelVisible(activeView, researchPanelOpen)}
            onClick={handleResearchPanelToggle}
            badge={researchActiveCount}
            badgeClassName="bg-blue-500 text-white"
          />
          <NavButton
            expanded={expanded}
            icon={Sparkles}
            label={t("nav.skills")}
            active={activeView === "skills"}
            onClick={() => setActiveView("skills")}
          />
        </div>
        {/* Bottom: backend + Clip status + settings + switch project + expand toggle */}
        <div className={`flex flex-col gap-1 pb-1 ${expanded ? "px-2" : "items-center"}`}>
          {/* Backend reachability (independent of Clip) */}
          <Tooltip>
            <TooltipTrigger
              className={`flex h-6 items-center gap-2 rounded-md ${
                expanded ? "px-2.5 text-xs" : "w-6 justify-center"
              } ${
                backendConnection.status === "disconnected"
                  ? "text-red-500"
                  : "text-muted-foreground"
              }`}
            >
              <span className={`h-2.5 w-2.5 shrink-0 rounded-full ${backendDotClass}`} />
              {expanded && <span className="truncate">{backendLabel}</span>}
            </TooltipTrigger>
            <TooltipContent side="right">
              <span>{backendLabel}</span>
              {backendConnection.lastSuccessAt && (
                <span className="ml-1 opacity-70">
                  · {new Date(backendConnection.lastSuccessAt).toLocaleTimeString()}
                </span>
              )}
              {backendConnection.streamStatus === "error" && (
                <span className="block text-amber-600">
                  {t("sidebar.backend.eventStreamReconnecting")}
                </span>
              )}
            </TooltipContent>
          </Tooltip>
          <NavButton
            expanded={expanded}
            icon={Settings}
            label={t("nav.settings")}
            tooltipLabel={
              t("nav.settings") +
              t("nav.settingsShortcut") +
              (updateAvailable ? t("nav.updateAvailableSuffix") : "")
            }
            active={activeView === "settings"}
            onClick={() => setActiveView("settings")}
            iconDot={updateAvailable}
          />
          <NavButton
            expanded={expanded}
            icon={ArrowLeftRight}
            label={t("nav.switchProject")}
            onClick={onSwitchProject}
          />
          {/* Expand / collapse navigation toggle (bottom-left corner) */}
          <div className={`mt-1 border-t pt-1 ${expanded ? "" : "flex justify-center"}`}>
            {expanded ? (
              <button
                type="button"
                onClick={toggleExpanded}
                className="flex h-10 w-full items-center gap-3 rounded-md px-2.5 text-left text-muted-foreground transition-colors hover:bg-accent/50 hover:text-accent-foreground"
              >
                <PanelLeftClose className="h-5 w-5 shrink-0" />
                <span className="truncate text-sm">
                  {t("nav.collapseSidebar")}
                </span>
              </button>
            ) : (
              <Tooltip>
                <TooltipTrigger
                  onClick={toggleExpanded}
                  className="flex h-10 w-10 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-accent/50 hover:text-accent-foreground"
                >
                  <PanelLeftOpen className="h-5 w-5" />
                </TooltipTrigger>
                <TooltipContent side="right">{t("nav.expandSidebar")}</TooltipContent>
              </Tooltip>
            )}
          </div>
        </div>
      </div>
    </TooltipProvider>
  )
}

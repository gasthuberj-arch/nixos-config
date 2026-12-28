import { Socket } from "phoenix"
import { LiveSocket } from "phoenix_live_view"

const DEFAULT_HIDDEN_TIMEOUT_MS = 5 * 60 * 1000
const DEFAULT_IDLE_TIMEOUT_MS = 10 * 60 * 1000

const Hooks = {
  ComposerInput: {
    mounted() {
      this.onKeyDown = (event) => {
        if (event.key !== "Enter" || event.shiftKey || event.isComposing) return
        const isCoarsePointer =
          typeof window.matchMedia === "function" &&
          window.matchMedia("(pointer: coarse)").matches
        if (isCoarsePointer) return

        event.preventDefault()
        if (this.el.form) {
          this.el.form.requestSubmit()
        }
      }
      this.el.addEventListener("keydown", this.onKeyDown)
    },
    destroyed() {
      this.el.removeEventListener("keydown", this.onKeyDown)
    }
  }
}

const csrfToken = document.querySelector("meta[name='csrf-token']")?.getAttribute("content")
const liveSocket = new LiveSocket("/live", Socket, {
  longPollFallbackMs: 2500,
  params: { _csrf_token: csrfToken },
  hooks: Hooks
})

function setupIdleDisconnect(socket) {
  const banner = document.getElementById("ws-paused-banner")
  let paused = false
  let hiddenTimer = null
  let idleTimer = null

  const rootEl = () => document.getElementById("chat-app") || document.querySelector("[data-busy]")

  const parseTimeout = (raw, fallback) => {
    const n = Number.parseInt(raw, 10)
    return Number.isFinite(n) && n > 0 ? n : fallback
  }

  const getHiddenTimeoutMs = () =>
    parseTimeout(rootEl()?.dataset?.hiddenTimeoutMs, DEFAULT_HIDDEN_TIMEOUT_MS)

  const getIdleTimeoutMs = () =>
    parseTimeout(rootEl()?.dataset?.idleTimeoutMs, DEFAULT_IDLE_TIMEOUT_MS)

  const isBusy = () => rootEl()?.dataset?.busy === "true"

  const showBanner = (visible) => {
    if (!banner) return
    banner.classList.toggle("hidden", !visible)
  }

  const clearHiddenTimer = () => {
    if (hiddenTimer !== null) {
      window.clearTimeout(hiddenTimer)
      hiddenTimer = null
    }
  }

  const clearIdleTimer = () => {
    if (idleTimer !== null) {
      window.clearTimeout(idleTimer)
      idleTimer = null
    }
  }

  const pause = () => {
    if (paused || isBusy()) return
    paused = true
    clearHiddenTimer()
    clearIdleTimer()
    showBanner(true)
    socket.disconnect()
  }

  const scheduleIdleTimer = () => {
    clearIdleTimer()
    if (paused) return
    idleTimer = window.setTimeout(() => {
      if (isBusy()) {
        scheduleIdleTimer()
      } else {
        pause()
      }
    }, getIdleTimeoutMs())
  }

  const scheduleHiddenTimer = () => {
    clearHiddenTimer()
    if (paused || !document.hidden) return
    hiddenTimer = window.setTimeout(() => {
      if (!document.hidden) return
      if (isBusy()) {
        scheduleHiddenTimer()
      } else {
        pause()
      }
    }, getHiddenTimeoutMs())
  }

  const resume = () => {
    if (!paused) {
      scheduleIdleTimer()
      return
    }
    paused = false
    showBanner(false)
    socket.connect()
    scheduleIdleTimer()
  }

  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      scheduleHiddenTimer()
    } else {
      clearHiddenTimer()
      resume()
    }
  })

  window.addEventListener("focus", () => {
    clearHiddenTimer()
    resume()
  })

  const onActivity = () => {
    if (!paused) scheduleIdleTimer()
  }

  for (const evt of ["pointerdown", "keydown", "touchstart", "scroll"]) {
    window.addEventListener(evt, onActivity, { passive: true })
  }

  if (banner) {
    banner.addEventListener("click", () => resume())
  }

  const observer = new MutationObserver(() => {
    if (!isBusy() && !paused) {
      if (document.hidden) {
        scheduleHiddenTimer()
      } else {
        scheduleIdleTimer()
      }
    }
  })

  observer.observe(document.documentElement, {
    attributes: true,
    attributeFilter: ["data-busy"],
    subtree: true
  })

  scheduleIdleTimer()
  if (document.hidden) {
    scheduleHiddenTimer()
  }

  return { pause, resume, isPaused: () => paused }
}

liveSocket.connect()
window.liveSocket = liveSocket
window.studioIdleControl = setupIdleDisconnect(liveSocket)

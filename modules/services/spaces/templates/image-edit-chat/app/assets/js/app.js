import { Socket } from "phoenix"
import { LiveSocket } from "phoenix_live_view"

const DEFAULT_HIDDEN_TIMEOUT_MS = 5 * 60 * 1000
const DEFAULT_IDLE_TIMEOUT_MS = 10 * 60 * 1000
const MAX_UPLOAD_BUFFER_BYTES = 20 * 1024 * 1024
const UPLOAD_RETRY_DELAYS_MS = [0, 150, 400, 800]
const UPLOAD_EXT_MIME = {
  ".png": "image/png",
  ".jpg": "image/jpeg",
  ".jpeg": "image/jpeg",
  ".webp": "image/webp",
  ".gif": "image/gif",
  ".bmp": "image/bmp",
  ".avif": "image/avif",
  ".heic": "image/heic",
  ".heif": "image/heif"
}

function guessUploadMime(name) {
  if (!name) return ""
  const dot = name.lastIndexOf(".")
  if (dot === -1) return ""
  return UPLOAD_EXT_MIME[name.slice(dot).toLowerCase()] || ""
}

function readUploadFileOnce(file) {
  if (typeof file.arrayBuffer === "function") {
    return file.arrayBuffer()
  }
  return new Promise((resolve, reject) => {
    const reader = new FileReader()
    reader.onload = () => resolve(reader.result)
    reader.onerror = () => reject(reader.error || new Error("FileReader failed"))
    reader.readAsArrayBuffer(file)
  })
}

function readUploadFileWithRetry(file) {
  let idx = 0
  function attempt() {
    const delay = UPLOAD_RETRY_DELAYS_MS[idx]
    idx += 1
    return new Promise((resolve) => {
      if (delay > 0) setTimeout(resolve, delay)
      else resolve()
    })
      .then(() => readUploadFileOnce(file))
      .catch((err) => {
        if (idx < UPLOAD_RETRY_DELAYS_MS.length) return attempt()
        throw err
      })
  }
  return attempt()
}

// Phoenix LiveView listens for both "input" and "change" on window and reads
// <input type="file"> lazily via FileReader after validate_composer +
// allow_upload preflight; EntryUploader.readNextChunk has no onerror handler.
// On Android/Brave content:// URIs, "input" fires before "change" and can
// stall silently at 0% with NotReadableError. Eagerly buffer selected files
// into RAM in the capture phase for both events.
function setupUploadBuffer(target = typeof window !== "undefined" ? window : document) {
  if (typeof window !== "undefined" && (target === window || target === document)) {
    if (window.__studioUploadBufferInstalled) return
    window.__studioUploadBufferInstalled = true
  }

  const onFileEvent = (e) => {
    const input = e.target
    if (!input || input.tagName !== "INPUT" || String(input.type).toLowerCase() !== "file") return

    if (input.dataset && input.dataset.studioBuffered === "1") {
      if (e.type === "change") {
        delete input.dataset.studioBuffered
      }
      return
    }

    if (input.dataset && input.dataset.studioBuffering === "1") {
      e.stopImmediatePropagation()
      return
    }

    if (!input.files || !input.files.length || typeof DataTransfer === "undefined") return

    const origFiles = Array.from(input.files)
    e.stopImmediatePropagation()

    if (!input.dataset) input.dataset = {}
    input.dataset.studioBuffering = "1"

    Promise.all(
      origFiles.map((f) => {
        if (f.size > MAX_UPLOAD_BUFFER_BYTES) return f
        return readUploadFileWithRetry(f)
          .then(
            (buf) =>
              new File([buf], f.name || "upload.png", {
                type: f.type || guessUploadMime(f.name),
                lastModified: f.lastModified || Date.now()
              })
          )
          .catch(() => f)
      })
    ).then((buffered) => {
      try {
        const dt = new DataTransfer()
        buffered.forEach((f) => dt.items.add(f))
        input.files = dt.files
      } catch (_err) {
        // Leave input.files as-is if the browser rejects reassignment.
      }
      delete input.dataset.studioBuffering
      input.dataset.studioBuffered = "1"
      input.dispatchEvent(new Event("change", { bubbles: true }))
    })
  }

  target.addEventListener("input", onFileEvent, true)
  target.addEventListener("change", onFileEvent, true)
}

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

setupUploadBuffer()
liveSocket.connect()
window.liveSocket = liveSocket
window.studioIdleControl = setupIdleDisconnect(liveSocket)

// Side panel listing this user's pinned questions; click one to ask it. Opens with each chat on wide screens and
// stays open while you ask; "Collapse" closes it, and the composer's "Pinned" button (then Enter) opens it again.
// props: { user: string, auto: boolean }. auto = opened by the app at chat start (not by the user): then it collapses
// itself at once on phones (Chainlit shows this panel full screen there) or when the user collapsed it last time.
// Pins are written by the answer card / PinButton.jsx (same localStorage key).
import { Button } from "@/components/ui/button"
import { ArrowDown, ArrowUp, ChevronsRight, MessageSquare, X } from "lucide-react"
import { useEffect, useState } from "react"

const storageKey = () => `finops-pins:${props.user || "me"}`
const collapsedKey = () => `finops-pins-collapsed:${props.user || "me"}`

function loadPins() {
  try {
    const pins = JSON.parse(window.localStorage.getItem(storageKey()) || "[]")
    return Array.isArray(pins) ? pins.filter((q) => typeof q === "string") : []
  } catch (e) {
    return []
  }
}

function savePins(pins) {
  try {
    window.localStorage.setItem(storageKey(), JSON.stringify(pins))
  } catch (e) {
    // storage blocked: changes last until the page reloads
  }
  window.dispatchEvent(new Event("finops-pins"))
}

function setCollapsedPref(on) {
  try {
    if (on) window.localStorage.setItem(collapsedKey(), "1")
    else window.localStorage.removeItem(collapsedKey())
  } catch (e) {
    // storage blocked: the panel just opens again next time
  }
}

function collapsedPref() {
  try {
    return window.localStorage.getItem(collapsedKey()) === "1"
  } catch (e) {
    return false
  }
}

export default function PinnedQuestions() {
  const [pins, setPins] = useState([])

  const collapse = (remember) => {
    if (remember) setCollapsedPref(true)
    callAction({ name: "pins_collapse", payload: {} })
  }

  useEffect(() => {
    if (props.auto && (window.innerWidth < 768 || collapsedPref())) {
      collapse(false)
      return
    }
    if (!props.auto) setCollapsedPref(false) // the user opened it: open it with new chats again
    const sync = () => setPins(loadPins())
    sync()
    window.addEventListener("finops-pins", sync)
    window.addEventListener("storage", sync)
    return () => {
      window.removeEventListener("finops-pins", sync)
      window.removeEventListener("storage", sync)
    }
  }, [])

  const remove = (q) => savePins(pins.filter((p) => p !== q))
  const move = (i, delta) => {
    const next = [...pins]
    const j = i + delta
    if (j < 0 || j >= next.length) return
    ;[next[i], next[j]] = [next[j], next[i]]
    savePins(next)
  }

  return (
    <div className="flex flex-col gap-2 p-1">
      <div className="flex items-center justify-between">
        <span className="text-sm text-muted-foreground">{pins.length ? `${pins.length} pinned` : "None yet"}</span>
        <Button variant="ghost" size="sm" className="text-muted-foreground" title="Collapse this panel"
          onClick={() => collapse(true)}>
          <ChevronsRight className="mr-1 h-4 w-4" />Collapse
        </Button>
      </div>

      {!pins.length ? (
        <div className="rounded-lg border p-3 text-sm text-muted-foreground">
          Use <b>Pin</b> under an answer to keep a question here. Click a pinned question to ask it again.
        </div>
      ) : (
        pins.map((q, i) => (
          <div key={q} className="flex items-start gap-1 rounded-lg border bg-card p-1">
            <Button
              variant="ghost"
              className="h-auto flex-1 justify-start whitespace-normal py-2 text-left font-normal"
              title="Ask this question"
              onClick={() => sendUserMessage(q)}
            >
              <MessageSquare className="mr-2 mt-0.5 h-4 w-4 shrink-0 text-primary" />
              {q}
            </Button>
            <div className="flex flex-col">
              <Button variant="ghost" size="icon" className="h-6 w-6" title="Move up" aria-label="Move up"
                onClick={() => move(i, -1)}>
                <ArrowUp className="h-3 w-3" />
              </Button>
              <Button variant="ghost" size="icon" className="h-6 w-6" title="Move down" aria-label="Move down"
                onClick={() => move(i, 1)}>
                <ArrowDown className="h-3 w-3" />
              </Button>
            </div>
            <Button variant="ghost" size="icon" className="h-6 w-6" title="Unpin" aria-label="Unpin"
              onClick={() => remove(q)}>
              <X className="h-3 w-3" />
            </Button>
          </div>
        ))
      )}
      <p className="px-1 text-xs text-muted-foreground">Saved in this browser only.</p>
    </div>
  )
}

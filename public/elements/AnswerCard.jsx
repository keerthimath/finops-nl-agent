// The answer card under a chat answer, built by src/finops_nl/answer_card.py from rows the app already has.
// props: { card, question, user }. card = { chips, headline, chart, table, csv, source, kql, follow_ups, warning }.
// Pins share PinButton.jsx's storage (localStorage, per user). CSV is built here from the rows in the card: the
// same rows ADX returned for this user (RLS), so no new data path. Colors: the reference palette used by charts.py
// (validated on light and dark); surfaces use the theme's CSS variables.
import { Button } from "@/components/ui/button"
import { AlertTriangle, Code, Download, Filter, Pin, PinOff } from "lucide-react"
import { useEffect, useRef, useState } from "react"

const MAX_PINS = 50
const card = props.card || {}
const pinKey = () => `finops-pins:${props.user || "me"}`
const muted = "hsl(var(--muted-foreground))"
const border = "1px solid hsl(var(--border))"
const OTHER = "#898781"
const SYMBOLS = { USD: "$", CAD: "CA$", AUD: "A$", EUR: "€", GBP: "£", JPY: "¥", INR: "₹" }

function loadPins() {
  try {
    const pins = JSON.parse(window.localStorage.getItem(pinKey()) || "[]")
    return Array.isArray(pins) ? pins.filter((q) => typeof q === "string") : []
  } catch (e) {
    return []
  }
}

function savePins(pins) {
  try {
    window.localStorage.setItem(pinKey(), JSON.stringify(pins.slice(0, MAX_PINS)))
  } catch (e) {
    // storage blocked (private mode): pinning just doesn't stick
  }
  window.dispatchEvent(new Event("finops-pins"))
}

function money(v, currency) {
  if (v === null || v === undefined) return ""
  const sym = SYMBOLS[currency] || ""
  const s = Math.abs(v).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })
  return (v < 0 ? "-" : "") + (sym ? sym + s : s + " " + (currency || ""))
}

function short(v, currency) {
  const sym = SYMBOLS[currency] || ""
  const a = Math.abs(v)
  const s = a >= 1e6 ? (a / 1e6).toFixed(1) + "M" : a >= 1e3 ? (a / 1e3).toFixed(1) + "k" : a.toFixed(0)
  return (v < 0 ? "-" : "") + sym + s
}

// CSV with formula-injection guard: a cell starting with = + - @ (or tab/CR) opens as text in spreadsheet apps.
function csvCell(v) {
  if (v === null || v === undefined) return ""
  let s = typeof v === "string" ? v : String(v)
  if (typeof v === "string" && /^[=+\-@\t\r]/.test(s)) s = "'" + s
  return /[",\n\r]/.test(s) ? '"' + s.replace(/"/g, '""') + '"' : s
}

function downloadCsv() {
  const { columns = [], rows = [], filename = "finops.csv" } = card.csv || {}
  const text = [columns, ...rows].map((r) => r.map(csvCell).join(",")).join("\r\n")
  const url = URL.createObjectURL(new Blob(["﻿" + text], { type: "text/csv;charset=utf-8" }))
  const a = document.createElement("a")
  a.href = url
  a.download = filename
  a.click()
  setTimeout(() => URL.revokeObjectURL(url), 1000)
}

// plotly.js from the app (/plotly.min.js, the version the Python figures were made with), loaded once per page.
function loadPlotly() {
  if (window.Plotly) return Promise.resolve(window.Plotly)
  if (!window.__finopsPlotly) {
    window.__finopsPlotly = new Promise((resolve, reject) => {
      const s = document.createElement("script")
      s.src = "/plotly.min.js"
      s.async = true
      s.onload = () => (window.Plotly ? resolve(window.Plotly) : reject(new Error("no Plotly")))
      s.onerror = () => {
        window.__finopsPlotly = null
        reject(new Error("plotly.js failed to load"))
      }
      document.head.appendChild(s)
    })
  }
  return window.__finopsPlotly
}

// The Plotly chart with its toolbar (zoom, pan, hover, PNG download); the SVG chart if plotly.js can't load.
function PlotlyChart({ figure, fallback }) {
  const ref = useRef(null)
  const [failed, setFailed] = useState(false)
  useEffect(() => {
    let alive = true
    loadPlotly()
      .then((Plotly) => {
        if (!alive || !ref.current) return
        const layout = { ...(figure.layout || {}), autosize: true, height: figure.layout && figure.layout.height || 340,
          margin: { l: 8, r: 8, t: 8, b: 8, ...(figure.layout && figure.layout.margin || {}) } }
        Plotly.react(ref.current, figure.data || [], layout, {
          displaylogo: false, responsive: true,
          toImageButtonOptions: { filename: (card.csv && card.csv.filename || "finops").replace(/\.csv$/, "") },
        })
      })
      .catch(() => alive && setFailed(true))
    return () => {
      alive = false
      if (window.Plotly && ref.current) window.Plotly.purge(ref.current)
    }
  }, [])
  if (failed) return fallback
  return <div ref={ref} style={{ width: "100%", minHeight: 300 }} />
}

function Chip({ chip }) {
  return (
    <span title={chip.title} style={{ display: "inline-flex", alignItems: "center", gap: 6, borderRadius: 999,
      padding: "4px 12px", fontSize: 13, background: "hsl(var(--muted))", color: "hsl(var(--foreground) / 0.85)" }}>
      {chip.filtered ? <Filter className="h-3 w-3" aria-hidden="true" /> : null}
      {chip.label}
    </span>
  )
}

function Bars({ chart }) {
  const max = Math.max(...chart.bars.map((b) => b.value), 0) || 1
  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
      {chart.bars.map((b, i) => (
        <div key={i} style={{ display: "grid", gridTemplateColumns: "minmax(90px, 30%) 1fr auto", gap: 10,
          alignItems: "center", fontSize: 13 }}>
          <span title={b.label} style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap",
            color: muted }}>{b.label}</span>
          <div style={{ height: 22, borderRadius: 6, background: b.color === OTHER ? OTHER : "hsl(var(--primary))",
            width: `${Math.max(1, (Math.max(b.value, 0) / max) * 100)}%` }} />
          <span style={{ fontVariantNumeric: "tabular-nums" }}>{money(b.value, chart.currency)}</span>
        </div>
      ))}
    </div>
  )
}

function Series({ chart }) {
  const W = 640, H = 220, L = 52, R = 8, T = 10, B = 26
  const n = chart.x.length
  const stacked = chart.kind === "stacked"
  const totals = chart.x.map((_, i) => chart.series.reduce((s, ser) => s + Math.max(ser.values[i] || 0, 0), 0))
  const peak = stacked ? Math.max(...totals) : Math.max(...chart.series.flatMap((s) => s.values.map((v) => v || 0)))
  const max = peak > 0 ? peak : 1
  const y = (v) => T + (H - T - B) * (1 - v / max)
  const slot = (W - L - R) / Math.max(n, 1)
  const xc = (i) => L + slot * i + slot / 2
  const every = Math.ceil(n / 8)
  const label = `${chart.kind} chart, ${chart.series.length} series over ${n} points`
  const colorOf = (s) => (chart.series.length === 1 ? "hsl(var(--primary))" : s.color)
  return (
    <div>
      <svg viewBox={`0 0 ${W} ${H}`} role="img" aria-label={label} style={{ width: "100%", height: "auto" }}>
        {[0, 0.5, 1].map((f) => (
          <g key={f}>
            <line x1={L} x2={W - R} y1={y(max * f)} y2={y(max * f)} stroke="rgba(137,135,129,0.25)" />
            <text x={L - 6} y={y(max * f) + 4} textAnchor="end" fontSize="11" fill="#898781">{short(max * f, chart.currency)}</text>
          </g>
        ))}
        {chart.kind === "line"
          ? chart.series.map((s, k) => (
              <polyline key={k} fill="none" stroke={colorOf(s)} strokeWidth="2.5" strokeLinejoin="round"
                points={s.values.map((v, i) => (v === null ? null : `${xc(i)},${y(v)}`)).filter(Boolean).join(" ")} />
            ))
          : chart.x.map((_, i) => {
              let base = 0
              const w = Math.min(slot * 0.7, 48)
              return chart.series.map((s, k) => {
                const v = Math.max(s.values[i] || 0, 0)
                const r = <rect key={`${i}-${k}`} x={xc(i) - w / 2} width={w} y={y(base + v)}
                  height={Math.max(y(base) - y(base + v), 0)} fill={colorOf(s)} rx="4" />
                base += v
                return r
              })
            })}
        {chart.x.map((x, i) => (i % every === 0 ? (
          <text key={i} x={xc(i)} y={H - 8} textAnchor="middle" fontSize="11" fill="#898781">{x}</text>
        ) : null))}
        {chart.kind === "column" && n <= 6 ? chart.series[0].values.map((v, i) => (
          <text key={`v${i}`} x={xc(i)} y={y(v || 0) - 4} textAnchor="middle" fontSize="11" fill="#898781">
            {money(v || 0, chart.currency)}</text>
        )) : null}
      </svg>
      {chart.series.length > 1 ? (
        <div style={{ display: "flex", flexWrap: "wrap", gap: "4px 14px", fontSize: 12, color: muted }}>
          {chart.series.map((s, k) => (
            <span key={k} style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
              <span style={{ width: 10, height: 10, borderRadius: 2, background: s.color }} />{s.name}
            </span>
          ))}
        </div>
      ) : null}
    </div>
  )
}

function DataTable({ table }) {
  return (
    <div style={{ maxHeight: 360, overflow: "auto", border, borderRadius: 8 }}>
      <table style={{ width: "100%", borderCollapse: "collapse", fontSize: 13 }}>
        <thead>
          <tr>
            {table.columns.map((c, i) => (
              <th key={i} style={{ textAlign: table.numeric[i] ? "right" : "left", padding: "6px 10px", color: muted,
                fontWeight: 500, borderBottom: border, position: "sticky", top: 0, background: "hsl(var(--card))" }}>{c}</th>
            ))}
          </tr>
        </thead>
        <tbody>
          {table.rows.map((r, j) => (
            <tr key={j}>
              {r.map((v, i) => (
                <td key={i} style={{ textAlign: table.numeric[i] ? "right" : "left", padding: "6px 10px",
                  borderBottom: border, fontVariantNumeric: "tabular-nums", whiteSpace: "nowrap" }}>{v}</td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}

export default function AnswerCard() {
  const [view, setView] = useState(card.chart ? "chart" : "table")
  const [pinned, setPinned] = useState(false)
  const [showQuery, setShowQuery] = useState(false)

  useEffect(() => {
    const sync = () => setPinned(loadPins().includes(props.question))
    sync()
    window.addEventListener("finops-pins", sync)
    window.addEventListener("storage", sync)
    return () => {
      window.removeEventListener("finops-pins", sync)
      window.removeEventListener("storage", sync)
    }
  }, [])

  const togglePin = () => {
    const others = loadPins().filter((q) => q !== props.question)
    savePins(pinned ? others : [props.question, ...others])
  }
  const ask = (message) => sendUserMessage(message)
  const h = card.headline
  const change = h && h.change
  const good = change && change.direction === "down", bad = change && change.direction === "up"
  const changeStyle = { display: "inline-flex", alignItems: "center", gap: 6, borderRadius: 999, padding: "2px 10px",
    fontSize: 13, fontWeight: 500, marginTop: 4,
    color: good ? "var(--fin-good)" : bad ? "var(--fin-bad)" : muted,
    background: good ? "var(--fin-good-bg)" : bad ? "var(--fin-bad-bg)" : "hsl(var(--muted))" }
  const table = card.table || { columns: [], rows: [], numeric: [] }

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 12, marginTop: 4 }}>
      <section aria-label="Answer details" className="fin-card" style={{ border, borderRadius: 16, padding: 20,
        display: "flex", flexDirection: "column", gap: 16, background: "hsl(var(--card))" }}>
        <div style={{ display: "flex", flexWrap: "wrap", gap: 6 }}>
          {(card.chips || []).map((c, i) => <Chip key={i} chip={c} />)}
        </div>

        {card.warning ? (
          <div role="status" style={{ display: "flex", flexWrap: "wrap", gap: 10, alignItems: "center",
            justifyContent: "space-between", border: "1px solid var(--fin-bad)", borderRadius: 10, padding: "8px 12px",
            background: "var(--fin-bad-bg)", fontSize: 14 }}>
            <span style={{ display: "inline-flex", gap: 8, alignItems: "flex-start" }}>
              <AlertTriangle className="h-4 w-4" style={{ color: "var(--fin-bad)", flex: "none", marginTop: 2 }} aria-hidden="true" />
              {card.warning.text}
            </span>
            <Button variant="outline" size="sm" onClick={() => ask(card.warning.action.message)}>
              {card.warning.action.label}
            </Button>
          </div>
        ) : null}

        <div style={{ display: "flex", justifyContent: "space-between", gap: 16, alignItems: "flex-start", flexWrap: "wrap" }}>
          {h ? (
            <div>
              <div style={{ color: muted, fontSize: 13 }}>{h.label}</div>
              {h.total ? <div className="fin-total" style={{ fontSize: 38, fontWeight: 700, lineHeight: 1.15, margin: "2px 0 2px" }}>{h.total}</div> : null}
              {change ? (
                <div style={changeStyle}>
                  {change.direction === "down" ? "▼ " : change.direction === "up" ? "▲ " : ""}{change.text}
                </div>
              ) : null}
              {h.note ? <div style={{ color: muted, fontSize: 12, marginTop: 2 }}>{h.note}</div> : null}
            </div>
          ) : <div />}
          {card.chart ? (
            <div role="group" aria-label="View" style={{ display: "flex", gap: 2, borderRadius: 10, padding: 3,
              background: "hsl(var(--muted))" }}>
              {["chart", "table"].map((v) => (
                <Button key={v} size="sm" variant="ghost" aria-pressed={view === v} onClick={() => setView(v)}
                  style={view === v ? { background: "hsl(var(--card))", boxShadow: "var(--fin-card-shadow)" }
                    : { color: muted }}>{v === "chart" ? "Chart" : "Table"}</Button>
              ))}
            </div>
          ) : null}
        </div>

        {view === "chart" && card.chart ? (
          card.figure ? (
            <PlotlyChart figure={card.figure}
              fallback={card.chart.kind === "bar" ? <Bars chart={card.chart} /> : <Series chart={card.chart} />} />
          ) : (card.chart.kind === "bar" ? <Bars chart={card.chart} /> : <Series chart={card.chart} />)
        ) : <DataTable table={table} />}
        {view === "table" && table.total_rows > table.shown ? (
          <div style={{ fontSize: 12, color: muted }}>
            Showing {table.shown} of {table.total_rows} rows. The CSV has {card.csv && card.csv.capped ? "the first 500" : "all of them"}.
          </div>
        ) : null}

        <div style={{ borderTop: border, paddingTop: 8, display: "flex", flexWrap: "wrap", gap: 8,
          justifyContent: "space-between", alignItems: "center", fontSize: 13, color: muted }}>
          <span>
            {card.source}
            {card.kql ? <> · <button onClick={() => setShowQuery(!showQuery)} style={{ background: "none", border: 0,
              padding: 0, color: "hsl(var(--primary))", cursor: "pointer", font: "inherit" }}
              aria-expanded={showQuery}>{showQuery ? "Hide query" : "View query"}</button></> : null}
          </span>
          <div style={{ display: "flex", gap: 6 }}>
            <Button variant="outline" size="sm" onClick={downloadCsv}><Download className="h-4 w-4 mr-1" />CSV</Button>
            <Button variant="outline" size="sm" onClick={togglePin} aria-pressed={pinned}>
              {pinned ? <PinOff className="h-4 w-4 mr-1" /> : <Pin className="h-4 w-4 mr-1" />}{pinned ? "Unpin" : "Pin"}
            </Button>
          </div>
        </div>
        {showQuery ? (
          <pre style={{ margin: 0, padding: 10, border, borderRadius: 8, fontSize: 12, overflow: "auto", maxHeight: 260,
            whiteSpace: "pre-wrap" }}>{card.kql}</pre>
        ) : null}
      </section>

      {(card.follow_ups || []).length ? (
        <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
          <div style={{ fontSize: 13, color: muted }}>Ask next</div>
          <div style={{ display: "flex", flexWrap: "wrap", gap: 8 }}>
            {card.follow_ups.map((f, i) => (
              <Button key={i} variant="outline" size="sm" className="rounded-full" title={f.message}
                onClick={() => ask(f.message)}>{f.label}</Button>
            ))}
          </div>
        </div>
      ) : null}
    </div>
  )
}

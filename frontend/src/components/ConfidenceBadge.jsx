import { Gauge } from 'lucide-react'

/**
 * Displays an estimated AI confidence score from 0 to 100.
 * Treated clearly as an estimated grounding indicator, not a calibrated probability.
 */
export default function ConfidenceBadge({ score, variant = 'light', className = '' }) {
  if (score === null || score === undefined || Number.isNaN(Number(score))) {
    return null
  }
  const raw = Number(score)
  const pct = raw > 0 && raw <= 1 ? Math.round(raw * 100) : Math.max(0, Math.min(100, Math.round(raw)))

  let style = ''
  if (variant === 'dark') {
    style =
      pct >= 80
        ? 'bg-emerald-400/20 text-emerald-100 border-emerald-300/40'
        : pct >= 50
        ? 'bg-amber-400/20 text-amber-100 border-amber-300/40'
        : 'bg-rose-400/20 text-rose-100 border-rose-300/40'
  } else {
    style =
      pct >= 80
        ? 'bg-emerald-50 text-emerald-700 border-emerald-200'
        : pct >= 50
        ? 'bg-amber-50 text-amber-700 border-amber-200'
        : 'bg-rose-50 text-rose-700 border-rose-200'
  }

  return (
    <span
      title="Estimated AI confidence indicator (0–100) based on knowledge grounding — not a statistically calibrated probability."
      className={`inline-flex items-center gap-1 text-[11px] font-semibold px-2 py-0.5 rounded-full border ${style} ${className}`}
    >
      <Gauge size={11} />
      <span>Confidence: {pct}/100</span>
    </span>
  )
}

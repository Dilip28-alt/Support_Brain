import { useEffect, useState } from 'react'
import api from '../services/api.js'
import toast from 'react-hot-toast'
import {
  BarChart, Bar, LineChart, Line, XAxis, YAxis, CartesianGrid,
  Tooltip, Legend, ResponsiveContainer
} from 'recharts'
import {
  TrendingUp, TrendingDown, MessageSquare, BookOpen, HelpCircle,
  Brain, UserCheck, AlertTriangle, PlusCircle, X, Loader2,
  Mail, Send, Clock, CheckCircle2
} from 'lucide-react'

function StatCard({ label, value, Icon, colorClass }) {
  return (
    <div className="card">
      <div className="flex items-center justify-between mb-2">
        <p className="text-sm text-gray-500">{label}</p>
        <div className={`w-9 h-9 rounded-lg flex items-center justify-center ${colorClass}`}>
          <Icon size={18} className="text-white" />
        </div>
      </div>
      <p className="text-3xl font-bold text-gray-900">{value ?? 0}</p>
    </div>
  )
}

function AddGapAnswerModal({ gap, onClose, onSaved }) {
  const [answer, setAnswer] = useState('')
  const [submitting, setSubmitting] = useState(false)

  const handleSubmit = async (e) => {
    e.preventDefault()
    if (submitting) return
    if (!answer.trim() || answer.trim().length < 2) {
      toast.error('Please enter a valid answer')
      return
    }
    setSubmitting(true)
    try {
      const { data } = await api.post('/analytics/knowledge-gaps/add-answer', {
        question: gap.question,
        answer: answer.trim(),
        pending_question_ids: gap.pending_question_ids || [],
      })
      toast.success(data.message || 'Answer added to Knowledge Brain!')
      onSaved()
      onClose()
    } catch (err) {
      toast.error(err.response?.data?.detail || 'Failed to add answer to Brain')
    } finally {
      setSubmitting(false)
    }
  }

  return (
    <div className="fixed inset-0 bg-slate-900/50 backdrop-blur-sm flex items-center justify-center z-50 p-4">
      <div className="bg-white rounded-2xl shadow-2xl w-full max-w-xl border border-slate-200 overflow-hidden">
        <div className="p-5 bg-gradient-to-r from-blue-600 to-indigo-600 text-white flex items-center justify-between">
          <div>
            <h3 className="font-semibold text-base flex items-center gap-2">
              <Brain size={18} />
              Add Answer to Knowledge Brain
            </h3>
            <p className="text-xs text-blue-100 mt-0.5">
              Indexes this Q&amp;A with vector embeddings so future customer chats &amp; emails are answered automatically.
            </p>
          </div>
          <button
            type="button"
            onClick={onClose}
            className="p-1 rounded-lg hover:bg-white/10 text-white/80 hover:text-white"
          >
            <X size={18} />
          </button>
        </div>

        <form onSubmit={handleSubmit}>
          <div className="p-6 space-y-4">
            <div>
              <label className="text-xs font-semibold text-slate-500 uppercase tracking-wider block mb-1">
                Unanswered Customer Question ({gap.occurrences}x in last 7 days)
              </label>
              <div className="text-sm font-medium text-slate-900 bg-slate-50 rounded-xl p-3.5 border border-slate-200 whitespace-pre-wrap">
                {gap.question}
              </div>
            </div>

            <div>
              <label className="text-xs font-semibold text-emerald-700 uppercase tracking-wider block mb-1">
                Correct Verified Answer *
              </label>
              <textarea
                required
                rows={4}
                value={answer}
                onChange={(e) => setAnswer(e.target.value)}
                placeholder="Write the complete, accurate answer Support Brain should use for this question…"
                className="w-full bg-slate-50 focus:bg-white text-slate-800 border border-slate-300 rounded-xl p-3 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500 resize-none"
              />
            </div>
          </div>

          <div className="p-4 bg-slate-50 border-t border-slate-200 flex gap-2 justify-end">
            <button
              type="button"
              onClick={onClose}
              disabled={submitting}
              className="px-4 py-2 rounded-xl text-sm font-medium text-slate-600 hover:bg-slate-200/60 transition-colors"
            >
              Cancel
            </button>
            <button
              type="submit"
              disabled={submitting || !answer.trim()}
              className="bg-blue-600 hover:bg-blue-700 disabled:opacity-50 text-white px-5 py-2 rounded-xl text-sm font-semibold flex items-center gap-2 shadow-sm transition-colors"
            >
              {submitting ? <Loader2 size={15} className="animate-spin" /> : <Brain size={15} />}
              {submitting ? 'Indexing to Brain…' : 'Save & Index to Brain'}
            </button>
          </div>
        </form>
      </div>
    </div>
  )
}

export default function AnalyticsPage() {
  const [data, setData] = useState(null)
  const [loading, setLoading] = useState(true)

  // Feature 16: Knowledge Gaps
  const [gaps, setGaps] = useState([])
  const [loadingGaps, setLoadingGaps] = useState(true)
  const [selectedGap, setSelectedGap] = useState(null)

  // Feature 17: Daily Summary
  const [summaryPreview, setSummaryPreview] = useState(null)
  const [sendingSummary, setSendingSummary] = useState(false)

  const loadGaps = () => {
    setLoadingGaps(true)
    api.get('/analytics/knowledge-gaps')
      .then((r) => setGaps(Array.isArray(r.data?.gaps) ? r.data.gaps : []))
      .catch(() => setGaps([]))
      .finally(() => setLoadingGaps(false))
  }

  const loadSummaryPreview = () => {
    api.get('/analytics/daily-summary/preview')
      .then((r) => setSummaryPreview(r.data))
      .catch(() => {})
  }

  useEffect(() => {
    api.get('/analytics/summary').then((r) => setData(r.data)).finally(() => setLoading(false))
    loadGaps()
    loadSummaryPreview()
  }, [])

  const handleSendSummaryNow = async () => {
    if (sendingSummary) return
    setSendingSummary(true)
    try {
      const { data: res } = await api.post('/analytics/daily-summary/send-now')
      toast.success(res.message || 'Daily summary email sent!')
      loadSummaryPreview()
    } catch (err) {
      toast.error(err.response?.data?.detail || 'Failed to send daily summary email')
    } finally {
      setSendingSummary(false)
    }
  }

  if (loading) return <div className="p-8 text-gray-400 text-sm">Loading analytics…</div>
  if (!data) return <div className="p-8 text-red-500 text-sm">Failed to load analytics.</div>

  const weekly = data.weekly_trends || []
  const lastDelivery = summaryPreview?.recent_deliveries?.[0]

  return (
    <div className="p-8">
      <div className="flex flex-wrap items-center justify-between gap-4 mb-6">
        <h1 className="text-2xl font-bold text-gray-900">Analytics</h1>

        {/* Feature 17: Daily Summary Send Now Quick Action */}
        <div className="flex flex-wrap items-center gap-3">
          <span className="text-xs text-gray-500 flex items-center gap-1 bg-white border border-gray-200 px-3 py-1.5 rounded-lg">
            <Clock size={13} className="text-blue-600" />
            Daily Summary: <strong>3:00 PM IST</strong>
          </span>
          <button
            onClick={handleSendSummaryNow}
            disabled={sendingSummary}
            className="bg-blue-600 hover:bg-blue-700 disabled:opacity-50 text-white px-4 py-2 rounded-xl text-xs font-semibold flex items-center gap-2 shadow-sm transition-colors"
          >
            {sendingSummary ? <Loader2 size={14} className="animate-spin" /> : <Send size={14} />}
            {sendingSummary ? 'Sending Summary…' : 'Send Now'}
          </button>
        </div>
      </div>

      {/* Existing Summary cards (preserved untouched) */}
      <div className="grid grid-cols-2 lg:grid-cols-3 xl:grid-cols-4 gap-4 mb-8">
        <StatCard label="Total Questions"   value={data.total_questions}      Icon={MessageSquare} colorClass="bg-blue-500" />
        <StatCard label="AI Answers"        value={data.total_ai_answers}     Icon={Brain}         colorClass="bg-brand-600" />
        <StatCard label="Owner Answers"     value={data.total_owner_answers}  Icon={UserCheck}     colorClass="bg-indigo-600" />
        <StatCard label="Good Answers"      value={data.good_answers}         Icon={TrendingUp}    colorClass="bg-green-500" />
        <StatCard label="Bad Answers"       value={data.bad_answers}          Icon={TrendingDown}  colorClass="bg-red-500" />
        <StatCard label="Pending Questions" value={data.pending_questions}    Icon={HelpCircle}    colorClass="bg-yellow-500" />
        <StatCard label="Lessons Created"   value={data.lessons_created}      Icon={BookOpen}      colorClass="bg-purple-500" />
        <StatCard label="Lessons Used"      value={data.lessons_used}         Icon={BookOpen}      colorClass="bg-indigo-500" />
        <StatCard
          label="Answer Quality"
          value={data.total_ai_answers > 0
            ? `${Math.round((data.good_answers / Math.max(data.good_answers + data.bad_answers, 1)) * 100)}%`
            : '—'}
          Icon={TrendingUp}
          colorClass="bg-teal-500"
        />
      </div>

      {/* Feature 16: Knowledge Gaps Card (Top 5 Unanswered in Last 7 Days) */}
      <div className="card mb-6 border border-amber-200/80">
        <div className="flex flex-wrap items-center justify-between gap-3 mb-4">
          <div className="flex items-center gap-2.5">
            <div className="w-9 h-9 rounded-lg bg-amber-100 text-amber-700 flex items-center justify-center">
              <AlertTriangle size={18} />
            </div>
            <div>
              <h2 className="text-base font-semibold text-gray-900">Knowledge Gaps (Last 7 Days)</h2>
              <p className="text-xs text-gray-500">
                Top 5 repeated unanswered questions that went to Pending because your Knowledge Brain lacked an answer.
              </p>
            </div>
          </div>
          <span className="text-[11px] font-medium text-amber-800 bg-amber-50 border border-amber-200 px-2.5 py-1 rounded-full">
            IST 7-Day Window
          </span>
        </div>

        {loadingGaps ? (
          <div className="flex items-center gap-2 text-xs text-gray-400 py-6">
            <Loader2 size={15} className="animate-spin" /> Analyzing unanswered questions…
          </div>
        ) : gaps.length === 0 ? (
          <div className="p-6 text-center bg-slate-50 rounded-xl border border-slate-100">
            <CheckCircle2 size={24} className="text-emerald-500 mx-auto mb-1.5" />
            <p className="text-sm font-medium text-slate-700">No Knowledge Gaps in the last 7 days!</p>
            <p className="text-xs text-slate-400 mt-0.5">
              Unanswered customer questions that route to Pending will be grouped and listed here.
            </p>
          </div>
        ) : (
          <div className="divide-y divide-gray-100">
            {gaps.map((gap, idx) => (
              <div
                key={`${gap.question}-${idx}`}
                className="py-3.5 flex flex-col sm:flex-row sm:items-center justify-between gap-3"
              >
                <div className="min-w-0 flex-1">
                  <div className="flex flex-wrap items-center gap-2 mb-1">
                    <span className="inline-flex items-center px-2 py-0.5 rounded-full text-xs font-bold bg-amber-100 text-amber-800">
                      #{idx + 1} · {gap.occurrences} {gap.occurrences === 1 ? 'occurrence' : 'occurrences'}
                    </span>
                    {(gap.sources || []).map((src) => (
                      <span
                        key={src}
                        className="text-[10px] font-semibold uppercase px-1.5 py-0.5 rounded bg-slate-100 text-slate-600"
                      >
                        {src}
                      </span>
                    ))}
                  </div>
                  <p className="text-sm font-medium text-gray-900 break-words">{gap.question}</p>
                </div>

                <button
                  onClick={() => setSelectedGap(gap)}
                  className="shrink-0 bg-blue-600 hover:bg-blue-700 text-white px-3.5 py-2 rounded-xl text-xs font-semibold flex items-center gap-1.5 shadow-sm transition-colors"
                >
                  <PlusCircle size={14} />
                  Add answer to Brain
                </button>
              </div>
            ))}
          </div>
        )}
      </div>

      {/* Feature 17: Daily Summary Digest Preview Card */}
      {summaryPreview?.metrics && (
        <div className="card mb-6 bg-gradient-to-br from-slate-50 to-blue-50/40 border border-blue-100">
          <div className="flex flex-wrap items-center justify-between gap-3 mb-3">
            <div className="flex items-center gap-2.5">
              <div className="w-9 h-9 rounded-lg bg-blue-600 text-white flex items-center justify-center">
                <Mail size={18} />
              </div>
              <div>
                <h2 className="text-base font-semibold text-gray-900">Daily Summary Email Digest</h2>
                <p className="text-xs text-gray-500">
                  Reporting Period: <strong>{summaryPreview.metrics.reporting_period}</strong> · Scheduled daily at 3:00 PM IST
                </p>
              </div>
            </div>
            {lastDelivery && (
              <span
                className={`text-[11px] font-semibold px-2.5 py-1 rounded-full border ${
                  lastDelivery.status === 'sent'
                    ? 'bg-emerald-50 text-emerald-700 border-emerald-200'
                    : 'bg-rose-50 text-rose-700 border-rose-200'
                }`}
              >
                Last ({lastDelivery.trigger_type}): {lastDelivery.status.toUpperCase()} · {lastDelivery.recipient_email}
              </span>
            )}
          </div>

          <div className="grid grid-cols-2 md:grid-cols-4 gap-3 text-xs">
            <div className="bg-white p-3 rounded-xl border border-slate-200">
              <span className="text-slate-500 block">Pending Questions</span>
              <span className="text-lg font-bold text-slate-900">{summaryPreview.metrics.pending_questions}</span>
            </div>
            <div className="bg-white p-3 rounded-xl border border-slate-200">
              <span className="text-slate-500 block">Auto-Sent Emails</span>
              <span className="text-lg font-bold text-emerald-700">{summaryPreview.metrics.auto_sent_emails}</span>
            </div>
            <div className="bg-white p-3 rounded-xl border border-slate-200">
              <span className="text-slate-500 block">Bad Answers</span>
              <span className="text-lg font-bold text-rose-700">{summaryPreview.metrics.bad_answers}</span>
            </div>
            <div className="bg-white p-3 rounded-xl border border-slate-200">
              <span className="text-slate-500 block">Top Knowledge Gap</span>
              <span className="text-xs font-semibold text-slate-900 line-clamp-2 mt-0.5 block">
                {summaryPreview.metrics.top_knowledge_gap
                  ? `${summaryPreview.metrics.top_knowledge_gap.question} (${summaryPreview.metrics.top_knowledge_gap.occurrences}x)`
                  : 'None'}
              </span>
            </div>
          </div>
        </div>
      )}

      {/* Weekly Q&A trend */}
      <div className="card mb-6">
        <h2 className="text-base font-semibold text-gray-900 mb-4">Weekly Questions & Answers</h2>
        <ResponsiveContainer width="100%" height={260}>
          <BarChart data={weekly} margin={{ top: 5, right: 20, left: 0, bottom: 5 }}>
            <CartesianGrid strokeDasharray="3 3" stroke="#f0f0f0" />
            <XAxis dataKey="week_start" tick={{ fontSize: 11 }} />
            <YAxis tick={{ fontSize: 11 }} allowDecimals={false} />
            <Tooltip />
            <Legend />
            <Bar dataKey="total_questions" name="Questions" fill="#3b82f6" radius={[4,4,0,0]} />
            <Bar dataKey="ai_answered"     name="AI Answered" fill="#8b5cf6" radius={[4,4,0,0]} />
            <Bar dataKey="owner_answered"  name="Owner Answered" fill="#6366f1" radius={[4,4,0,0]} />
          </BarChart>
        </ResponsiveContainer>
      </div>

      {/* Answer quality trend */}
      <div className="card mb-6">
        <h2 className="text-base font-semibold text-gray-900 mb-4">Answer Quality Trend</h2>
        <ResponsiveContainer width="100%" height={260}>
          <LineChart data={weekly} margin={{ top: 5, right: 20, left: 0, bottom: 5 }}>
            <CartesianGrid strokeDasharray="3 3" stroke="#f0f0f0" />
            <XAxis dataKey="week_start" tick={{ fontSize: 11 }} />
            <YAxis tick={{ fontSize: 11 }} allowDecimals={false} />
            <Tooltip />
            <Legend />
            <Line type="monotone" dataKey="good_answers" name="Good" stroke="#22c55e" strokeWidth={2} dot={{ r: 4 }} />
            <Line type="monotone" dataKey="bad_answers"  name="Bad"  stroke="#ef4444" strokeWidth={2} dot={{ r: 4 }} />
            <Line type="monotone" dataKey="pending"      name="Pending" stroke="#f59e0b" strokeWidth={2} strokeDasharray="4 4" />
          </LineChart>
        </ResponsiveContainer>
      </div>

      {/* Lesson usage trend */}
      <div className="card">
        <h2 className="text-base font-semibold text-gray-900 mb-4">Lesson Usage Over Time</h2>
        <ResponsiveContainer width="100%" height={200}>
          <BarChart data={weekly} margin={{ top: 5, right: 20, left: 0, bottom: 5 }}>
            <CartesianGrid strokeDasharray="3 3" stroke="#f0f0f0" />
            <XAxis dataKey="week_start" tick={{ fontSize: 11 }} />
            <YAxis tick={{ fontSize: 11 }} allowDecimals={false} />
            <Tooltip />
            <Legend />
            <Bar dataKey="lessons_created" name="Created" fill="#8b5cf6" radius={[4,4,0,0]} />
            <Bar dataKey="lessons_used"    name="Used"    fill="#6366f1" radius={[4,4,0,0]} />
          </BarChart>
        </ResponsiveContainer>
      </div>

      {/* Feature 16 Modal: Add Answer to Knowledge Brain */}
      {selectedGap && (
        <AddGapAnswerModal
          gap={selectedGap}
          onClose={() => setSelectedGap(null)}
          onSaved={() => {
            loadGaps()
            loadSummaryPreview()
          }}
        />
      )}
    </div>
  )
}

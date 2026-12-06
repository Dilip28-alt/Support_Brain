import { useEffect, useState } from 'react'
import { useAuth } from '../hooks/useAuth.jsx'
import api from '../services/api.js'
import {
  Copy, Check, ExternalLink, ShieldCheck, Key, Code, Building, Cpu,
  Gauge, ShieldAlert, Plus, X, Mail, Send, Loader2, Save
} from 'lucide-react'
import toast from 'react-hot-toast'

const SUGGESTED_SENSITIVE_WORDS = ['refund', 'cancel', 'complaint', 'legal']

export default function SettingsPage() {
  const { user } = useAuth()
  const [copiedToken, setCopiedToken] = useState(false)
  const [copiedLink, setCopiedLink] = useState(false)
  const [copiedSnippet, setCopiedSnippet] = useState(false)

  // Bonus Features (Steps 14, 15, 17) state
  const [loadingSettings, setLoadingSettings] = useState(true)
  const [confidenceThreshold, setConfidenceThreshold] = useState(70)
  const [savingThreshold, setSavingThreshold] = useState(false)

  const [sensitiveWords, setSensitiveWords] = useState([])
  const [newWord, setNewWord] = useState('')
  const [updatingWords, setUpdatingWords] = useState(false)

  const [dailySummaryEnabled, setDailySummaryEnabled] = useState(true)
  const [dailySummaryEmail, setDailySummaryEmail] = useState('')
  const [ownerEmail, setOwnerEmail] = useState('')
  const [savingSummarySettings, setSavingSummarySettings] = useState(false)
  const [sendingSummaryNow, setSendingSummaryNow] = useState(false)

  const publicChatUrl = `${window.location.origin}/chat/${user?.business_slug || ''}`
  const widgetToken = user?.widget_token || 'sb_pub_default'
  const backendUrl = import.meta.env.VITE_BACKEND_URL || 'http://localhost:8000'

  const embedSnippet = `<script src="${backendUrl}/widget.js"
        data-business-token="${widgetToken}"
        data-backend-url="${backendUrl}"></script>`

  useEffect(() => {
    api.get('/settings')
      .then(({ data }) => {
        setConfidenceThreshold(data.confidence_threshold ?? 70)
        setSensitiveWords(Array.isArray(data.never_auto_send_words) ? data.never_auto_send_words : [])
        setDailySummaryEnabled(data.daily_summary_enabled ?? true)
        setDailySummaryEmail(data.daily_summary_email || '')
        setOwnerEmail(data.owner_email || user?.email || '')
      })
      .catch(() => {
        toast.error('Failed to load workspace AI safety settings')
      })
      .finally(() => setLoadingSettings(false))
  }, [user?.email])

  const copyToClipboard = (text, type) => {
    navigator.clipboard.writeText(text)
    if (type === 'token') {
      setCopiedToken(true)
      setTimeout(() => setCopiedToken(false), 2000)
    } else if (type === 'link') {
      setCopiedLink(true)
      setTimeout(() => setCopiedLink(false), 2000)
    } else if (type === 'snippet') {
      setCopiedSnippet(true)
      setTimeout(() => setCopiedSnippet(false), 2000)
    }
    toast.success('Copied to clipboard!')
  }

  const handleSaveThreshold = async () => {
    const num = Number(confidenceThreshold)
    if (Number.isNaN(num) || num < 0 || num > 100) {
      toast.error('Confidence threshold must be between 0 and 100')
      return
    }
    setSavingThreshold(true)
    try {
      const { data } = await api.patch('/settings', { confidence_threshold: Math.round(num) })
      setConfidenceThreshold(data.confidence_threshold)
      toast.success(`Confidence threshold updated to ${data.confidence_threshold}/100!`)
    } catch (err) {
      toast.error(err.response?.data?.detail || 'Failed to save confidence threshold')
    } finally {
      setSavingThreshold(false)
    }
  }

  const handleAddWord = async (wordToAdd = newWord) => {
    const cleaned = (wordToAdd || '').trim().toLowerCase()
    if (!cleaned) {
      toast.error('Enter a sensitive word first')
      return
    }
    if (sensitiveWords.includes(cleaned)) {
      toast('Word is already in your never-auto-send list')
      setNewWord('')
      return
    }
    setUpdatingWords(true)
    try {
      const { data } = await api.post('/settings/sensitive-words', { word: cleaned })
      setSensitiveWords(data.never_auto_send_words || [])
      if (wordToAdd === newWord) setNewWord('')
      toast.success(`Added "${cleaned}" to never-auto-send safety list`)
    } catch (err) {
      toast.error(err.response?.data?.detail || 'Failed to add sensitive word')
    } finally {
      setUpdatingWords(false)
    }
  }

  const handleRemoveWord = async (word) => {
    setUpdatingWords(true)
    try {
      const { data } = await api.delete(`/settings/sensitive-words/${encodeURIComponent(word)}`)
      setSensitiveWords(data.never_auto_send_words || [])
      toast.success(`Removed "${word}" from safety list`)
    } catch (err) {
      toast.error(err.response?.data?.detail || 'Failed to remove sensitive word')
    } finally {
      setUpdatingWords(false)
    }
  }

  const handleSaveDailySummarySettings = async () => {
    setSavingSummarySettings(true)
    try {
      const { data } = await api.patch('/settings', {
        daily_summary_enabled: dailySummaryEnabled,
        daily_summary_email: dailySummaryEmail.trim(),
      })
      setDailySummaryEnabled(data.daily_summary_enabled)
      setDailySummaryEmail(data.daily_summary_email || '')
      toast.success('Daily summary settings saved!')
    } catch (err) {
      toast.error(err.response?.data?.detail || 'Failed to save daily summary settings')
    } finally {
      setSavingSummarySettings(false)
    }
  }

  const handleSendSummaryNow = async () => {
    if (sendingSummaryNow) return
    setSendingSummaryNow(true)
    try {
      const { data } = await api.post('/analytics/daily-summary/send-now')
      toast.success(data.message || 'Daily summary email sent!')
    } catch (err) {
      toast.error(err.response?.data?.detail || 'Failed to send daily summary email')
    } finally {
      setSendingSummaryNow(false)
    }
  }

  return (
    <div className="p-8 max-w-4xl">
      <div className="mb-8">
        <h1 className="text-2xl font-bold text-slate-900 tracking-tight">Workspace Settings</h1>
        <p className="text-sm text-slate-500 mt-1">
          Manage your business identity, AI confidence threshold, Gmail auto-send safety rules, daily summaries, and widget security tokens.
        </p>
      </div>

      <div className="space-y-6">
        {/* Feature 14: AI Confidence Threshold (Gmail Auto Mode) */}
        <div className="bg-white rounded-2xl border border-slate-200 p-6 shadow-xs">
          <div className="flex items-center gap-3 mb-5 pb-4 border-b border-slate-100">
            <div className="w-10 h-10 rounded-xl bg-emerald-50 flex items-center justify-center text-emerald-600">
              <Gauge size={20} />
            </div>
            <div>
              <h2 className="text-base font-semibold text-slate-900">AI Confidence Threshold (Gmail Auto Mode)</h2>
              <p className="text-xs text-slate-500">
                In Gmail Auto Mode, replies are automatically sent only when the AI confidence score (0–100) meets or exceeds this threshold. Lower-scoring drafts route to Pending.
              </p>
            </div>
          </div>

          {loadingSettings ? (
            <div className="flex items-center gap-2 text-xs text-slate-400 py-3">
              <Loader2 size={14} className="animate-spin" /> Loading threshold settings…
            </div>
          ) : (
            <div className="space-y-4">
              <div className="flex flex-wrap items-center gap-4">
                <input
                  type="range"
                  min={0}
                  max={100}
                  value={confidenceThreshold}
                  onChange={(e) => setConfidenceThreshold(Number(e.target.value))}
                  className="flex-1 min-w-[200px] accent-blue-600 cursor-pointer"
                />
                <div className="flex items-center gap-2">
                  <input
                    type="number"
                    min={0}
                    max={100}
                    value={confidenceThreshold}
                    onChange={(e) => {
                      const val = e.target.value === '' ? 0 : Math.max(0, Math.min(100, Number(e.target.value)))
                      setConfidenceThreshold(val)
                    }}
                    className="w-20 px-3 py-2 text-sm font-bold text-center text-slate-900 bg-slate-50 border border-slate-300 rounded-xl focus:outline-none focus:ring-2 focus:ring-blue-500"
                  />
                  <span className="text-xs font-semibold text-slate-500">/ 100</span>
                </div>
                <button
                  onClick={handleSaveThreshold}
                  disabled={savingThreshold}
                  className="bg-blue-600 hover:bg-blue-700 disabled:opacity-50 text-white px-4 py-2 rounded-xl text-xs font-semibold flex items-center gap-1.5 shadow-sm transition-colors"
                >
                  {savingThreshold ? <Loader2 size={14} className="animate-spin" /> : <Save size={14} />}
                  Save Threshold
                </button>
              </div>
              <div className="flex flex-wrap gap-2 text-[11px] text-slate-500">
                <span className="bg-slate-100 px-2.5 py-1 rounded-lg">
                  Example: Threshold <strong>50</strong> auto-sends drafts scoring ≥ 50
                </span>
                <span className="bg-slate-100 px-2.5 py-1 rounded-lg">
                  Threshold <strong>95</strong> routes a 90/100 draft to Pending for review
                </span>
              </div>
            </div>
          )}
        </div>

        {/* Feature 15: Never-Auto-Send Sensitive Words */}
        <div className="bg-white rounded-2xl border border-slate-200 p-6 shadow-xs">
          <div className="flex items-center gap-3 mb-5 pb-4 border-b border-slate-100">
            <div className="w-10 h-10 rounded-xl bg-rose-50 flex items-center justify-center text-rose-600">
              <ShieldAlert size={20} />
            </div>
            <div>
              <h2 className="text-base font-semibold text-slate-900">Never-Auto-Send Sensitive Words</h2>
              <p className="text-xs text-slate-500">
                Incoming emails containing any of these words (case-insensitive, whole-word matching across subject &amp; body) are NEVER auto-sent—even at 100% confidence—and are flagged with a red warning in Pending.
              </p>
            </div>
          </div>

          <div className="space-y-4">
            <form
              onSubmit={(e) => {
                e.preventDefault()
                handleAddWord(newWord)
              }}
              className="flex flex-wrap items-center gap-2"
            >
              <input
                type="text"
                value={newWord}
                onChange={(e) => setNewWord(e.target.value)}
                placeholder="Add sensitive word (e.g., refund, cancel, legal)…"
                className="flex-1 min-w-[220px] bg-slate-50 focus:bg-white border border-slate-300 text-slate-800 text-sm px-3.5 py-2 rounded-xl focus:outline-none focus:ring-2 focus:ring-rose-500"
              />
              <button
                type="submit"
                disabled={updatingWords || !newWord.trim()}
                className="bg-rose-600 hover:bg-rose-700 disabled:opacity-50 text-white px-4 py-2 rounded-xl text-xs font-semibold flex items-center gap-1.5 shadow-sm transition-colors"
              >
                {updatingWords ? <Loader2 size={14} className="animate-spin" /> : <Plus size={14} />}
                Add Word
              </button>
            </form>

            {/* Quick-add suggestions */}
            <div className="flex flex-wrap items-center gap-2 text-xs">
              <span className="text-slate-400">Quick add:</span>
              {SUGGESTED_SENSITIVE_WORDS.map((w) => {
                const alreadyAdded = sensitiveWords.includes(w)
                return (
                  <button
                    key={w}
                    type="button"
                    disabled={updatingWords || alreadyAdded}
                    onClick={() => handleAddWord(w)}
                    className={`px-2.5 py-1 rounded-lg border text-xs font-medium transition-colors ${
                      alreadyAdded
                        ? 'bg-slate-100 text-slate-400 border-slate-200 cursor-not-allowed'
                        : 'bg-white hover:bg-rose-50 text-slate-700 hover:text-rose-700 border-slate-200 hover:border-rose-200'
                    }`}
                  >
                    + {w}
                  </button>
                )
              })}
            </div>

            {/* Active configured words */}
            <div className="pt-2">
              {sensitiveWords.length === 0 ? (
                <p className="text-xs text-slate-400 italic">
                  No sensitive words configured yet. Add words like "refund" or "legal" to enforce safety routing.
                </p>
              ) : (
                <div className="flex flex-wrap gap-2">
                  {sensitiveWords.map((word) => (
                    <span
                      key={word}
                      className="inline-flex items-center gap-1.5 bg-rose-50 text-rose-800 border border-rose-200 px-3 py-1 rounded-full text-xs font-semibold"
                    >
                      <span>{word}</span>
                      <button
                        type="button"
                        onClick={() => handleRemoveWord(word)}
                        disabled={updatingWords}
                        className="text-rose-500 hover:text-rose-800 p-0.5 rounded-full hover:bg-rose-100 transition-colors"
                        title={`Remove "${word}"`}
                      >
                        <X size={12} />
                      </button>
                    </span>
                  ))}
                </div>
              )}
            </div>
          </div>
        </div>

        {/* Feature 17: Daily Summary Email Settings (9:00 AM IST) */}
        <div className="bg-white rounded-2xl border border-slate-200 p-6 shadow-xs">
          <div className="flex flex-wrap items-center justify-between gap-3 mb-5 pb-4 border-b border-slate-100">
            <div className="flex items-center gap-3">
              <div className="w-10 h-10 rounded-xl bg-amber-50 flex items-center justify-center text-amber-600">
                <Mail size={20} />
              </div>
              <div>
                <h2 className="text-base font-semibold text-slate-900">Daily Summary Email (9:00 AM IST)</h2>
                <p className="text-xs text-slate-500">
                  Receive an automated daily digest of pending questions, auto-sent emails, bad answers, and your top knowledge gap.
                </p>
              </div>
            </div>
            <button
              onClick={handleSendSummaryNow}
              disabled={sendingSummaryNow}
              className="bg-indigo-600 hover:bg-indigo-700 disabled:opacity-50 text-white px-4 py-2 rounded-xl text-xs font-semibold flex items-center gap-1.5 shadow-sm transition-colors"
            >
              {sendingSummaryNow ? <Loader2 size={14} className="animate-spin" /> : <Send size={14} />}
              {sendingSummaryNow ? 'Sending…' : 'Send Now'}
            </button>
          </div>

          <div className="space-y-4">
            <label className="flex items-center gap-2.5 text-sm text-slate-700 cursor-pointer">
              <input
                type="checkbox"
                checked={dailySummaryEnabled}
                onChange={(e) => setDailySummaryEnabled(e.target.checked)}
                className="w-4 h-4 rounded border-slate-300 text-blue-600 focus:ring-blue-500"
              />
              <span className="font-medium">Automatically send daily summary at 9:00 AM IST</span>
            </label>

            <div className="flex flex-wrap items-end gap-3">
              <div className="flex-1 min-w-[240px]">
                <label className="text-xs font-semibold text-slate-700 block mb-1">
                  Recipient Email (defaults to owner: {ownerEmail || user?.email})
                </label>
                <input
                  type="email"
                  value={dailySummaryEmail}
                  onChange={(e) => setDailySummaryEmail(e.target.value)}
                  placeholder={ownerEmail || user?.email || 'owner@company.com'}
                  className="w-full bg-slate-50 focus:bg-white border border-slate-300 text-slate-800 text-sm px-3.5 py-2 rounded-xl focus:outline-none focus:ring-2 focus:ring-blue-500"
                />
              </div>
              <button
                onClick={handleSaveDailySummarySettings}
                disabled={savingSummarySettings}
                className="bg-slate-900 hover:bg-slate-800 disabled:opacity-50 text-white px-4 py-2 rounded-xl text-xs font-semibold flex items-center gap-1.5 transition-colors"
              >
                {savingSummarySettings ? <Loader2 size={14} className="animate-spin" /> : <Save size={14} />}
                Save Summary Preferences
              </button>
            </div>
          </div>
        </div>

        {/* Workspace Identity Card */}
        <div className="bg-white rounded-2xl border border-slate-200 p-6 shadow-xs">
          <div className="flex items-center gap-3 mb-5 pb-4 border-b border-slate-100">
            <div className="w-10 h-10 rounded-xl bg-indigo-50 flex items-center justify-center text-indigo-600">
              <Building size={20} />
            </div>
            <div>
              <h2 className="text-base font-semibold text-slate-900">Business Details</h2>
              <p className="text-xs text-slate-500">Multi-tenant business identifiers and owner identity</p>
            </div>
          </div>

          <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
            <div className="bg-slate-50 p-3.5 rounded-xl border border-slate-100">
              <span className="text-xs font-medium text-slate-500 block mb-1">Business Name</span>
              <span className="text-sm font-semibold text-slate-900 block truncate">
                {user?.business_name || 'Support Brain Business'}
              </span>
            </div>
            <div className="bg-slate-50 p-3.5 rounded-xl border border-slate-100">
              <span className="text-xs font-medium text-slate-500 block mb-1">Workspace Owner</span>
              <span className="text-sm font-semibold text-slate-900 block truncate">
                {user?.full_name} ({user?.email})
              </span>
            </div>
            <div className="bg-slate-50 p-3.5 rounded-xl border border-slate-100">
              <span className="text-xs font-medium text-slate-500 block mb-1">Business Slug</span>
              <span className="text-sm font-mono text-slate-800 block truncate">
                {user?.business_slug}
              </span>
            </div>
            <div className="bg-slate-50 p-3.5 rounded-xl border border-slate-100">
              <span className="text-xs font-medium text-slate-500 block mb-1">Business UUID</span>
              <span className="text-xs font-mono text-slate-600 block truncate">
                {user?.business_id}
              </span>
            </div>
          </div>
        </div>

        {/* Public Customer Access & Widget Security */}
        <div className="bg-white rounded-2xl border border-slate-200 p-6 shadow-xs">
          <div className="flex items-center gap-3 mb-5 pb-4 border-b border-slate-100">
            <div className="w-10 h-10 rounded-xl bg-blue-50 flex items-center justify-center text-blue-600">
              <ShieldCheck size={20} />
            </div>
            <div>
              <h2 className="text-base font-semibold text-slate-900">Customer Access & Widget Token</h2>
              <p className="text-xs text-slate-500">Public customer channels with zero authentication required for customers</p>
            </div>
          </div>

          <div className="space-y-4">
            {/* Public Chat Link */}
            <div>
              <label className="text-xs font-semibold text-slate-700 block mb-1.5">
                Direct Public Customer Chat Link
              </label>
              <div className="flex items-center gap-2">
                <input
                  type="text"
                  readOnly
                  value={publicChatUrl}
                  className="w-full bg-slate-50 border border-slate-200 text-slate-800 text-sm font-mono px-3.5 py-2.5 rounded-xl focus:outline-none"
                />
                <button
                  onClick={() => copyToClipboard(publicChatUrl, 'link')}
                  className="shrink-0 p-2.5 rounded-xl bg-slate-100 hover:bg-slate-200 text-slate-700 transition-colors"
                  title="Copy link"
                >
                  {copiedLink ? <Check size={18} className="text-emerald-600" /> : <Copy size={18} />}
                </button>
                <a
                  href={publicChatUrl}
                  target="_blank"
                  rel="noreferrer"
                  className="shrink-0 p-2.5 rounded-xl bg-indigo-50 hover:bg-indigo-100 text-indigo-600 transition-colors"
                  title="Open chat in new tab"
                >
                  <ExternalLink size={18} />
                </a>
              </div>
              <p className="text-xs text-slate-400 mt-1">
                Share this link directly with customers. They can chat anonymously without signing in.
              </p>
            </div>

            {/* Public Widget Token */}
            <div>
              <label className="text-xs font-semibold text-slate-700 block mb-1.5 flex items-center gap-1.5">
                <Key size={13} className="text-indigo-600" />
                Public Widget Token
              </label>
              <div className="flex items-center gap-2">
                <input
                  type="text"
                  readOnly
                  value={widgetToken}
                  className="w-full bg-slate-50 border border-slate-200 text-slate-800 text-sm font-mono px-3.5 py-2.5 rounded-xl focus:outline-none"
                />
                <button
                  onClick={() => copyToClipboard(widgetToken, 'token')}
                  className="shrink-0 p-2.5 rounded-xl bg-slate-100 hover:bg-slate-200 text-slate-700 transition-colors"
                  title="Copy token"
                >
                  {copiedToken ? <Check size={18} className="text-emerald-600" /> : <Copy size={18} />}
                </button>
              </div>
              <p className="text-xs text-slate-400 mt-1">
                This secure token authorizes customer requests for your business on external websites.
              </p>
            </div>

            {/* Embed Script Snippet */}
            <div>
              <div className="flex items-center justify-between mb-1.5">
                <label className="text-xs font-semibold text-slate-700 flex items-center gap-1.5">
                  <Code size={13} className="text-indigo-600" />
                  Website Embed Snippet
                </label>
                <button
                  onClick={() => copyToClipboard(embedSnippet, 'snippet')}
                  className="text-xs text-indigo-600 hover:text-indigo-800 font-medium inline-flex items-center gap-1"
                >
                  {copiedSnippet ? <Check size={12} className="text-emerald-600" /> : <Copy size={12} />}
                  Copy Code
                </button>
              </div>
              <div className="relative">
                <pre className="bg-slate-900 text-slate-100 p-4 rounded-xl text-xs font-mono overflow-x-auto border border-slate-800">
                  {embedSnippet}
                </pre>
              </div>
              <p className="text-xs text-slate-400 mt-1.5">
                Paste this script tag into the HTML of any website right before the closing <code className="text-slate-600 bg-slate-100 px-1 py-0.5 rounded">&lt;/body&gt;</code> tag.
              </p>
            </div>
          </div>
        </div>

        {/* AI & RAG Engine Specifications */}
        <div className="bg-white rounded-2xl border border-slate-200 p-6 shadow-xs">
          <div className="flex items-center gap-3 mb-4">
            <div className="w-10 h-10 rounded-xl bg-violet-50 flex items-center justify-center text-violet-600">
              <Cpu size={20} />
            </div>
            <div>
              <h2 className="text-base font-semibold text-slate-900">AI Intelligence Engine</h2>
              <p className="text-xs text-slate-500">Live verified Google Gemini API models powering this workspace</p>
            </div>
          </div>

          <div className="grid grid-cols-1 md:grid-cols-2 gap-3 text-xs">
            <div className="p-3 bg-violet-50/60 rounded-xl border border-violet-100">
              <span className="font-semibold text-violet-900 block mb-0.5">Primary Generation Model</span>
              <span className="font-mono text-violet-700">gemini-3.8-flash</span>
            </div>
            <div className="p-3 bg-violet-50/60 rounded-xl border border-violet-100">
              <span className="font-semibold text-violet-900 block mb-0.5">Semantic Vector Embedding</span>
              <span className="font-mono text-violet-700">gemini-embedding-001 (768 dims)</span>
            </div>
          </div>
        </div>
      </div>
    </div>
  )
}

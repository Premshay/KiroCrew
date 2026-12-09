import { useState } from 'react'
import { useTranslation } from 'react-i18next'
import { api } from '../../api/client'
import { useAppDispatch } from '../../store'
import { createSlot } from '../../store/chatSlice'
import type { ChatSlot } from '../../types'

export function ClaudeChatMode({ slot, mode }: { slot: ChatSlot; mode?: string }) {
  const { t } = useTranslation()
  const dispatch = useAppDispatch()
  const [draft, setDraft] = useState('')
  const [choice, setChoice] = useState<'standard' | 'code'>('standard')
  const [suggestion, setSuggestion] = useState<'standard' | 'code' | null>()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState(false)
  const standard = t('pages.chatPage.claude_standard_tools')
  const code = t('pages.chatPage.claude_code_mode')

  async function suggest() {
    setBusy(true)
    try {
      setSuggestion((await api.suggestClaudeCodeMode(draft)).suggestion)
    } catch {
      setSuggestion(null)
    } finally {
      setBusy(false)
    }
  }

  async function start() {
    setBusy(true)
    setError(false)
    try {
      await dispatch(createSlot({
        agent: slot.agent || undefined,
        agent_kind: slot.agent_kind || undefined,
        projectFromSlot: slot.key,
        memory_mode: slot.memory_mode,
        mode,
        claudeCodeMode: choice,
        prefill: draft,
      })).unwrap()
    } catch {
      setError(true)
    } finally {
      setBusy(false)
    }
  }

  return (
    <details className="mx-auto w-full max-w-chat px-4 py-1 text-sm text-text-muted">
      <summary className="cursor-pointer">
        {t('pages.chatPage.claude_new_chat')}
        {slot.claude_code_mode === 'code' && <> · {code}</>}
      </summary>
      <form className="flex flex-col gap-2 py-2" onSubmit={event => { event.preventDefault(); void start() }}>
        <label className="flex flex-col gap-1">
          {t('pages.chatPage.claude_first_task')}
          <textarea rows={2} maxLength={4000} disabled={busy} className="rounded border border-border bg-bg p-2"
            value={draft} onChange={event => { setDraft(event.target.value); setSuggestion(undefined) }}
          />
        </label>
        <div className="flex flex-wrap items-center gap-2">
          <label>
            {t('pages.chatPage.claude_tool_mode')}{' '}
            <select disabled={busy} className="rounded border border-border bg-bg p-1"
              value={choice} onChange={event => setChoice(event.target.value === 'code' ? 'code' : 'standard')}>
              <option value="standard">{standard}</option>
              <option value="code">{code}</option>
            </select>
          </label>
          {(!slot.memory_mode || slot.memory_mode === 'persistent') && (
            <button type="button" disabled={busy || !draft.trim()} className="rounded border border-border px-2 py-1 disabled:opacity-50"
              onClick={() => void suggest()}>{t('pages.chatPage.claude_suggest_mode')}</button>
          )}
          <button type="submit" disabled={busy} className="rounded border border-border px-2 py-1 disabled:opacity-50">
            {t('pages.chatPage.claude_start_chat')}
          </button>
        </div>
        {suggestion !== undefined && <p role="status">
          {suggestion ? t('pages.chatPage.claude_suggestion', { mode: suggestion === 'code' ? code : standard })
            : t('pages.chatPage.claude_no_suggestion')}
        </p>}
        {error && <p role="alert">{t('pages.chatPage.claude_start_failed')}</p>}
      </form>
    </details>
  )
}

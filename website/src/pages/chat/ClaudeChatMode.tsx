import { useState } from 'react'
import { useTranslation } from 'react-i18next'
import { api } from '../../api/client'
import { useAppDispatch } from '../../store'
import { createSlot } from '../../store/chatSlice'
import type { ChatSlot } from '../../types'

interface Props {
  slot: ChatSlot
  mode?: string
  backend?: string
  onCreated: () => void
}

export function ClaudeChatMode({ backend, slot, ...props }: Props) {
  if (backend !== 'claude' || slot.app || slot.instance_id || slot.executor === 'remote') return null
  return <ClaudeChatModeOptions slot={slot} {...props} />
}

function ClaudeChatModeOptions({ slot, mode, onCreated }: Omit<Props, 'backend'>) {
  const { t } = useTranslation()
  const dispatch = useAppDispatch()
  const [showTask, setShowTask] = useState(false)
  const [draft, setDraft] = useState('')
  const [override, setOverride] = useState<'standard' | 'code'>()
  const [suggestion, setSuggestion] = useState<'standard' | 'code' | null>()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState(false)
  const standard = t('pages.chatPage.claude_standard_tools')
  const code = t('pages.chatPage.claude_code_mode')
  const auto = slot.jev_route || slot.model === 'auto'
  const choice = override ?? (auto ? undefined : 'standard')
  const current = slot.claude_code_mode === 'code' ? code
    : slot.claude_code_mode === 'standard' ? standard
    : slot.claude_code_mode === 'pending' ? t('pages.chatPage.claude_pending_tools') : t('pages.chatPage.claude_inherited_tools')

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
        carryRuntime: Boolean(slot.runtime_agent),
        memory_mode: slot.memory_mode,
        mode,
        model: auto ? 'auto' : undefined,
        claudeCodeMode: choice,
        prefill: draft,
      })).unwrap()
      onCreated()
    } catch {
      setError(true)
    } finally {
      setBusy(false)
    }
  }

  return (
    <form data-model-picker-stop className="flex shrink-0 flex-col gap-2 border-t border-border px-3 py-3 text-sm"
      onSubmit={event => { event.preventDefault(); void start() }}>
      <p className="font-medium">{t('pages.chatPage.claude_current_tools', { mode: current })}</p>
      <fieldset className="flex flex-wrap gap-2" disabled={busy}>
        <legend className="mb-1 text-muted">{t('pages.chatPage.claude_new_chat_tools')}</legend>
        {(['standard', 'code'] as const).map(value => (
          <button key={value} type="button" aria-pressed={choice === value}
            className="rounded border border-border px-2 py-1 aria-pressed:border-accent aria-pressed:text-accent disabled:opacity-50"
            onClick={() => setOverride(auto && override === value ? undefined : value)}>
            {value === 'code' ? code : standard}
          </button>
        ))}
      </fieldset>
      {auto && !override && (
        <p className="text-muted">{t('pages.chatPage.claude_auto_tools_hint')}</p>
      )}
      <button type="button" aria-expanded={showTask} className="self-start text-muted"
        onClick={() => setShowTask(open => !open)}>
        {t('pages.chatPage.claude_first_task')}
      </button>
      {showTask && (
        <div className="flex flex-col items-start gap-2">
          <textarea tabIndex={0} aria-label={t('pages.chatPage.claude_first_task')} rows={2} maxLength={4000} disabled={busy}
            className="w-full rounded border border-border bg-bg p-2"
            value={draft} onChange={event => { setDraft(event.target.value); setSuggestion(undefined) }}
            onKeyDown={event => {
              if (event.key === 'ArrowUp' || event.key === 'ArrowDown') event.stopPropagation()
            }}
          />
          {(!slot.memory_mode || slot.memory_mode === 'persistent') && (
            <button type="button" disabled={busy || !draft.trim()} className="rounded border border-border px-2 py-1 disabled:opacity-50"
              onClick={() => void suggest()}>{t('pages.chatPage.claude_suggest_mode')}</button>
          )}
          {suggestion !== undefined && <p role="status">
            {suggestion ? t('pages.chatPage.claude_suggestion', { mode: suggestion === 'code' ? code : standard })
              : t('pages.chatPage.claude_no_suggestion')}
          </p>}
        </div>
      )}
      <button type="submit" disabled={busy} className="self-start rounded border border-border px-2 py-1 disabled:opacity-50">
        {t('pages.chatPage.claude_start_chat')}
      </button>
      {error && <p role="alert">{t('pages.chatPage.claude_start_failed')}</p>}
    </form>
  )
}

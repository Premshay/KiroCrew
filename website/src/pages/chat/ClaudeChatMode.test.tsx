import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import { i18nT } from '../../i18n/t'
import type { ChatSlot } from '../../types'
import { ClaudeChatMode } from './ClaudeChatMode'

const { createSlot, dispatch } = vi.hoisted(() => ({
  createSlot: vi.fn(),
  dispatch: vi.fn(() => ({ unwrap: async () => undefined })),
}))
vi.mock('../../store', () => ({ useAppDispatch: () => dispatch }))
vi.mock('../../store/chatSlice', () => ({ createSlot }))

const slot: ChatSlot = {
  key: 'chat-existing', agent: 'nexus-steward', agent_kind: 'member',
  messages: 3, running: false, claude_code_mode: 'standard',
}

describe('Claude tools in model options', () => {
  it('shows the controls when Claude is the configured backend with no separate model list', async () => {
    const capabilities = { known: true, backend: 'claude' }
    const onCreated = vi.fn()
    render(<ClaudeChatMode backend={capabilities.backend} slot={{ ...slot, runtime_agent: 'crew-claude' }} onCreated={onCreated} />)
    expect(screen.getByText(i18nT('pages.chatPage.claude_current_tools', {
      mode: i18nT('pages.chatPage.claude_standard_tools'),
    }))).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: i18nT('pages.chatPage.claude_code_mode') }))
    fireEvent.click(screen.getByRole('button', { name: i18nT('pages.chatPage.claude_start_chat') }))
    expect(createSlot).toHaveBeenCalledWith(expect.objectContaining({
      agent: 'nexus-steward', agent_kind: 'member', projectFromSlot: slot.key, claudeCodeMode: 'code',
      carryRuntime: true,
    }))
    await waitFor(() => expect(onCreated).toHaveBeenCalledOnce())
  })

  it('keeps the controls out of a Codex chat', () => {
    const { container } = render(<ClaudeChatMode backend="codex" slot={slot} onCreated={vi.fn()} />)
    expect(container).toBeEmptyDOMElement()
  })

  it('carries Auto into a new chat without forcing a tool mode', async () => {
    const onCreated = vi.fn()
    render(<ClaudeChatMode backend="claude" slot={{ ...slot, jev_route: true }} onCreated={onCreated} />)
    fireEvent.click(screen.getByRole('button', { name: i18nT('pages.chatPage.claude_start_chat') }))
    expect(createSlot).toHaveBeenLastCalledWith(expect.objectContaining({
      model: 'auto', claudeCodeMode: undefined,
    }))
    await waitFor(() => expect(onCreated).toHaveBeenCalledOnce())
  })
})

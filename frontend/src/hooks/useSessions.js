import { useCallback, useRef } from 'react'
import { useAppContext } from '../store/AppContext'
import { Actions } from '../store/reducer'
import {
  getSessions,
  getSession,
  saveSession as apiSaveSession,
  deleteSession as apiDeleteSession,
} from '../lib/api'
import { generateSessionId } from '../lib/utils'
import { changesetFromResult } from '../lib/changesets'

const LAST_SESSION_KEY = 'ha_ai_last_session_id'

// Helper: find tool name from history by tool_call_id
function findToolName(messages, toolCallId) {
  for (const m of messages) {
    if (m.role === 'assistant' && m.tool_calls) {
      const tc = m.tool_calls.find(t => t.id === toolCallId)
      if (tc) return tc.function.name
    }
  }
  return 'tool'
}

// Helper: build displayMessages from conversation history (for session replay)
function buildDisplayMessages(history, sessionId = null) {
  const msgs = []
  let id = 0
  const nextId = () => String(++id)

  for (const msg of history) {
    if (msg.role === 'user') {
      const images = sessionId && Array.isArray(msg.image_ids) && msg.image_ids.length
        ? msg.image_ids.map(imgId => `api/sessions/${encodeURIComponent(sessionId)}/images/${encodeURIComponent(imgId)}`)
        : undefined
      msgs.push({ id: nextId(), type: 'user', content: msg.content, ...(images ? { images } : {}) })
    } else if (msg.role === 'assistant') {
      if (msg.content) {
        msgs.push({ id: nextId(), type: 'assistant', content: msg.content, isStreaming: false })
      }
      if (msg.tool_calls) {
        const toolNames = msg.tool_calls.map(tc => tc.function.name)
        msgs.push({ id: nextId(), type: 'tool_call', toolNames, toolCalls: msg.tool_calls })
      }
    } else if (msg.role === 'tool') {
      const toolName = findToolName(history, msg.tool_call_id)
      try {
        const result = JSON.parse(msg.content)
        msgs.push({ id: nextId(), type: 'tool_result', functionName: toolName, result })
        const changeset = changesetFromResult(result)
        if (changeset) msgs.push({ id: nextId(), type: 'approval', changeset })
      } catch (e) {
        // Malformed tool result — skip rendering
      }
    } else if (msg.role === 'system_info') {
      msgs.push({ id: nextId(), type: 'system', content: msg.content })
    }
  }

  return msgs
}

export function useSessions() {
  const { state, dispatch } = useAppContext()
  const retryRef = useRef(false)
  const hasRestoredRef = useRef(false)

  const loadSessions = useCallback(async (retryOnEmpty = true) => {
    try {
      const data = await getSessions()
      const sessions = data.sessions || data
      dispatch({ type: Actions.SET_SESSIONS, payload: sessions })

      // Auto-restore last session on first load (page reload / initial mount)
      if (!hasRestoredRef.current && sessions && sessions.length > 0) {
        hasRestoredRef.current = true
        const lastId = localStorage.getItem(LAST_SESSION_KEY)
        if (lastId && sessions.some(s => s.id === lastId)) {
          try {
            const session = await getSession(lastId)
            const messages = session.messages || []
            dispatch({
              type: Actions.SELECT_SESSION,
              payload: {
                id: lastId,
                messages,
                displayMessages: buildDisplayMessages(messages, lastId),
              },
            })
          } catch (e) {
            console.error('Failed to restore last session:', e)
          }
        }
      }

      if (retryOnEmpty && (!sessions || sessions.length === 0) && !retryRef.current) {
        retryRef.current = true
        setTimeout(() => {
          retryRef.current = false
          loadSessions(false)
        }, 2000)
      }
    } catch (e) {
      console.error('Failed to load sessions:', e)
    }
  }, [dispatch])

  const saveSession = useCallback(async (sessionId, conversationHistory) => {
    if (!conversationHistory || conversationHistory.length === 0) return
    try {
      const firstUser = conversationHistory.find(m => m.role === 'user')
      const title = firstUser
        ? String(firstUser.content).substring(0, 60).trim()
        : 'New conversation'
      await apiSaveSession(sessionId, title, conversationHistory)
      localStorage.setItem(LAST_SESSION_KEY, sessionId)
      await loadSessions(false)
    } catch (e) {
      console.error('Auto-save error:', e)
    }
  }, [loadSessions])

  const deleteSession = useCallback(async (sessionId) => {
    if (!window.confirm('Delete this conversation?')) return
    try {
      await apiDeleteSession(sessionId)
      if (sessionId === state.currentSessionId) {
        dispatch({ type: Actions.NEW_CHAT })
      }
      await loadSessions(false)
    } catch (e) {
      console.error('Delete session error:', e)
    }
  }, [state.currentSessionId, dispatch, loadSessions])

  const switchSession = useCallback(async (sessionId, resetWS) => {
    if (sessionId === state.currentSessionId) return
    if (typeof resetWS === 'function') resetWS()

    try {
      const session = await getSession(sessionId)
      const messages = session.messages || []
      const displayMessages = buildDisplayMessages(messages, sessionId)

      dispatch({
        type: Actions.SELECT_SESSION,
        payload: {
          id: sessionId,
          messages,
          displayMessages: [
            ...displayMessages,
            {
              id: 'loaded-' + sessionId,
              type: 'system',
              content: `Loaded: ${session.title || 'Conversation'}`,
            },
          ],
        },
      })
      localStorage.setItem(LAST_SESSION_KEY, sessionId)
      dispatch({ type: Actions.CLOSE_SIDEBAR })
      await loadSessions(false)
    } catch (e) {
      console.error('Load session error:', e)
      dispatch({
        type: Actions.ADD_DISPLAY_MESSAGE,
        payload: { type: 'system', content: 'Failed to load conversation.' },
      })
    }
  }, [state.currentSessionId, dispatch, loadSessions])

  const newChat = useCallback(async () => {
    dispatch({ type: Actions.NEW_CHAT })
    await loadSessions(false)
  }, [dispatch, loadSessions])

  return { loadSessions, saveSession, deleteSession, switchSession, newChat }
}

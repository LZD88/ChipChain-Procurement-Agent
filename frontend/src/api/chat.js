/** 统一流式对话和恢复：按 call_id 关联，按首次请求顺序保留工具。 */
import { getCallId } from '../utils/toolCalls.js'
import { apiFetch } from './http.js'

const STREAM_IDLE_TIMEOUT_MS = 100_000

export function streamChat(message, threadId = null, callbacks = {}, signal = null, projectId = null, requestId = null) {
  return requestStream('/api/chat/stream', {
    message, thread_id: threadId, ...(threadId ? {} : { project_id: projectId }),
    ...(requestId ? { request_id: requestId } : {}),
  }, threadId, callbacks, signal)
}

export function resumeChat(threadId, resumeData, callbacks = {}, signal = null, requestId = null) {
  return requestStream(`/api/chat/${encodeURIComponent(threadId)}/resume`, {
    resume: resumeData, ...(requestId ? { request_id: requestId } : {}),
  }, threadId, callbacks, signal)
}

export async function cancelChatRun(requestId) {
  await apiFetch(`/api/chat-runs/${encodeURIComponent(requestId)}/cancel`, {
    method: 'POST', signal: AbortSignal.timeout(10_000),
  })
}

export async function getChatRunStatus(requestId, signal) {
  const response = await apiFetch(`/api/chat-runs/${encodeURIComponent(requestId)}`, { signal, cache: 'no-store' })
  return response.json()
}

function streamError(message, { code, recoverable = false } = {}) {
  return Object.assign(new Error(message), { code, recoverable })
}

async function requestStream(url, body, threadId, callbacks, signal) {
  const state = { thread_id: threadId, content: '', tools: new Map() }
  const snapshot = extra => ({ thread_id: state.thread_id, content: state.content,
    tool_calls: [...state.tools.values()].map(tool => ({ ...tool })), ...extra })
  let response, reader
  const transport = new AbortController()
  const handleOffline = () => transport.abort()
  try {
    if (signal?.aborted) transport.abort()
    else signal?.addEventListener('abort', handleOffline, { once: true })
    if (body.request_id) globalThis.addEventListener?.('offline', handleOffline)
    response = await apiFetch(url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body), signal: transport.signal })
    if (body.request_id && response.headers?.get('Content-Type')?.includes('application/json')) {
      return { run_status: await response.json() }
    }
    const requestId = response.headers?.get('X-Request-ID')
    if (requestId) callbacks.onRequestId?.(requestId)
    reader = response.body.getReader()
    const decoder = new TextDecoder()
    let buffer = ''

    function ensureTool(data) {
      const id = getCallId(data)
      if (!id) return null // 无 ID 的事件不能覆盖其他调用。
      let tool = state.tools.get(id)
      if (!tool) {
        tool = { id, tool_call_id: id, name: data.tool_name, source: data.source, args: data.args && data.type !== 'tool_args' ? data.args : '', text: '', images: [], tool_status: 'calling' }
        state.tools.set(id, tool)
        callbacks.onToolStart?.({ ...tool })
      }
      if (data.tool_name) tool.name = data.tool_name
      if (data.source) tool.source = data.source
      return tool
    }

    function consume(line) {
      if (!line.startsWith('data:')) return null
      let data
      try { data = JSON.parse(line.slice(5).trim()) }
      catch { return null } // 仅跳过无效 JSON；服务端 error 事件必须交给调用方。
      if (data.thread_id) state.thread_id = data.thread_id
      switch (data.type) {
        case 'usage':
          callbacks.onUsage?.(data)
          break
        case 'prompt_version':
          callbacks.onPromptVersion?.(data)
          break
        case 'session':
          callbacks.onSession?.({ thread_id: state.thread_id })
          break
        case 'progress':
          callbacks.onProgress?.({ stage: data.stage, message: data.message || '正在处理…' })
          break
        case 'token':
          state.content += data.content || ''
          callbacks.onToken?.(data.content || '', data.source)
          break
        case 'tool_start': {
          const existed = state.tools.has(getCallId(data))
          const tool = ensureTool(data)
          if (existed && tool) callbacks.onToolStart?.({ ...tool })
          break
        }
        case 'tool_args': {
          const tool = ensureTool(data)
          if (tool) {
            tool.args += data.args || ''
            callbacks.onToolArgs?.(data.args || '', data.source, tool.id)
          }
          break
        }
        case 'tool_result': {
          const tool = ensureTool(data)
          if (tool) {
            Object.assign(tool, { text: data.text || '', images: data.images || [], tool_status: data.tool_status || 'done' })
            if (data.args) tool.args = data.args
            callbacks.onToolResult?.({ ...tool })
          }
          break
        }
        case 'tool_end': {
          const tool = ensureTool(data)
          if (tool) {
            if (tool.tool_status === 'calling') tool.tool_status = data.tool_status || 'ended'
            callbacks.onToolEnd?.({ ...tool })
          }
          break
        }
        case 'interrupt':
          callbacks.onInterrupt?.(data)
          return snapshot({ interrupted: true, interrupt_data: data })
        case 'done': {
          state.content = data.content || state.content
          const result = snapshot({ interrupted: data.interrupted || false, ...(data.aborted ? { aborted: true } : {}) })
          callbacks.onDone?.(result)
          return result
        }
        case 'error': throw streamError(data.message || '请求执行失败', {
          code: data.code, recoverable: data.code === 'chat_stream_overflow',
        })
      }
      return null
    }

    while (true) {
      const { done, value } = await readWithIdleTimeout(reader, STREAM_IDLE_TIMEOUT_MS)
      buffer += decoder.decode(value, { stream: !done })
      const lines = buffer.split('\n')
      buffer = lines.pop()
      if (done && buffer) { lines.push(buffer); buffer = '' }
      for (const line of lines) {
        const result = consume(line.trimEnd())
        if (result) return result
      }
      if (done) throw streamError('连接已结束，未收到完成通知。', { recoverable: true })
    }
  } catch (error) {
    if (signal?.aborted || (error.name === 'AbortError' && !transport.signal.aborted)) {
      const result = snapshot({ aborted: true })
      callbacks.onDone?.(result)
      return result
    }
    if (transport.signal.aborted || (!response && error instanceof TypeError) || (error.status >= 500 && !error.code)) {
      error.recoverable = true
    }
    callbacks.onError?.(error)
    throw error
  } finally {
    signal?.removeEventListener('abort', handleOffline)
    if (body.request_id) globalThis.removeEventListener?.('offline', handleOffline)
    if (reader) {
      await reader.cancel().catch(() => {})
      reader.releaseLock()
    }
  }
}

async function readWithIdleTimeout(reader, timeoutMs) {
  let timer
  try {
    return await Promise.race([
      reader.read().catch(error => {
        if (error instanceof TypeError) error.recoverable = true
        throw error
      }),
      new Promise((_, reject) => {
        timer = setTimeout(() => reject(streamError('长时间未收到处理进度。', { recoverable: true })), timeoutMs)
      })
    ])
  } finally {
    clearTimeout(timer)
  }
}

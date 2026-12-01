import { apiFetch } from './http.js'

export async function submitFeedback(body) {
  return (await apiFetch('/api/feedback', {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
  })).json()
}
export async function requestEvidence(requestId, signal) {
  return (await apiFetch(`/api/feedback/requests/${encodeURIComponent(requestId)}/evidence`, { signal })).json()
}
export function feedbackQuote(messages, requestId) {
  let question = ''
  let selected
  for (const message of messages) {
    if (message.role === 'user') question = message.content || ''
    if (message.role === 'assistant' && message.requestId === requestId && message.content?.trim()) {
      if (!message.source || message.source === 'main') selected = { requestId, question, answer: message.content }
    }
  }
  return selected || { requestId, question: '', answer: '' }
}

import { apiFetch } from './http.js'

export async function getPreferences() {
  return (await apiFetch('/api/preferences')).json()
}

export async function updatePreferences(changes) {
  return (await apiFetch('/api/preferences', {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(changes),
  })).json()
}

export async function resetPreferences() {
  return (await apiFetch('/api/preferences', { method: 'DELETE' })).json()
}

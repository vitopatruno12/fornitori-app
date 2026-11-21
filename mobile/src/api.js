const API_BASE = (process.env.EXPO_PUBLIC_API_BASE || 'https://atlass.it/api').replace(/\/$/, '')

export function todayIso() {
  const d = new Date()
  const m = String(d.getMonth() + 1).padStart(2, '0')
  const day = String(d.getDate()).padStart(2, '0')
  return `${d.getFullYear()}-${m}-${day}`
}

export function addDays(iso, days) {
  const [y, m, d] = String(iso).split('-').map(Number)
  const date = new Date(y, (m || 1) - 1, d || 1)
  date.setDate(date.getDate() + Number(days || 0))
  const mm = String(date.getMonth() + 1).padStart(2, '0')
  const dd = String(date.getDate()).padStart(2, '0')
  return `${date.getFullYear()}-${mm}-${dd}`
}

export function weekRange(iso) {
  const [y, m, d] = String(iso).split('-').map(Number)
  const date = new Date(y, (m || 1) - 1, d || 1)
  const mondayOffset = (date.getDay() + 6) % 7
  const start = addDays(iso, -mondayOffset)
  return { from: start, to: addDays(start, 6) }
}

export function eur(value) {
  const n = Number(value || 0)
  return n.toLocaleString('it-IT', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
}

export async function api(path, options = {}) {
  const response = await fetch(`${API_BASE}${path}`, {
    method: options.method || 'GET',
    headers: {
      Accept: 'application/json',
      ...(options.body ? { 'Content-Type': 'application/json' } : {}),
    },
    body: options.body,
  })
  const text = await response.text()
  let data = null
  if (text) {
    try {
      data = JSON.parse(text)
    } catch {
      data = text
    }
  }
  if (!response.ok) {
    const detail = data && typeof data === 'object' ? data.detail : ''
    const message = typeof detail === 'string' && detail ? detail : `Errore ${response.status}`
    throw new Error(message)
  }
  return data
}

function digits(value) {
  const code = String(value || '').replace(/\D/g, '')
  return code.length === 6 ? code : ''
}

export async function staffLocaleName(station) {
  const packs = await api('/staff/locale-packs')
  const names = (Array.isArray(packs) ? packs : [])
    .map((row) => String(row?.locale_name || '').trim())
    .filter(Boolean)
  const preferred = String(station.locale || '').trim()
  const exact = names.find((name) => name.localeCompare(preferred, 'it', { sensitivity: 'accent' }) === 0)
  if (exact) return exact
  const key = preferred.toLocaleLowerCase('it')
  return (
    names.find((name) => {
      const lower = name.toLocaleLowerCase('it')
      return lower.includes(key) || key.includes(lower)
    }) || preferred
  )
}

export async function staffAccessCode(localeName) {
  if (!localeName) return ''
  const data = await api(`/staff/locale-packs/access-code?name=${encodeURIComponent(localeName)}`)
  return digits(data?.access_code)
}

export async function primaNotaAccessCode(activity, localeName) {
  try {
    const data = await api(`/cash/locale-packs/${encodeURIComponent(activity)}/access-code`)
    const code = digits(data?.access_code)
    if (code) return code
  } catch {
    // Il codice del personale copre lo stesso locale.
  }
  return staffAccessCode(localeName)
}

export const COMPANIES = [
  { id: '', label: 'Tutte' },
  { id: 'mediazione_a', label: 'Mediazione A' },
  { id: 'mediazione_z', label: 'Mediazione Z' },
  { id: 'via_lattea', label: 'Via Lattea' },
  { id: 'risacca', label: 'Risacca' },
  { id: 'pg', label: 'PG · Gazza Ladra' },
]

export function companyLabel(id) {
  const key = String(id || '').trim()
  return COMPANIES.find((item) => item.id === key)?.label || ''
}

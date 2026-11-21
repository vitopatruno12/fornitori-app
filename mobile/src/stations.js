export const STATIONS = [
  {
    id: 'abba',
    label: 'Abba 42',
    activity: 'via_abba',
    locale: 'Mediazione via abba',
    sala: false,
  },
  {
    id: 'zanardelli',
    label: 'Zanardelli 19',
    activity: 'via_zanardelli',
    locale: 'La mediazione via zanardelli',
    sala: false,
  },
  {
    id: 'lattea',
    label: 'Via Lattea',
    activity: 'via_lattea',
    locale: 'Mucche Volanti',
    sala: false,
  },
  {
    id: 'gazza',
    label: 'Gazza Ladra · PG S.r.l.',
    activity: 'pg',
    locale: 'Gazza Ladra',
    sala: true,
  },
]

export function stationById(id) {
  return STATIONS.find((station) => station.id === id) || null
}

import { STATIONS } from './stations'

const GESTIONALE = {
  user: 'michele.giliberti@gmail.com',
  password: 'andiamo',
}

const STATION_ACCOUNTS = [
  { stationId: 'abba', user: 'lemaniinpasta.abba42@gmail.com', password: 'brunetti' },
  { stationId: 'zanardelli', user: 'gretalavoro13@gmail.com', password: 'zanardelli19' },
  { stationId: 'lattea', user: 'lemuchevolanti@gmail.com', password: 'prosciuttocrudo' },
  { stationId: 'gazza', user: 'la_gazza_ladra@gmail.com', password: 'G.Calabretto' },
]

export function matchLogin(username, password) {
  const user = String(username || '').trim().toLocaleLowerCase('it')
  const pass = String(password || '').trim()
  if (user === GESTIONALE.user && pass === GESTIONALE.password) {
    return { role: 'gestionale', station: null }
  }
  const hit = STATION_ACCOUNTS.find((row) => row.user === user && row.password === pass)
  if (!hit) return null
  const station = STATIONS.find((item) => item.id === hit.stationId) || null
  if (!station) return null
  return { role: 'station', station }
}

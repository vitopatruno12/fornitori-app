import AsyncStorage from '@react-native-async-storage/async-storage'
import { createContext, useContext, useEffect, useMemo, useState } from 'react'
import { stationById } from './stations'

const KEY = 'atlas.mobile.session'

const SessionContext = createContext(null)

function emptySession() {
  return { role: null, home: null, stationId: null }
}

function parseStored(raw) {
  if (!raw) return emptySession()
  if (stationById(raw)) return { role: 'station', home: 'station', stationId: raw }
  try {
    const data = JSON.parse(raw)
    const stationId = stationById(data?.stationId) ? data.stationId : null
    const role = data?.role === 'gestionale' || data?.role === 'station' ? data.role : null
    const home = data?.home === 'gestionale' || data?.home === 'station' ? data.home : null
    if (!role || !home) return emptySession()
    if (home === 'station' && !stationId) return { role, home: 'gestionale', stationId: null }
    return { role, home, stationId }
  } catch {
    return emptySession()
  }
}

export function SessionProvider({ children }) {
  const [session, setSession] = useState(emptySession())
  const [ready, setReady] = useState(false)

  useEffect(() => {
    let alive = true
    AsyncStorage.getItem(KEY)
      .then((value) => {
        if (alive) setSession(parseStored(value))
      })
      .finally(() => {
        if (alive) setReady(true)
      })
    return () => {
      alive = false
    }
  }, [])

  async function persist(next) {
    setSession(next)
    if (!next.role) {
      await AsyncStorage.removeItem(KEY)
      return
    }
    await AsyncStorage.setItem(KEY, JSON.stringify(next))
  }

  const api = useMemo(
    () => ({
      ready,
      role: session.role,
      home: session.home,
      station: stationById(session.stationId),
      signedIn: Boolean(session.role),
      async signIn(result) {
        await persist(
          result.role === 'gestionale'
            ? { role: 'gestionale', home: 'gestionale', stationId: null }
            : { role: 'station', home: 'station', stationId: result.station.id },
        )
      },
      async openGestionale() {
        await persist({ ...session, home: 'gestionale' })
      },
      async openStation(stationId) {
        if (!stationById(stationId)) return
        await persist({ ...session, home: 'station', stationId })
      },
      async signOut() {
        await persist(emptySession())
      },
    }),
    [ready, session],
  )

  return <SessionContext.Provider value={api}>{children}</SessionContext.Provider>
}

export function useSession() {
  const value = useContext(SessionContext)
  if (!value) throw new Error('Sessione non disponibile')
  return value
}

export function useWorkStation(route) {
  const { home, station } = useSession()
  const picked = stationById(route?.params?.stationId)
  if (picked) return picked
  if (home === 'station') return station
  return null
}

import { useCallback, useEffect, useState } from 'react'
import { FlatList, StyleSheet, Text, View } from 'react-native'
import { api, staffAccessCode, staffLocaleName, todayIso, weekRange } from '../api'
import { SedePicker } from '../components/SedePicker'
import { Notice } from '../components/ui'
import { useWorkStation } from '../session'
import { colors, space } from '../theme'

function memberName(member) {
  const full = [member?.first_name, member?.last_name].filter(Boolean).join(' ').trim()
  return full || member?.name || 'Senza nome'
}

function hours(shift) {
  const start = String(shift?.time_start || '').slice(0, 5)
  const end = String(shift?.time_end || '').slice(0, 5)
  if (!start && !end) return shift?.entry_kind === 'rest' ? 'Riposo' : 'Turno'
  return `${start || '—'}–${end || '—'}`
}

export default function PersonaleScreen({ route, navigation }) {
  const station = useWorkStation(route)
  if (!station) {
    return <SedePicker title="Scegli la sede" onPick={(stationId) => navigation.setParams({ stationId })} />
  }
  return <PersonaleBody station={station} />
}

function PersonaleBody({ station }) {
  const [members, setMembers] = useState([])
  const [shifts, setShifts] = useState([])
  const [error, setError] = useState('')
  const [locale, setLocale] = useState('')

  const load = useCallback(async () => {
    setError('')
    const name = await staffLocaleName(station)
    setLocale(name)
    const code = await staffAccessCode(name)
    const query = new URLSearchParams({ name })
    if (code) query.set('code', code)
    const pack = await api(`/staff/locale-packs/detail?${query.toString()}`)
    const people = Array.isArray(pack?.members) ? pack.members : []
    setMembers(people)
    const range = weekRange(todayIso())
    const allShifts = await api(`/staff/shifts?from=${range.from}&to=${range.to}`)
    const known = new Set(people.map((person) => memberName(person).toLocaleLowerCase('it')))
    const rows = (Array.isArray(allShifts) ? allShifts : []).filter((shift) =>
      known.has(String(shift.staff_member_name || '').toLocaleLowerCase('it')),
    )
    rows.sort((a, b) => String(a.work_date).localeCompare(String(b.work_date)))
    setShifts(rows)
  }, [station])

  useEffect(() => {
    load().catch((err) => setError(err?.message || 'Personale non disponibile'))
  }, [load])

  return (
    <FlatList
      style={styles.screen}
      contentContainerStyle={styles.list}
      data={shifts}
      keyExtractor={(item) => String(item.id)}
      onRefresh={load}
      refreshing={false}
      ListHeaderComponent={
        <View>
          <Notice>{error}</Notice>
          <Text style={styles.locale}>{locale}</Text>
          <Text style={styles.section}>Dipendenti · {members.length}</Text>
          {members.map((member) => (
            <Text key={memberName(member)} style={styles.person}>
              {memberName(member)}{member.section ? ` · ${member.section}` : ''}
            </Text>
          ))}
          <Text style={styles.section}>Turni di questa settimana</Text>
        </View>
      }
      ListEmptyComponent={<Text style={styles.empty}>Nessun turno in questa settimana.</Text>}
      renderItem={({ item }) => (
        <View style={styles.card}>
          <Text style={styles.cardTitle}>{item.staff_member_name}</Text>
          <Text style={styles.meta}>{item.work_date} · {hours(item)}</Text>
        </View>
      )}
    />
  )
}

const styles = StyleSheet.create({
  screen: { flex: 1, backgroundColor: colors.bg },
  list: { padding: space.md },
  locale: { color: colors.muted, marginBottom: space.sm },
  section: { fontSize: 16, fontWeight: '800', color: colors.text, marginTop: space.md, marginBottom: space.sm },
  person: { color: colors.text, paddingVertical: 4 },
  card: { backgroundColor: colors.card, borderRadius: 14, padding: space.md, marginBottom: space.sm, borderWidth: 1, borderColor: colors.line },
  cardTitle: { fontWeight: '800', color: colors.text },
  meta: { color: colors.muted, marginTop: 4 },
  empty: { color: colors.muted },
})

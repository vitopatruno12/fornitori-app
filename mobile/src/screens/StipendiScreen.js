import { useCallback, useEffect, useState } from 'react'
import { FlatList, StyleSheet, Text, View } from 'react-native'
import { api, eur, staffLocaleName } from '../api'
import { SedePicker } from '../components/SedePicker'
import { Notice } from '../components/ui'
import { useWorkStation } from '../session'
import { colors, space } from '../theme'

function currentMonth() {
  const d = new Date()
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}`
}

function saldoFuori(line) {
  return Math.round(((Number(line.fuori) || 0) - (Number(line.tfr_anticipato) || 0)) * 100) / 100
}

function totale(line) {
  return Math.round(
    ((Number(line.busta) || 0) + (Number(line.busta_a) || 0) + (Number(line.fuori) || 0) - (Number(line.acconto_tfr) || 0)) * 100,
  ) / 100
}

export default function StipendiScreen({ route, navigation }) {
  const station = useWorkStation(route)
  if (!station) {
    return <SedePicker title="Scegli la sede" onPick={(stationId) => navigation.setParams({ stationId })} />
  }
  return <StipendiBody station={station} />
}

function StipendiBody({ station }) {
  const gazza = station?.id === 'gazza'
  const [months, setMonths] = useState([])
  const [yearMonth, setYearMonth] = useState(currentMonth())
  const [error, setError] = useState('')

  const load = useCallback(async () => {
    setError('')
    const locale = await staffLocaleName(station)
    const data = await api(`/staff/stipendi-months?locale=${encodeURIComponent(locale)}`)
    const rows = Array.isArray(data) ? data : []
    setMonths(rows)
    if (rows.length && !rows.some((row) => row.year_month === yearMonth)) {
      setYearMonth(rows[0].year_month)
    }
  }, [station, yearMonth])

  useEffect(() => {
    load().catch((err) => setError(err?.message || 'Stipendi non disponibili'))
  }, [load])

  const month = months.find((row) => row.year_month === yearMonth) || null
  const lines = Array.isArray(month?.lines) ? month.lines : []

  return (
    <FlatList
      style={styles.screen}
      contentContainerStyle={styles.list}
      data={lines}
      keyExtractor={(item, index) => `${item.name}-${index}`}
      onRefresh={load}
      refreshing={false}
      ListHeaderComponent={
        <View>
          <Notice>{error}</Notice>
          <Text style={styles.section}>Mesi</Text>
          <View style={styles.row}>
            {months.map((row) => (
              <Text
                key={row.year_month}
                onPress={() => setYearMonth(row.year_month)}
                style={[styles.month, row.year_month === yearMonth && styles.monthOn]}
              >
                {row.year_month}
              </Text>
            ))}
          </View>
          <Text style={styles.section}>{yearMonth}</Text>
        </View>
      }
      ListEmptyComponent={<Text style={styles.empty}>Nessuna riga in questo mese.</Text>}
      renderItem={({ item }) => (
        <View style={styles.card}>
          <Text style={styles.name}>{item.name}</Text>
          <Text style={styles.meta}>Busta {eur(item.busta)} € · Fuori {eur(item.fuori)} €</Text>
          {gazza ? (
            <Text style={styles.saldo}>Saldo fuori dopo anticipo {eur(saldoFuori(item))} €</Text>
          ) : (
            <Text style={styles.meta}>TFR attuale {eur(item.tfr_attuale)} € · Acconto {eur(item.acconto_tfr)} €</Text>
          )}
          <Text style={styles.totale}>Totale busta {eur(totale(item))} €</Text>
        </View>
      )}
    />
  )
}

const styles = StyleSheet.create({
  screen: { flex: 1, backgroundColor: colors.bg },
  list: { padding: space.md },
  section: { fontSize: 16, fontWeight: '800', color: colors.text, marginBottom: space.sm },
  row: { flexDirection: 'row', flexWrap: 'wrap', gap: 8, marginBottom: space.md },
  month: { backgroundColor: colors.card, borderWidth: 1, borderColor: colors.line, borderRadius: 999, paddingHorizontal: 12, paddingVertical: 8, overflow: 'hidden', color: colors.text, fontWeight: '700' },
  monthOn: { backgroundColor: colors.accent, color: '#fff', borderColor: colors.accent },
  card: { backgroundColor: colors.card, borderRadius: 14, padding: space.md, marginBottom: space.sm, borderWidth: 1, borderColor: colors.line },
  name: { fontWeight: '800', fontSize: 16, color: colors.text },
  meta: { color: colors.muted, marginTop: 4 },
  saldo: { color: colors.accent, marginTop: 6, fontWeight: '700' },
  totale: { marginTop: 6, fontWeight: '800', color: colors.text },
  empty: { color: colors.muted },
})

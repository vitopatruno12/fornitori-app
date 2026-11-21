import { useCallback, useEffect, useState } from 'react'
import { FlatList, StyleSheet, Text, View } from 'react-native'
import { api, eur } from '../api'
import { Notice } from '../components/ui'
import { colors, space } from '../theme'

function day(value) {
  return String(value || '').slice(0, 10)
}

export default function FattureScreen() {
  const [rows, setRows] = useState([])
  const [error, setError] = useState('')

  const load = useCallback(async () => {
    setError('')
    const data = await api('/invoices?sync_from_bank=false')
    const list = Array.isArray(data) ? data : []
    list.sort((a, b) => day(b.invoice_date).localeCompare(day(a.invoice_date)))
    setRows(list.slice(0, 40))
  }, [])

  useEffect(() => {
    load().catch((err) => setError(err?.message || 'Fatture non disponibili'))
  }, [load])

  return (
    <FlatList
      style={styles.screen}
      contentContainerStyle={styles.list}
      data={rows}
      keyExtractor={(item) => String(item.id)}
      onRefresh={load}
      refreshing={false}
      ListHeaderComponent={
        <View>
          <Notice>{error}</Notice>
          <Text style={styles.hint}>Ultime 40 fatture registrate.</Text>
        </View>
      }
      ListEmptyComponent={<Text style={styles.empty}>Nessuna fattura.</Text>}
      renderItem={({ item }) => (
        <View style={styles.card}>
          <Text style={styles.name}>{item.supplier_name || 'Fornitore'}</Text>
          <Text style={styles.meta}>
            n. {item.invoice_number || '—'} · {day(item.invoice_date)} · {eur(item.total)} €
          </Text>
          <Text style={styles.state}>{item.payment_status === 'paid' ? 'Pagata' : item.payment_status === 'partial' ? 'Parziale' : 'Da pagare'}</Text>
        </View>
      )}
    />
  )
}

const styles = StyleSheet.create({
  screen: { flex: 1, backgroundColor: colors.bg },
  list: { padding: space.md },
  hint: { color: colors.muted, marginBottom: space.sm },
  card: { backgroundColor: colors.card, borderRadius: 14, padding: space.md, marginBottom: space.sm, borderWidth: 1, borderColor: colors.line },
  name: { color: colors.text, fontWeight: '800', fontSize: 16 },
  meta: { color: colors.muted, marginTop: 4 },
  state: { color: colors.accent, marginTop: 6, fontWeight: '700' },
  empty: { color: colors.muted },
})

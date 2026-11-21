import { useCallback, useEffect, useState } from 'react'
import { FlatList, StyleSheet, Text, View } from 'react-native'
import { api } from '../api'
import { Notice } from '../components/ui'
import { colors, space } from '../theme'

export default function FornitoriScreen() {
  const [rows, setRows] = useState([])
  const [error, setError] = useState('')

  const load = useCallback(async () => {
    setError('')
    const data = await api('/suppliers')
    const list = Array.isArray(data) ? data : []
    list.sort((a, b) => String(a.name || '').localeCompare(String(b.name || ''), 'it'))
    setRows(list)
  }, [])

  useEffect(() => {
    load().catch((err) => setError(err?.message || 'Fornitori non disponibili'))
  }, [load])

  return (
    <FlatList
      style={styles.screen}
      contentContainerStyle={styles.list}
      data={rows}
      keyExtractor={(item) => String(item.id)}
      onRefresh={load}
      refreshing={false}
      ListHeaderComponent={<Notice>{error}</Notice>}
      ListEmptyComponent={<Text style={styles.empty}>Nessun fornitore.</Text>}
      renderItem={({ item }) => (
        <View style={styles.card}>
          <Text style={styles.name}>{item.name}</Text>
          {item.city ? <Text style={styles.meta}>{item.city}</Text> : null}
        </View>
      )}
    />
  )
}

const styles = StyleSheet.create({
  screen: { flex: 1, backgroundColor: colors.bg },
  list: { padding: space.md },
  card: { backgroundColor: colors.card, borderRadius: 14, padding: space.md, marginBottom: space.sm, borderWidth: 1, borderColor: colors.line },
  name: { color: colors.text, fontWeight: '800', fontSize: 16 },
  meta: { color: colors.muted, marginTop: 4 },
  empty: { color: colors.muted },
})

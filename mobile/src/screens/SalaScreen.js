import { useCallback, useEffect, useState } from 'react'
import { Alert, FlatList, Modal, Pressable, StyleSheet, Text, View } from 'react-native'
import { api, todayIso } from '../api'
import { Button, Field, Notice } from '../components/ui'
import { useWorkStation } from '../session'
import { colors, space } from '../theme'

const METHODS = ['Contanti', 'Carta', 'Misto']

function emptyRow(tableId, paidTotal = '') {
  return {
    table_id: tableId,
    status: 'libero',
    clients: '',
    reservation_name: '',
    invoice_number: '',
    payment_type: '',
    paid: '',
    waiter: '',
    paid_total: paidTotal || '',
  }
}

function forPhone(row) {
  if (!row || row.status !== 'pagato') return row
  return emptyRow(row.table_id, row.paid_total)
}

export default function SalaScreen({ route, navigation }) {
  const station = useWorkStation(route)
  if (!station || station.id !== 'gazza') {
    return (
      <View style={styles.screen}>
        <Text style={styles.section}>La sala è sulla postazione Gazza Ladra.</Text>
        <Button label="Apri Gazza Ladra" onPress={() => navigation.setParams({ stationId: 'gazza' })} />
      </View>
    )
  }
  return <SalaBody />
}

function SalaBody() {
  const [date, setDate] = useState(todayIso())
  const [fascia, setFascia] = useState('pranzo')
  const [tables, setTables] = useState([])
  const [history, setHistory] = useState([])
  const [error, setError] = useState('')
  const [draft, setDraft] = useState(null)
  const [saving, setSaving] = useState(false)

  const load = useCallback(async () => {
    setError('')
    try {
      const data = await api(`/gazza-sala?date=${date}&fascia=${fascia}`)
      setTables(Array.isArray(data?.tables) ? data.tables : [])
      setHistory(Array.isArray(data?.history) ? data.history : [])
    } catch (err) {
      setError(err?.message || 'Sala non disponibile')
    }
  }, [date, fascia])

  useEffect(() => {
    load()
  }, [load])

  function openTable(row) {
    const view = forPhone(row)
    setDraft({ ...view })
  }

  function patch(key, value) {
    setDraft((prev) => ({ ...prev, [key]: value }))
  }

  async function saveRow() {
    if (!draft) return
    setSaving(true)
    setError('')
    try {
      await api('/gazza-sala/tavolo', {
        method: 'PUT',
        body: JSON.stringify({ date, fascia, row: draft }),
      })
      setDraft(null)
      await load()
    } catch (err) {
      setError(err?.message || 'Salvataggio non riuscito')
    } finally {
      setSaving(false)
    }
  }

  async function markPaid() {
    if (!draft) return
    setSaving(true)
    setError('')
    try {
      await api('/gazza-sala/pagato', {
        method: 'POST',
        body: JSON.stringify({ date, fascia, table_id: draft.table_id, row: draft }),
      })
      setDraft(null)
      await load()
    } catch (err) {
      setError(err?.message || 'Pagato non registrato')
    } finally {
      setSaving(false)
    }
  }

  function removeHistory(entry) {
    Alert.alert('Elimina conto', 'Togliere questa riga dallo storico?', [
      { text: 'Annulla', style: 'cancel' },
      {
        text: 'Elimina',
        style: 'destructive',
        onPress: async () => {
          try {
            await api('/gazza-sala/storico/elimina', {
              method: 'POST',
              body: JSON.stringify({ date, fascia, id: entry.id }),
            })
            await load()
          } catch (err) {
            setError(err?.message || 'Eliminazione non riuscita')
          }
        },
      },
    ])
  }

  return (
    <View style={styles.screen}>
      <View style={styles.toolbar}>
        <Field label="Data" value={date} onChangeText={setDate} placeholder="AAAA-MM-GG" />
        <View style={styles.row}>
          {['pranzo', 'cena'].map((band) => (
            <Pressable key={band} onPress={() => setFascia(band)} style={[styles.chip, fascia === band && styles.chipOn]}>
              <Text style={[styles.chipText, fascia === band && styles.chipTextOn]}>{band === 'pranzo' ? 'Pranzo' : 'Cena'}</Text>
            </Pressable>
          ))}
        </View>
        <Notice>{error}</Notice>
      </View>
      <FlatList
        data={tables}
        keyExtractor={(item) => String(item.table_id)}
        contentContainerStyle={styles.list}
        refreshing={false}
        onRefresh={load}
        ListHeaderComponent={<Text style={styles.section}>Tavoli</Text>}
        renderItem={({ item }) => {
          const view = forPhone(item)
          const busy = view.status !== 'libero' || view.reservation_name || view.paid
          return (
            <Pressable onPress={() => openTable(item)} style={styles.table}>
              <Text style={styles.tableId}>Tavolo {item.table_id}</Text>
              <Text style={styles.tableMeta}>{busy ? `${view.reservation_name || 'Occupato'} · ${view.clients || '—'} · ${view.paid || '0'} €` : 'Libero'}</Text>
              <Text style={styles.counter}>Contatore {item.paid_total || '0'} €</Text>
            </Pressable>
          )
        }}
        ListFooterComponent={
          <View>
            <Text style={styles.section}>Storico</Text>
            {history.length === 0 ? <Text style={styles.empty}>Nessun conto in questa fascia.</Text> : null}
            {[...history].reverse().map((entry) => (
              <View key={entry.id} style={styles.table}>
                <Text style={styles.tableId}>Tavolo {entry.table_id} · {entry.reservation_name || 'Senza nome'}</Text>
                <Text style={styles.tableMeta}>{entry.paid || '0'} € · {entry.payment_type || '—'} · {entry.waiter || '—'}</Text>
                <Button label="Elimina" tone="ghost" onPress={() => removeHistory(entry)} />
              </View>
            ))}
          </View>
        }
      />
      <Modal visible={Boolean(draft)} animationType="slide" onRequestClose={() => setDraft(null)}>
        <View style={styles.modal}>
          <Text style={styles.modalTitle}>Tavolo {draft?.table_id}</Text>
          <Field label="Nome" value={draft?.reservation_name || ''} onChangeText={(v) => patch('reservation_name', v)} />
          <Field label="N. clienti" value={String(draft?.clients || '')} onChangeText={(v) => patch('clients', v)} keyboardType="number-pad" />
          <Field label="Fattura" value={draft?.invoice_number || ''} onChangeText={(v) => patch('invoice_number', v)} />
          <Field label="Cameriere" value={draft?.waiter || ''} onChangeText={(v) => patch('waiter', v)} />
          <Field label="Conto €" value={String(draft?.paid || '')} onChangeText={(v) => patch('paid', v)} keyboardType="decimal-pad" />
          <View style={styles.row}>
            {METHODS.map((method) => (
              <Pressable key={method} onPress={() => patch('payment_type', method)} style={[styles.chip, draft?.payment_type === method && styles.chipOn]}>
                <Text style={[styles.chipText, draft?.payment_type === method && styles.chipTextOn]}>{method}</Text>
              </Pressable>
            ))}
          </View>
          <Button label={saving ? 'Salvo…' : 'Salva'} onPress={saveRow} disabled={saving} />
          <Button label="Pagato" onPress={markPaid} disabled={saving} />
          <Button label="Chiudi" tone="ghost" onPress={() => setDraft(null)} />
        </View>
      </Modal>
    </View>
  )
}

const styles = StyleSheet.create({
  screen: { flex: 1, backgroundColor: colors.bg },
  toolbar: { padding: space.md, paddingBottom: 0 },
  list: { padding: space.md },
  row: { flexDirection: 'row', flexWrap: 'wrap', gap: 8, marginBottom: space.sm },
  chip: { borderWidth: 1, borderColor: colors.line, borderRadius: 999, paddingHorizontal: 12, paddingVertical: 8, backgroundColor: colors.card },
  chipOn: { backgroundColor: colors.accent, borderColor: colors.accent },
  chipText: { color: colors.text, fontWeight: '700' },
  chipTextOn: { color: '#fff' },
  section: { fontSize: 16, fontWeight: '800', color: colors.text, marginVertical: space.sm },
  table: { backgroundColor: colors.card, borderRadius: 14, padding: space.md, marginBottom: space.sm, borderWidth: 1, borderColor: colors.line },
  tableId: { fontWeight: '800', color: colors.text, fontSize: 16 },
  tableMeta: { color: colors.muted, marginTop: 4 },
  counter: { color: colors.accent, marginTop: 6, fontWeight: '700' },
  empty: { color: colors.muted },
  modal: { flex: 1, backgroundColor: colors.bg, padding: space.lg, paddingTop: 48 },
  modalTitle: { fontSize: 24, fontWeight: '800', color: colors.text, marginBottom: space.md },
})

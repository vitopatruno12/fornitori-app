import { useCallback, useEffect, useState } from 'react'
import { FlatList, Pressable, StyleSheet, Text, View } from 'react-native'
import { api, eur, primaNotaAccessCode, staffLocaleName, todayIso } from '../api'
import { SedePicker } from '../components/SedePicker'
import { Button, Field, Notice } from '../components/ui'
import { useWorkStation } from '../session'
import { colors, space } from '../theme'

const COMMON = [
  { id: 'fisc_ent', label: 'Fiscale ent', type: 'entrata', conto: null, description: '' },
  { id: 'fisc_usc', label: 'Fiscale usc', type: 'uscita', conto: null, description: '' },
  { id: 'nc_ent', label: 'NC ent', type: 'entrata', conto: 'NON_FISCALE', description: '' },
  { id: 'pos', label: 'POS', type: 'entrata', conto: 'POS', description: 'Incasso POS' },
  { id: 'fatture', label: 'Fatture emesse', type: 'entrata', conto: 'FATTURE_EMESSE', description: 'Fatture emesse' },
  { id: 'stacker', label: 'Svuotamento stacker', type: 'uscita', conto: 'SVUOTAMENTO_STACKER', description: 'Svuotamento stacker' },
  { id: 'banca', label: 'Versamento banca', type: 'uscita', conto: 'VERSAMENTO_BANCA', description: 'Versamento banca' },
  { id: 'cassetto', label: 'Movimento cassetto', type: 'uscita', conto: 'MOVIMENTO_CASSETTO', description: 'Movimento cassetto' },
]

const GAZZA = [
  { id: 'fisc_ent', label: 'Fisc/cont.Ent', type: 'entrata', conto: null, description: '' },
  { id: 'fisc_usc', label: 'Fisc/cont.Usc', type: 'uscita', conto: null, description: '' },
  { id: 'nc_ent', label: 'NC ent', type: 'entrata', conto: 'NON_FISCALE', description: '' },
  { id: 'nc_usc', label: 'NC usc', type: 'uscita', conto: 'NON_FISCALE', description: '' },
  { id: 'pos', label: 'POS', type: 'entrata', conto: 'POS', description: 'Incasso POS PostePay' },
  { id: 'pos_usc', label: 'POS storno', type: 'uscita', conto: 'POS', description: 'Storno POS PostePay' },
  { id: 'fatture', label: 'Fatture emesse', type: 'entrata', conto: 'FATTURE_EMESSE', description: 'Fatture emesse' },
  { id: 'coperti', label: 'Coperti N', type: 'entrata', conto: 'COPERTI', description: 'Coperti' },
  { id: 'banca', label: 'Versamento banca', type: 'uscita', conto: 'VERSAMENTO_BANCA', description: 'Versamento banca' },
  { id: 'cassetto', label: 'Movimento cassetto', type: 'uscita', conto: 'MOVIMENTO_CASSETTO', description: 'Movimento cassetto' },
]

function labelFor(entry, gazza) {
  const tags = gazza ? GAZZA : COMMON
  const hit = tags.find((tag) => (tag.conto || null) === (entry.conto || null) && tag.type === entry.type)
  return hit?.label || (entry.type === 'uscita' ? 'Uscita' : 'Entrata')
}

export default function PrimaNotaScreen({ route, navigation }) {
  const station = useWorkStation(route)
  if (!station) {
    return <SedePicker title="Scegli la sede" onPick={(stationId) => navigation.setParams({ stationId })} />
  }
  return <PrimaNotaBody station={station} />
}

function PrimaNotaBody({ station }) {
  const gazza = station?.id === 'gazza'
  const tags = gazza ? GAZZA : COMMON
  const [date, setDate] = useState(todayIso())
  const [rows, setRows] = useState([])
  const [tagId, setTagId] = useState(tags[0].id)
  const [amount, setAmount] = useState('')
  const [description, setDescription] = useState('')
  const [error, setError] = useState('')
  const [success, setSuccess] = useState('')
  const [busy, setBusy] = useState(false)
  const tag = tags.find((item) => item.id === tagId) || tags[0]

  const load = useCallback(async () => {
    setError('')
    const locale = await staffLocaleName(station)
    const code = await primaNotaAccessCode(station.activity, locale)
    const query = new URLSearchParams({
      date_from: date,
      date_to: date,
      activity: station.activity,
    })
    if (code) query.set('code', code)
    const data = await api(`/cash/entries?${query.toString()}`)
    setRows(Array.isArray(data) ? data : [])
  }, [date, station])

  useEffect(() => {
    load().catch((err) => setError(err?.message || 'Prima nota non disponibile'))
  }, [load])

  async function save() {
    const value = Number(String(amount).replace(',', '.'))
    if (!Number.isFinite(value) || value <= 0) {
      setError(tag.conto === 'COPERTI' ? 'Inserisci il numero di coperti' : 'Inserisci un importo valido')
      return
    }
    const text = description.trim() || tag.description
    if (!text) {
      setError('Scrivi la descrizione')
      return
    }
    setBusy(true)
    setError('')
    setSuccess('')
    try {
      const locale = await staffLocaleName(station)
      const code = await primaNotaAccessCode(station.activity, locale)
      const query = code ? `?code=${code}` : ''
      await api(`/cash/entries${query}`, {
        method: 'POST',
        body: JSON.stringify({
          entry_date: `${date}T12:00:00`,
          type: tag.type,
          amount: tag.conto === 'COPERTI' ? Math.round(value) : value,
          description: text,
          conto: tag.conto,
          activity: station.activity,
        }),
      })
      setAmount('')
      setDescription('')
      setSuccess('Movimento registrato')
      await load()
    } catch (err) {
      setError(err?.message || 'Salvataggio non riuscito')
    } finally {
      setBusy(false)
    }
  }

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
          <Field label="Data" value={date} onChangeText={setDate} placeholder="AAAA-MM-GG" />
          <Text style={styles.label}>Tipologia</Text>
          <View style={styles.row}>
            {tags.map((item) => (
              <Pressable key={item.id} onPress={() => setTagId(item.id)} style={[styles.chip, tagId === item.id && styles.chipOn]}>
                <Text style={[styles.chipText, tagId === item.id && styles.chipTextOn]}>{item.label}</Text>
              </Pressable>
            ))}
          </View>
          <Field
            label={tag.conto === 'COPERTI' ? 'Coperti N' : 'Importo €'}
            value={amount}
            onChangeText={setAmount}
            keyboardType="decimal-pad"
          />
          <Field label="Descrizione" value={description} onChangeText={setDescription} placeholder={tag.description || 'Descrizione'} />
          <Notice>{error}</Notice>
          <Notice tone="ok">{success}</Notice>
          <Button label={busy ? 'Registro…' : 'Registra'} onPress={save} disabled={busy} />
          <Text style={styles.section}>Movimenti del giorno</Text>
        </View>
      }
      ListEmptyComponent={<Text style={styles.empty}>Nessun movimento in questa data.</Text>}
      renderItem={({ item }) => (
        <View style={styles.card}>
          <Text style={styles.cardTitle}>{item.description || 'Movimento'}</Text>
          <Text style={styles.meta}>
            {labelFor(item, gazza)} · {item.conto === 'COPERTI' ? Math.round(Number(item.amount || 0)) : `${eur(item.amount)} €`}
          </Text>
        </View>
      )}
    />
  )
}

const styles = StyleSheet.create({
  screen: { flex: 1, backgroundColor: colors.bg },
  list: { padding: space.md },
  label: { color: colors.muted, fontWeight: '600', marginBottom: 6 },
  row: { flexDirection: 'row', flexWrap: 'wrap', gap: 8, marginBottom: space.md },
  chip: { borderWidth: 1, borderColor: colors.line, borderRadius: 999, paddingHorizontal: 12, paddingVertical: 8, backgroundColor: colors.card },
  chipOn: { backgroundColor: colors.accent, borderColor: colors.accent },
  chipText: { color: colors.text, fontWeight: '700' },
  chipTextOn: { color: '#fff' },
  section: { fontSize: 16, fontWeight: '800', marginTop: space.lg, marginBottom: space.sm, color: colors.text },
  card: { backgroundColor: colors.card, borderRadius: 14, padding: space.md, marginBottom: space.sm, borderWidth: 1, borderColor: colors.line },
  cardTitle: { fontWeight: '800', color: colors.text },
  meta: { color: colors.muted, marginTop: 4 },
  empty: { color: colors.muted },
})

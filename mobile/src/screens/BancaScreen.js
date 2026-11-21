import { useCallback, useEffect, useState } from 'react'
import { api, addDays, eur, todayIso } from '../api'
import { companyLabel } from '../companies'
import { RecordList } from '../components/RecordList'

function accountsOf(data) {
  if (Array.isArray(data)) return data
  return Array.isArray(data?.items) ? data.items : []
}

function statusLabel(account) {
  const status = String(account.connection_status || '')
  if (status === 'ok' || account.enable_banking_connected) return 'Collegato'
  if (status === 'warn') return 'Attenzione consenso'
  if (status === 'expired') return 'Consenso scaduto'
  if (status === 'disconnected') return 'Scollegato'
  return 'In elenco'
}

export default function BancaScreen({ navigation }) {
  const [rows, setRows] = useState([])
  const [error, setError] = useState('')

  const load = useCallback(async () => {
    setError('')
    const data = await api('/banca/accounts')
    setRows(
      accountsOf(data).map((account) => ({
        id: account.id,
        title: account.bank_name || 'Conto',
        meta: [account.account_name, companyLabel(account.company) || 'Società non assegnata'].filter(Boolean).join(' · '),
        extra: `${eur(account.saldo_disponibile)} €`,
        state: statusLabel(account),
      })),
    )
  }, [])

  useEffect(() => {
    load().catch((err) => setError(err?.message || 'Conti non disponibili'))
  }, [load])

  return (
    <RecordList
      rows={rows}
      error={error}
      hint="Tocca un conto per l'estratto degli ultimi 30 giorni."
      empty="Nessun conto."
      onRefresh={() => load().catch((err) => setError(err?.message || 'Conti non disponibili'))}
      onPressItem={(item) => navigation.navigate('Estratto', { accountId: item.id, title: item.title })}
    />
  )
}

export function EstrattoScreen({ route }) {
  const accountId = route.params?.accountId
  const [rows, setRows] = useState([])
  const [error, setError] = useState('')
  const [hint, setHint] = useState('')

  const load = useCallback(async () => {
    setError('')
    const from = addDays(todayIso(), -30)
    const data = await api(`/banca/accounts/${accountId}/estratto?date_from=${from}`)
    const lines = Array.isArray(data?.lines) ? data.lines : []
    setHint(`Dal ${from}. Iniziale ${eur(data?.saldo_iniziale)} € · finale ${eur(data?.saldo_finale)} €`)
    setRows(
      lines
        .slice()
        .reverse()
        .slice(0, 60)
        .map((line) => ({
          id: line.id || `${line.date}-${line.description}`,
          title: line.description || line.counterparty || 'Movimento',
          meta: [line.date, line.counterparty].filter(Boolean).join(' · '),
          extra: Number(line.entrata) > 0 ? `+${eur(line.entrata)} €` : Number(line.uscita) > 0 ? `−${eur(line.uscita)} €` : '',
        })),
    )
  }, [accountId])

  useEffect(() => {
    if (!accountId) return
    load().catch((err) => setError(err?.message || 'Estratto non disponibile'))
  }, [accountId, load])

  return (
    <RecordList
      rows={rows}
      error={error}
      hint={hint}
      empty="Nessun movimento nel periodo."
      onRefresh={() => load().catch((err) => setError(err?.message || 'Estratto non disponibile'))}
    />
  )
}

import { useCallback, useEffect, useState } from 'react'
import { Pressable, StyleSheet, Text, View } from 'react-native'
import { api, eur } from '../api'
import { COMPANIES, companyLabel } from '../companies'
import { RecordList } from '../components/RecordList'
import { colors, space } from '../theme'

function accountsOf(data) {
  if (Array.isArray(data)) return data
  return Array.isArray(data?.items) ? data.items : []
}

function openAmount(invoice) {
  if (invoice.payment_status === 'paid') return 0
  const total = Number(invoice.total) || 0
  const paid = Number(invoice.amount_paid) || 0
  return Math.max(0, Math.round((total - paid) * 100) / 100)
}

export default function MastriniScreen() {
  const [company, setCompany] = useState('')
  const [rows, setRows] = useState([])
  const [error, setError] = useState('')

  const load = useCallback(async () => {
    setError('')
    const companyQuery = company ? `&company=${encodeURIComponent(company)}` : ''
    const accountQuery = company ? `?company=${encodeURIComponent(company)}` : ''
    const [accountsData, invoices] = await Promise.all([
      api(`/banca/accounts${accountQuery}`),
      api(`/invoices?sync_from_bank=false${companyQuery}`),
    ])
    const accounts = accountsOf(accountsData)
    const list = Array.isArray(invoices) ? invoices : []
    const bySupplier = new Map()
    for (const invoice of list) {
      const open = openAmount(invoice)
      if (open <= 0) continue
      const name = invoice.supplier_name || 'Fornitore'
      const current = bySupplier.get(name) || { count: 0, amount: 0 }
      current.count += 1
      current.amount += open
      bySupplier.set(name, current)
    }
    const suppliers = [...bySupplier.entries()].sort((a, b) => b[1].amount - a[1].amount)
    const next = [
      ...accounts.map((account) => ({
        id: `c-${account.id}`,
        title: account.bank_name || 'Conto',
        meta: `Mastro ${account.ledger_code || '1100'} · ${account.account_name || companyLabel(account.company) || 'Conto'}`,
        extra: `${eur(account.saldo_disponibile)} €`,
        state: 'Conto',
      })),
      ...suppliers.map(([name, info]) => ({
        id: `f-${name}`,
        title: name,
        meta: `${info.count} fatture aperte`,
        extra: `${eur(info.amount)} €`,
        state: 'Da pagare',
      })),
    ]
    setRows(next)
  }, [company])

  useEffect(() => {
    load().catch((err) => setError(err?.message || 'Mastrini non disponibili'))
  }, [load])

  return (
    <RecordList
      rows={rows}
      error={error}
      hint="Conti della società e fornitori ancora aperti."
      empty="Nessun conto e nessuna fattura aperta."
      onRefresh={() => load().catch((err) => setError(err?.message || 'Mastrini non disponibili'))}
      header={
        <View style={styles.chips}>
          {COMPANIES.map((item) => (
            <Pressable key={item.id || 'all'} onPress={() => setCompany(item.id)} style={[styles.chip, company === item.id && styles.chipOn]}>
              <Text style={[styles.chipText, company === item.id && styles.chipTextOn]}>{item.label}</Text>
            </Pressable>
          ))}
        </View>
      }
    />
  )
}

const styles = StyleSheet.create({
  chips: { flexDirection: 'row', flexWrap: 'wrap', gap: 8, marginBottom: space.sm },
  chip: { borderWidth: 1, borderColor: colors.line, borderRadius: 999, paddingHorizontal: 12, paddingVertical: 6, backgroundColor: colors.card },
  chipOn: { backgroundColor: colors.accent, borderColor: colors.accent },
  chipText: { color: colors.text, fontWeight: '700' },
  chipTextOn: { color: '#fff' },
})

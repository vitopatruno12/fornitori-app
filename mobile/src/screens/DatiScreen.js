import { useCallback, useEffect, useState } from 'react'
import { addDays, api, eur, todayIso, weekRange } from '../api'
import { companyLabel } from '../companies'
import { RecordList } from '../components/RecordList'
import { STATIONS } from '../stations'

function day(value) {
  return String(value || '').slice(0, 10)
}

function listOf(data) {
  if (Array.isArray(data)) return data
  if (Array.isArray(data?.items)) return data.items
  if (Array.isArray(data?.rows)) return data.rows
  return []
}

function moneyRow(id, title, amount, meta) {
  return { id, title, meta, extra: `${eur(amount)} €` }
}

async function loadPanoramica() {
  const data = await api('/dashboard/summary')
  return [
    moneyRow('cassa', 'Saldo cassa', data.saldo_cassa),
    moneyRow('banca', 'Saldo banca', data.saldo_banca),
    moneyRow('ent', `Entrate ${data.month_label || 'mese'}`, data.entrate_mese),
    moneyRow('usc', `Uscite ${data.month_label || 'mese'}`, data.uscite_mese),
    {
      id: 'fatture',
      title: 'Fatture da pagare',
      meta: `${data.fatture_da_pagare_count || 0} documenti`,
      extra: `${eur(data.fatture_da_pagare_residuo)} €`,
    },
    ...(data.saldi_cassa_locali || []).map((row) => moneyRow(`loc-${row.activity}`, row.label || row.activity, row.saldo, 'Cassa locale')),
    ...(data.kpi_per_societa || []).map((row) => moneyRow(`kpi-${row.company}`, row.label || companyLabel(row.company), row.saldo_banca, 'Saldo banca società')),
  ]
}

function seriesRows(data) {
  const rows = listOf(data)
  const head = data?.total_incasso != null ? [moneyRow('tot', 'Totale', data.total_incasso)] : []
  return head.concat(
    rows
      .slice()
      .reverse()
      .slice(0, 40)
      .map((row, index) =>
        moneyRow(
          row.date || row.label || row.week_start || row.month_key || index,
          row.label || row.date || row.month_label || 'Periodo',
          row.incasso,
          row.weekday_label || '',
        ),
      ),
  )
}

async function loadAnalisi() {
  const data = await api('/analytics/overview?months=3')
  const machines = Array.isArray(data?.by_machine) ? data.by_machine : []
  const months = seriesRows(data?.monthly || {})
  return [
    ...machines.map((row) => ({
      id: row.model_id || row.model_label,
      title: row.model_label || 'Locale',
      meta: 'Incasso del periodo',
      extra: row.snapshot?.total_incasso != null ? `${eur(row.snapshot.total_incasso)} €` : '',
    })),
    ...months,
  ]
}

async function loadOrdini() {
  const data = await api('/supplier-orders?limit=40')
  return listOf(data).map((row) => ({
    id: row.id,
    title: row.supplier_name || 'Fornitore',
    meta: [day(row.order_date), row.delivery_location, row.merchandise_summary].filter(Boolean).join(' · '),
    state: row.status === 'sent' ? 'Inviato' : 'Da inviare',
  }))
}

async function loadConsegne() {
  const from = addDays(todayIso(), -21)
  const data = await api(`/deliveries?date_from=${from}`)
  return listOf(data)
    .slice(0, 50)
    .map((row) => ({
      id: row.id,
      title: row.supplier_name || 'Fornitore',
      meta: [day(row.delivery_date), row.product_description, row.ddt_number ? `DDT ${row.ddt_number}` : ''].filter(Boolean).join(' · '),
      extra: `${eur(row.total)} €`,
    }))
}

async function loadTrasportatori() {
  const data = await api('/carriers')
  return listOf(data).map((row) => ({
    id: row.id,
    title: row.name,
    meta: [row.van_label, row.van_plate].filter(Boolean).join(' · '),
    state: row.out_of_service ? 'Fuori servizio' : row.in_service ? 'In servizio' : 'In elenco',
  }))
}

async function loadMagazzino() {
  const data = await api('/warehouse/movements?limit=40')
  return listOf(data).map((row) => ({
    id: row.id,
    title: row.product_description,
    meta: [day(row.movement_at), row.location, row.operator_name].filter(Boolean).join(' · '),
    state: row.movement_type === 'out' ? 'Uscita' : 'Entrata',
  }))
}

async function loadTurni() {
  const range = weekRange(todayIso())
  const [shifts, members] = await Promise.all([
    api(`/staff/shifts?from=${range.from}&to=${range.to}`),
    api('/staff/members'),
  ])
  const names = new Map(listOf(members).map((row) => [row.id, row.name]))
  return listOf(shifts).map((row) => ({
    id: row.id,
    title: row.staff_member_name || names.get(row.staff_member_id) || 'Dipendente',
    meta: [day(row.work_date), row.time_start, row.time_end].filter(Boolean).join(' · '),
    state: row.entry_kind || '',
  }))
}

async function loadReport() {
  const data = await api('/staff/members')
  return listOf(data)
    .filter((row) => row.is_active !== false)
    .map((row) => ({
      id: row.id,
      title: row.name,
      meta: row.section || 'Personale',
    }))
}

async function loadTecnici() {
  const data = await api('/support-technicians')
  return listOf(data).map((row) => ({
    id: row.id,
    title: row.full_name,
    meta: row.specialty || 'Tecnico',
  }))
}

async function loadVne() {
  const data = await api('/vne/models')
  return listOf(data).map((row) => ({
    id: row.id,
    title: row.label || row.id,
    state: row.configured ? 'Configurata' : 'Non configurata',
  }))
}

async function loadOraria() {
  const data = await api('/analytics/hourly?months=3')
  const cells = Array.isArray(data?.cells) ? data.cells : []
  return cells
    .filter((row) => Number(row.avg_amount) > 0)
    .sort((a, b) => Number(b.avg_amount) - Number(a.avg_amount))
    .slice(0, 24)
    .map((row) => ({
      id: `${row.weekday}-${row.hour}`,
      title: `${row.weekday_label || ''} ${row.slot_label || ''}`.trim(),
      meta: 'Media della fascia',
      extra: `${eur(row.avg_amount)} €`,
    }))
}

async function loadCodici() {
  const data = await api('/staff/locale-packs')
  return listOf(data).map((row) => ({
    id: row.locale_name,
    title: row.locale_name,
    meta: `${row.member_count || 0} dipendenti`,
    state: row.requires_access_code ? 'Protetto da codice' : 'Aperto',
  }))
}

async function loadOperatori() {
  return STATIONS.map((station) => ({
    id: station.id,
    title: station.label,
    meta: station.locale,
    state: station.sala ? 'Con gestione sala' : 'Prima nota e personale',
  }))
}

async function loadImpostazioni() {
  const data = await api('/banca/accounts')
  const accounts = Array.isArray(data?.items) ? data.items : listOf(data)
  return accounts.map((account) => ({
    id: account.id,
    title: account.bank_name || 'Conto',
    meta: account.account_name || '',
    extra: companyLabel(account.company) || 'Società non assegnata',
  }))
}

const LOADERS = {
  panoramica: { hint: 'Numeri del gestionale.', load: loadPanoramica },
  dashboard: { hint: 'Quadro di cassa, banca e fatture.', load: loadPanoramica },
  analisi: { hint: 'Incassi dei locali.', load: loadAnalisi },
  giornaliero: { hint: 'Incasso per giorno.', load: async () => seriesRows(await api('/analytics/daily?days=21')) },
  settimanale: { hint: 'Incasso per settimana.', load: async () => seriesRows(await api('/analytics/weekly?weeks=12')) },
  mensile: { hint: 'Incasso per mese.', load: async () => seriesRows(await api('/analytics/monthly?months=6')) },
  oraria: { hint: 'Fasce con più incasso.', load: loadOraria },
  pianificazione: { hint: 'Turni di questa settimana.', load: loadTurni },
  ordini: { hint: 'Ultimi ordini ai fornitori.', load: loadOrdini },
  consegna: { hint: 'Consegne delle ultime tre settimane.', load: loadConsegne },
  storico: { hint: 'Consegne delle ultime tre settimane.', load: loadConsegne },
  trasportatori: { hint: 'Mezzi e stato di servizio.', load: loadTrasportatori },
  magazzino: { hint: 'Ultimi movimenti di magazzino.', load: loadMagazzino },
  report: { hint: 'Dipendenti attivi.', load: loadReport },
  tecnici: { hint: 'Tecnici in anagrafica.', load: loadTecnici },
  vne: { hint: 'Casse automatiche configurate.', load: loadVne },
  codici: { hint: 'Locali del personale. Il codice resta sul computer.', load: loadCodici },
  operatori: { hint: 'Postazioni del gestionale.', load: loadOperatori },
  impostazioni: { hint: 'Società assegnata a ogni conto.', load: loadImpostazioni },
}

export default function DatiScreen({ route }) {
  const kind = route.params?.kind || 'panoramica'
  const spec = LOADERS[kind] || LOADERS.panoramica
  const [rows, setRows] = useState([])
  const [error, setError] = useState('')

  const load = useCallback(async () => {
    setError('')
    setRows(await spec.load())
  }, [spec])

  useEffect(() => {
    load().catch((err) => setError(err?.message || 'Dati non disponibili'))
  }, [load])

  return (
    <RecordList
      rows={rows}
      error={error}
      hint={spec.hint}
      empty="Nessun dato in questa voce."
      onRefresh={() => load().catch((err) => setError(err?.message || 'Dati non disponibili'))}
    />
  )
}

import React, { useEffect, useMemo, useRef, useState } from 'react'
import { fetchSuppliers } from '../services/suppliersService'
import { fetchEntries, createEntry, updateEntry, deleteEntry, deleteEntriesForDay, deleteEntriesForRange, fetchDailySummary, fetchRangeSummary, getExportUrl, fetchPrimaNotaLinkOptions, fetchPrimaNotaAccessCode, fetchPrimaNotaLocalePacks, fetchPrimaNotaLocalePack, upsertPrimaNotaLocalePack, deletePrimaNotaLocalePack, fetchPaperClosings, upsertPaperClosing } from '../services/cashService'
import { collectCachedCashEntries, invalidateCachePrefix } from '../offline/offlineCache.js'
import { isOnline } from '../offline/offlineStatus.js'
import { fetchStaffLocaleAccessCode, fetchStaffLocalePack, fetchStaffLocalePacks, upsertStaffLocalePack } from '../services/staffService'
import { fetchAccounts, fetchPaymentMethods, fetchCategories } from '../services/referenceService'
import { fetchCustomers } from '../services/customersService'
import PrimaNotaLocalePicker from '../components/PrimaNotaLocalePicker'
import StaffSectionBackupBar from '../components/StaffSectionBackupBar.jsx'
import WorkbookGrid from '../components/WorkbookGrid.jsx'
import {
  formatPrimaNotaBackupLabel,
  getLatestPrimaNotaBackup,
  movementBackupKey,
  savePrimaNotaBackup,
} from '../utils/primaNotaLocalBackup.js'
import PrimaNotaExcelSummaryTable from '../components/PrimaNotaExcelSummaryTable.jsx'
import {
  buildPrimaNotaDailyCashRows,
  buildPrimaNotaDailySalesRows,
} from '../utils/primaNotaDailySalesWorkbook.js'
import {
  PRIMA_NOTA_MOVEMENTS_COLUMNS,
  PRIMA_NOTA_MOVEMENTS_WORKBOOK_TITLE,
  cassettoOperazioni,
  primaNotaMovementCellValue,
  primaNotaMovementMatchesSearch,
  primaNotaMovementTotalsLabel,
} from '../utils/primaNotaMovementsWorkbook.js'
import { useOperatorTabletLight } from '../utils/operatorTabletLight.js'
import { downloadPrimaNotaMovementsPdf, generatePrimaNotaMovementsPdf } from '../utils/primaNotaMovementsPdf.js'
import { downloadVneTableExcel } from '../utils/vneTableExport.js'
import {
  generateLocaleAccessCode,
  isValidLocaleAccessCode,
  normalizeLocaleAccessCode,
} from '../utils/staffLocaleAccessCode.js'
import {
  getStaffLocaleLinkForActivity,
  resolveStaffLocaleName,
  staffLocaleHint,
  staffLocaleRequiresCode,
} from '../utils/primaNotaStaffLocaleLink.js'
import {
  clearStoredPrimaNotaAccessCode,
  listStoredPrimaNotaAccessSlugs,
  readStoredPrimaNotaAccessCode,
  saveStoredPrimaNotaAccessCode,
} from '../utils/primaNotaLocaleAccess.js'
import {
  DEFAULT_PRIMA_NOTA_ACTIVITY,
  loadPrimaNotaLocales,
  localeLabel,
  normalizePrimaNotaActivity,
  removeLocaleById,
} from '../constants/primaNotaLocales'
import { getOperatorStationActivitySlug } from '../utils/operatorStationLocale.js'
import { getLockedOperatorStationId } from '../utils/operatorMode.ts'

const CONTO_NON_FISCALE = 'NON_FISCALE'
const CONTO_POS = 'POS'
const CONTO_FATTURE_EMESSE = 'FATTURE_EMESSE'
const CONTO_CONTANTI = 'CONTANTI'
const CONTO_REFILL = 'REFILL'
const CONTO_STACKER_SVUOTAMENTO = 'SVUOTAMENTO_STACKER'
const CONTO_VERSAMENTO_BANCA = 'VERSAMENTO_BANCA'
const CONTO_MOVIMENTO_CASSETTO = 'MOVIMENTO_CASSETTO'
const CONTO_COPERTI = 'COPERTI'

const REGISTRO_CHIUSO_SAVE_MSG =
  'Registro chiuso: non puoi salvare. Apri con Accedi per salvare i movimenti.'

const MOVEMENT_KIND_OPTIONS = [
  'all',
  'entrata',
  'uscita',
  'fiscale',
  'nf',
  'nf_ent',
  'nf_usc',
  'pos',
  'fatture_emesse',
  'contanti',
  'refill',
  'stacker_svuotamento',
  'coperti',
  'versamento_banca',
  'movimento_cassetto',
]

function isIsoDate(value) {
  return /^\d{4}-\d{2}-\d{2}$/.test(String(value || '').trim())
}

function addCalendarMonths(ymd, months) {
  const src = String(ymd || '').slice(0, 10)
  if (!isIsoDate(src)) return src
  const [yearRaw, monthRaw, dayRaw] = src.split('-').map(Number)
  const monthIndex = monthRaw - 1 + Number(months || 0)
  const year = yearRaw + Math.floor(monthIndex / 12)
  const month = ((monthIndex % 12) + 12) % 12
  const lastDay = new Date(year, month + 1, 0).getDate()
  const day = Math.min(dayRaw, lastDay)
  return `${year}-${String(month + 1).padStart(2, '0')}-${String(day).padStart(2, '0')}`
}

function defaultMovementPeriodFrom(toYmd) {
  return addCalendarMonths(toYmd, -1)
}

function operatorPrimaNotaDateKey(stationId, activitySlug) {
  const sid = String(stationId || 'operatore').trim().toLowerCase()
  const act = String(activitySlug || 'default').trim().toLowerCase()
  return `atlasOperatorPrimaNotaDate:v1:${sid}:${act}`
}

function readStoredOperatorPrimaNotaDate(key) {
  if (!key) return null
  try {
    const raw = sessionStorage.getItem(key)
    if (isIsoDate(raw)) return String(raw).trim()
  } catch {
    // ignore
  }
  return null
}

function writeStoredOperatorPrimaNotaDate(key, ymd) {
  if (!key || !isIsoDate(ymd)) return
  try {
    sessionStorage.setItem(key, ymd)
  } catch {
    // ignore
  }
}

function resolveInitialPrimaNotaDate({ todayIso, operatorMode, operatorStationId, activitySlug }) {
  if (!operatorMode) return todayIso
  const saved = readStoredOperatorPrimaNotaDate(operatorPrimaNotaDateKey(operatorStationId, activitySlug))
  return saved || todayIso
}

function isExtraCassaConto(conto) {
  return conto === CONTO_POS || conto === CONTO_REFILL || conto === CONTO_FATTURE_EMESSE || conto === CONTO_COPERTI
}

function isCassaUscitaForcedConto(conto) {
  return conto === CONTO_STACKER_SVUOTAMENTO || conto === CONTO_VERSAMENTO_BANCA || conto === CONTO_MOVIMENTO_CASSETTO
}

function flowTagFromConto(conto) {
  if (conto === CONTO_NON_FISCALE) return 'non_fiscale'
  if (conto === CONTO_POS) return 'pos'
  if (conto === CONTO_FATTURE_EMESSE) return 'fatture_emesse'
  if (conto === CONTO_CONTANTI) return 'fiscale'
  if (conto === CONTO_REFILL) return 'refill'
  if (conto === CONTO_STACKER_SVUOTAMENTO) return 'stacker_svuotamento'
  if (conto === CONTO_COPERTI) return 'coperti'
  if (conto === CONTO_VERSAMENTO_BANCA) return 'versamento_banca'
  if (conto === CONTO_MOVIMENTO_CASSETTO) return 'movimento_cassetto'
  return 'fiscale'
}

function normalizeDateRange(from, to) {
  if (!from && !to) return { from: '', to: '' }
  const a = from || to
  const b = to || from
  if (a <= b) return { from: a, to: b }
  return { from: b, to: a }
}

export default function PrimaNotaPage({ operatorMode = false, stationId = null }) {
  const operatorStationId = operatorMode ? stationId || getLockedOperatorStationId() : null
  const tabletLight = useOperatorTabletLight()
  /** Postazione su tablet: stessa tabella Excel, celle di testo al posto di un campo per cella. */
  const tabletTable = Boolean(operatorMode && tabletLight)
  const gazzaStation = operatorStationId === 'gazza'
  const fiscaleEntLabel = gazzaStation ? 'Fisc/cont.Ent' : 'Fiscale ent'
  const fiscaleUscLabel = gazzaStation ? 'Fisc/cont.Usc' : 'Fiscale usc'
  const movementColumns = gazzaStation
    ? PRIMA_NOTA_MOVEMENTS_COLUMNS.map((col) => {
        if (col.id === 'fiscale_ent') return { ...col, label: fiscaleEntLabel, width: 120 }
        if (col.id === 'fiscale_usc') return { ...col, label: fiscaleUscLabel, width: 120 }
        if (col.id === 'stacker_svuotamento') return { ...col, id: 'coperti', label: 'Coperti N', width: 100 }
        return col
      })
    : PRIMA_NOTA_MOVEMENTS_COLUMNS
  const operatorActivitySlug = operatorStationId ? getOperatorStationActivitySlug(operatorStationId) : ''
  const operatorPrimaNotaBackupScope = operatorStationId ? String(operatorStationId).trim().toLowerCase() : ''
  const formatLocalIsoDate = (d) => {
    const y = d.getFullYear()
    const m = String(d.getMonth() + 1).padStart(2, '0')
    const day = String(d.getDate()).padStart(2, '0')
    return `${y}-${m}-${day}`
  }
  const todayIso = formatLocalIsoDate(new Date())
  const currentYearMonth = todayIso.slice(0, 7)
  const currentMonthFrom = `${currentYearMonth}-01`
  const monthStart = new Date(`${currentYearMonth}-01T00:00:00`)
  const currentMonthTo = formatLocalIsoDate(new Date(monthStart.getFullYear(), monthStart.getMonth() + 1, 0))

  const [locales, setLocales] = useState(() => loadPrimaNotaLocales())
  const [activeActivity, setActiveActivity] = useState(() => {
    const list = loadPrimaNotaLocales()
    if (operatorActivitySlug) {
      return normalizePrimaNotaActivity(operatorActivitySlug, list)
    }
    try {
      const saved = sessionStorage.getItem('primaNotaActivity')
      if (saved) return normalizePrimaNotaActivity(saved, list)
    } catch {
      // ignore
    }
    return DEFAULT_PRIMA_NOTA_ACTIVITY
  })
  const activeActivityLabel = localeLabel(activeActivity, locales)
  const pickerLocales = useMemo(() => {
    if (!operatorMode || !operatorActivitySlug) return locales
    return locales.filter((loc) => String(loc?.id || '').trim().toLowerCase() === operatorActivitySlug)
  }, [locales, operatorMode, operatorActivitySlug])

  useEffect(() => {
    if (!operatorMode || !operatorActivitySlug) return
    const next = normalizePrimaNotaActivity(operatorActivitySlug, locales)
    if (next !== activeActivity) setActiveActivity(next)
  }, [operatorMode, operatorActivitySlug, locales, activeActivity])

  const [suppliers, setSuppliers] = useState([])
  const [entries, setEntries] = useState([])
  const [summary, setSummary] = useState(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [success, setSuccess] = useState('')

  const initialWorkDate = resolveInitialPrimaNotaDate({
    todayIso,
    operatorMode,
    operatorStationId,
    activitySlug: operatorActivitySlug,
  })

  const [selectedDate, setSelectedDate] = useState(() => initialWorkDate)
  const [movementPeriodFrom, setMovementPeriodFrom] = useState(() => defaultMovementPeriodFrom(initialWorkDate))
  const [movementPeriodTo, setMovementPeriodTo] = useState(() => initialWorkDate)
  const [exportDateFrom, setExportDateFrom] = useState('')
  const [exportDateTo, setExportDateTo] = useState('')
  const [resetRangeFrom, setResetRangeFrom] = useState(currentMonthFrom)
  const [resetRangeTo, setResetRangeTo] = useState(currentMonthTo)
  const [summaryScope, setSummaryScope] = useState('day')
  const [openingCashInput, setOpeningCashInput] = useState('')

  const [formType, setFormType] = useState('entrata')
  const [formAmount, setFormAmount] = useState('')
  const [formDescription, setFormDescription] = useState('')
  const [formNote, setFormNote] = useState('')
  const [formConto, setFormConto] = useState('')
  const [formFlowTag, setFormFlowTag] = useState('fiscale') // fiscale | non_fiscale | pos | fatture_emesse | contanti | refill | stacker_svuotamento | coperti | versamento_banca | movimento_cassetto
  const posUscitaAllowed = String(activeActivity || '').trim().toLowerCase() === 'pg'
  const copertiForm = formFlowTag === 'coperti'
  const extraCassaEntrataOnly = formFlowTag === 'fatture_emesse' || (formFlowTag === 'pos' && !posUscitaAllowed)
  const cassaUscitaOnly = formFlowTag === 'versamento_banca' || formFlowTag === 'stacker_svuotamento' || formFlowTag === 'movimento_cassetto'
  const [formRifDocumento, setFormRifDocumento] = useState('')
  const [formSupplierId, setFormSupplierId] = useState('')
  const [formInvoiceId, setFormInvoiceId] = useState('')
  const [formDeliveryId, setFormDeliveryId] = useState('')
  const [formCustomerId, setFormCustomerId] = useState('')
  const [formAccountId, setFormAccountId] = useState('')
  const [formPaymentMethodId, setFormPaymentMethodId] = useState('')
  const [formCategoryId, setFormCategoryId] = useState('')
  const [accounts, setAccounts] = useState([])
  const [paymentMethods, setPaymentMethods] = useState([])
  const [categories, setCategories] = useState([])
  const [customers, setCustomers] = useState([])
  const [linkOptions, setLinkOptions] = useState({ invoices: [], deliveries: [] })
  const [formEntryDate, setFormEntryDate] = useState(() => initialWorkDate)
  const [saving, setSaving] = useState(false)
  const [editingId, setEditingId] = useState(null)
  const [deletingDay, setDeletingDay] = useState(false)
  const [deletingRange, setDeletingRange] = useState(false)
  const [refreshingRiepilogo, setRefreshingRiepilogo] = useState(false)
  const [highlightEntryId, setHighlightEntryId] = useState(null)
  const [focusEntryMessage, setFocusEntryMessage] = useState('')
  const highlightScrollDoneRef = useRef(null)
  const formAnchorRef = useRef(null)
  const [drawerEntry, setDrawerEntry] = useState(null)
  const [movementSearch, setMovementSearch] = useState('')
  const [movementSearchDraft, setMovementSearchDraft] = useState('')
  const [movementKind, setMovementKind] = useState('all')
  const [dashboardFilterActive, setDashboardFilterActive] = useState(false)
  const dashboardPreFiltersRef = useRef(null)
  const [backupMeta, setBackupMeta] = useState(
    () => getLatestPrimaNotaBackup(operatorPrimaNotaBackupScope)?.savedAt ?? null,
  )
  const [backupBusy, setBackupBusy] = useState(false)
  const [pdfBusy, setPdfBusy] = useState(false)
  const [excelBusy, setExcelBusy] = useState(false)
  const [letturaDay, setLetturaDay] = useState(() => selectedDate)
  const [letturaContanti, setLetturaContanti] = useState('')
  const [letturaPos, setLetturaPos] = useState('')
  const [letturaNc, setLetturaNc] = useState('')
  const [letturaFatture, setLetturaFatture] = useState('')
  const [letturaBusy, setLetturaBusy] = useState(false)
  const letturaFetchGen = useRef(0)
  const letturaDirtyRef = useRef(false)
  const letturaDaySeenRef = useRef(null)
  const [localeAccessCode, setLocaleAccessCode] = useState('')
  const [staffLocaleSummaries, setStaffLocaleSummaries] = useState([])
  const [protectedLocaleSummaries, setProtectedLocaleSummaries] = useState([])
  const [unlockedSlugs, setUnlockedSlugs] = useState(() => new Set(listStoredPrimaNotaAccessSlugs()))
  const [unlockBusy, setUnlockBusy] = useState(false)
  const [saveCodeBusy, setSaveCodeBusy] = useState(false)
  const [deleteBusy, setDeleteBusy] = useState(false)
  const [localeAccessMetaReady, setLocaleAccessMetaReady] = useState(false)
  const [pauseAutoUnlockSlug, setPauseAutoUnlockSlug] = useState('')
  const unlockRequestRef = useRef(0)
  const desiredActivityRef = useRef(String(activeActivity || '').trim().toLowerCase())
  const entriesLoadSeq = useRef(0)

  const protectedSlugs = useMemo(() => {
    const slugs = new Set()
    for (const loc of locales) {
      const id = String(loc?.id || '').trim().toLowerCase()
      if (!id) continue
      if (staffLocaleRequiresCode(id, staffLocaleSummaries)) {
        slugs.add(id)
      }
    }
    for (const row of protectedLocaleSummaries) {
      if (row?.requires_access_code && row?.activity_slug) {
        slugs.add(String(row.activity_slug).trim().toLowerCase())
      }
    }
    return [...slugs]
  }, [locales, staffLocaleSummaries, protectedLocaleSummaries])

  const unlockedSlugsList = useMemo(() => [...unlockedSlugs], [unlockedSlugs])

  const operatorActivityDateRef = useRef(activeActivity)
  useEffect(() => {
    if (!operatorMode) return
    desiredActivityRef.current = String(activeActivity || '').trim().toLowerCase()
    if (operatorActivityDateRef.current === activeActivity) return
    operatorActivityDateRef.current = activeActivity
    const saved = readStoredOperatorPrimaNotaDate(
      operatorPrimaNotaDateKey(operatorStationId, activeActivity),
    )
    if (!saved) return
    setSelectedDate(saved)
    setFormEntryDate(saved)
    // Postazione: giornata salvata = elenco di quel solo giorno (non intervallo 1 mese)
    setSummaryScope('day')
    setMovementPeriodFrom(saved)
    setMovementPeriodTo(saved)
  }, [operatorMode, operatorStationId, activeActivity])

  useEffect(() => {
    if (!operatorMode || !isIsoDate(selectedDate)) return
    writeStoredOperatorPrimaNotaDate(
      operatorPrimaNotaDateKey(operatorStationId, activeActivity),
      selectedDate,
    )
  }, [operatorMode, operatorStationId, activeActivity, selectedDate])

  const activeStaffLocaleHint = staffLocaleHint(activeActivity, staffLocaleSummaries)
  const activeUsesStaffCode = Boolean(getStaffLocaleLinkForActivity(activeActivity))

  function activeLocaleNeedsCode() {
    return protectedSlugs.includes(String(activeActivity || '').trim().toLowerCase())
  }

  function isActiveLocaleUnlocked() {
    const slug = String(activeActivity || '').trim().toLowerCase()
    if (!slug) return false
    if ([...unlockedSlugs].some((s) => String(s || '').trim().toLowerCase() === slug)) return true
    // Sessione già aperta in questo browser (codice salvato).
    return isValidLocaleAccessCode(readStoredPrimaNotaAccessCode(slug))
  }

  function hasActiveLocaleAccess() {
    if (!activeLocaleNeedsCode()) return true
    const slug = String(activeActivity || '').trim().toLowerCase()
    const unlocked = [...unlockedSlugs].some((s) => String(s || '').trim().toLowerCase() === slug)
    if (!unlocked && !isValidLocaleAccessCode(readStoredPrimaNotaAccessCode(slug))) return false
    return isValidLocaleAccessCode(resolveActiveAccessCode())
  }

  function canQueryCashData() {
    if (!localeAccessMetaReady) return false
    return hasActiveLocaleAccess()
  }

  async function refreshLocaleAccessMeta() {
    try {
      await Promise.all([refreshStaffLocaleSummaries(), refreshProtectedLocaleSummaries()])
    } finally {
      setLocaleAccessMetaReady(true)
    }
  }

  function isRegisterClosed() {
    if (!localeAccessMetaReady) return false
    return activeLocaleNeedsCode() && !hasActiveLocaleAccess()
  }

  function movementMutationError(err, fallback) {
    if (isRegisterClosed()) return REGISTRO_CHIUSO_SAVE_MSG
    const msg = String(err?.message || '')
    if (/403/.test(msg) && /codice locale/i.test(msg)) return REGISTRO_CHIUSO_SAVE_MSG
    return fallback
  }

  function resolveActiveAccessCode() {
    const stored = readStoredPrimaNotaAccessCode(activeActivity)
    const typed = normalizeLocaleAccessCode(localeAccessCode)
    if (isValidLocaleAccessCode(typed)) return typed
    if (isValidLocaleAccessCode(stored)) return stored
    return undefined
  }

  async function refreshStaffLocaleSummaries() {
    try {
      const rows = await fetchStaffLocalePacks()
      setStaffLocaleSummaries(Array.isArray(rows) ? rows : [])
    } catch {
      setStaffLocaleSummaries([])
    }
  }

  async function refreshProtectedLocaleSummaries() {
    try {
      const rows = await fetchPrimaNotaLocalePacks()
      setProtectedLocaleSummaries(Array.isArray(rows) ? rows : [])
    } catch {
      setProtectedLocaleSummaries([])
    }
  }

  async function verifyLocaleAccess(activityId, code) {
    const slug = String(activityId || '').trim().toLowerCase()
    if (!slug) return { ok: false, needsCode: true }
    const normalized = normalizeLocaleAccessCode(code)
    if (!isValidLocaleAccessCode(normalized)) return { ok: false, needsCode: true }
    const stored = readStoredPrimaNotaAccessCode(slug)
    if (stored && stored === normalized) {
      setUnlockedSlugs((prev) => new Set([...prev, slug]))
      return { ok: true }
    }

    let staffRejected = false
    if (staffLocaleRequiresCode(slug, staffLocaleSummaries)) {
      const staffName = resolveStaffLocaleName(slug, staffLocaleSummaries)
      if (staffName) {
        try {
          await fetchStaffLocalePack(staffName, normalized)
          saveStoredPrimaNotaAccessCode(slug, normalized)
          setUnlockedSlugs((prev) => new Set([...prev, slug]))
          return { ok: true }
        } catch {
          staffRejected = true
        }
      } else {
        staffRejected = true
      }
    }

    const primaNotaProtected = protectedLocaleSummaries.some(
      (row) => String(row?.activity_slug || '').trim().toLowerCase() === slug && row?.requires_access_code,
    )
    if (primaNotaProtected) {
      try {
        await fetchPrimaNotaLocalePack(slug, normalized)
        saveStoredPrimaNotaAccessCode(slug, normalized)
        setUnlockedSlugs((prev) => new Set([...prev, slug]))
        return { ok: true }
      } catch {
        return { ok: false, wrongCode: true }
      }
    }
    if (staffRejected) return { ok: false, wrongCode: true }
    return { ok: true }
  }

  async function handleVerifyAndSelectLocale(activityId, code) {
    const slug = String(activityId || '').trim().toLowerCase()
    const alreadyOpen =
      Boolean(slug) &&
      protectedSlugs.includes(slug) &&
      [...unlockedSlugs].some((s) => String(s || '').trim().toLowerCase() === slug)
    if (alreadyOpen) return true
    const requestId = ++unlockRequestRef.current
    setUnlockBusy(true)
    setError('')
    try {
      const access = await verifyLocaleAccess(activityId, code)
      if (unlockRequestRef.current !== requestId) return false
      if (desiredActivityRef.current !== slug) return false
      if (!access.ok) {
        if (!access.needsCode) {
          setError('Codice errato: non puoi aprire questo locale.')
        }
        return false
      }
      const normalized = normalizeLocaleAccessCode(code)
      // Sempre persisti: altrimenti Chiudi/Accedi e il reload perdono lo stato aperto.
      if (isValidLocaleAccessCode(normalized)) {
        saveStoredPrimaNotaAccessCode(slug, normalized)
      }
      selectActivity(activityId)
      setLocaleAccessCode(normalized)
      setUnlockedSlugs((prev) => new Set([...prev, slug]))
      setSuccess(`Locale «${localeLabel(activityId, locales)}» aperto.`)
      return true
    } finally {
      setUnlockBusy(false)
    }
  }

  async function resolveLocaleAccessCode(activityId) {
    const slug = String(activityId || '').trim().toLowerCase()
    if (!slug) return ''
    const staffName = resolveStaffLocaleName(slug, staffLocaleSummaries)
    const candidates = []
    const push = (value) => {
      const code = normalizeLocaleAccessCode(value)
      if (isValidLocaleAccessCode(code) && !candidates.includes(code)) candidates.push(code)
    }
    if (staffName && staffLocaleRequiresCode(slug, staffLocaleSummaries)) {
      push(await fetchStaffLocaleAccessCode(staffName))
    }
    push(readStoredPrimaNotaAccessCode(slug))
    push(await fetchPrimaNotaAccessCode(slug))
    if (staffName) push(await fetchStaffLocaleAccessCode(staffName))
    for (const code of candidates) {
      const access = await verifyLocaleAccess(slug, code)
      if (access.ok) return code
    }
    return ''
  }

  function handleCloseLocaleAccess() {
    const slug = String(activeActivity || '').trim().toLowerCase()
    if (!slug) return
    setPauseAutoUnlockSlug(slug)
    const wasOpen =
      [...unlockedSlugs].some((s) => String(s || '').trim().toLowerCase() === slug) ||
      isValidLocaleAccessCode(readStoredPrimaNotaAccessCode(slug))
    clearStoredPrimaNotaAccessCode(slug)
    setUnlockedSlugs((prev) => {
      const next = new Set([...prev].map((s) => String(s || '').trim().toLowerCase()).filter(Boolean))
      next.delete(slug)
      return next
    })
    setLocaleAccessCode('')
    setDrawerEntry(null)
    setUnlockBusy(false)
    setError('')
    if (wasOpen) {
      setSuccess(`Registro «${activeActivityLabel}» chiuso. Clicca Accedi: il codice si ricarica da solo.`)
    } else {
      setSuccess(`Registro «${activeActivityLabel}» già chiuso.`)
    }
  }

  async function handleDeleteCustomLocale(loc) {
    if (!loc?.id) return false
    const label = loc.label || loc.id
    const slug = String(loc.id || '').trim().toLowerCase()
    let code = ''
    const needsCode = protectedSlugs.some((s) => String(s || '').trim().toLowerCase() === slug)
    if (needsCode) {
      if (String(activeActivity || '').trim().toLowerCase() === slug) {
        code = normalizeLocaleAccessCode(localeAccessCode)
      }
      if (!isValidLocaleAccessCode(code)) {
        code = readStoredPrimaNotaAccessCode(slug)
      }
      if (!isValidLocaleAccessCode(code)) {
        setError(`Per eliminare «${label}» seleziona il registro e inserisci il codice a 6 cifre.`)
        return false
      }
    }
    if (
      !window.confirm(
        `Eliminare il registro «${label}» dall’elenco?\n\nSparisce da questo browser. I movimenti cassa già salvati sul server non vengono cancellati.`,
      )
    ) {
      return false
    }
    setDeleteBusy(true)
    setError('')
    try {
      try {
        await deletePrimaNotaLocalePack(slug, code || undefined)
      } catch {
        // nessun pack sul server
      }
      clearStoredPrimaNotaAccessCode(slug)
      const next = removeLocaleById(slug)
      setLocales(next)
      setUnlockedSlugs((prev) => {
        const s = new Set([...prev].map((x) => String(x || '').trim().toLowerCase()))
        s.delete(slug)
        return s
      })
      await refreshProtectedLocaleSummaries()
      if (String(activeActivity || '').trim().toLowerCase() === slug) {
        const fallback = next[0]?.id || DEFAULT_PRIMA_NOTA_ACTIVITY
        selectActivity(fallback)
      }
      setSuccess(`Registro «${label}» eliminato.`)
      return true
    } catch (e) {
      setError(e?.message || 'Impossibile eliminare il registro.')
      return false
    } finally {
      setDeleteBusy(false)
    }
  }

  async function handleSaveLocaleAccessCode() {
    const code = normalizeLocaleAccessCode(localeAccessCode)
    if (!isValidLocaleAccessCode(code)) {
      setError('Inserisci o genera un codice a 6 cifre prima di salvarlo.')
      return
    }
    setSaveCodeBusy(true)
    setError('')
    try {
      const saved = await upsertPrimaNotaLocalePack(activeActivity, activeActivityLabel, code)
      saveStoredPrimaNotaAccessCode(activeActivity, code)
      setUnlockedSlugs((prev) => new Set([...prev, activeActivity]))
      await refreshProtectedLocaleSummaries()
      const staffNote = activeUsesStaffCode && activeStaffLocaleHint
        ? ` Se in Personale «${activeStaffLocaleHint}» c’è un codice, quello ha priorità all’apertura.`
        : ''
      setSuccess(
        `Codice salvato per «${activeActivityLabel}»: ${saved?.access_code || code}. Condividilo con chi apre questo locale.${staffNote}`,
      )
    } catch (e) {
      setError(e?.message || 'Impossibile salvare il codice locale.')
    } finally {
      setSaveCodeBusy(false)
    }
  }

  async function handleClearLocaleAccessCode() {
    setSaveCodeBusy(true)
    setError('')
    try {
      const staffName = resolveStaffLocaleName(activeActivity, staffLocaleSummaries)
      if (staffName) {
        const staffCode = await fetchStaffLocaleAccessCode(staffName)
        const pack = await fetchStaffLocalePack(staffName, staffCode || undefined).catch(() => null)
        if (pack) {
          await upsertStaffLocalePack(staffName, pack.members || [], '', {
            sections: pack.sections || [],
            clearAccessCode: true,
          })
        }
      }
      await upsertPrimaNotaLocalePack(activeActivity, activeActivityLabel, '', { clearAccessCode: true })
      clearStoredPrimaNotaAccessCode(activeActivity)
      setLocaleAccessCode('')
      await Promise.all([refreshStaffLocaleSummaries(), refreshProtectedLocaleSummaries()])
      setSuccess(`Codice tolto da «${activeActivityLabel}». Il registro si apre senza codice.`)
    } catch (e) {
      setError(e?.message || 'Impossibile togliere il codice locale.')
    } finally {
      setSaveCodeBusy(false)
    }
  }

  useEffect(() => {
    loadSuppliers()
    loadPrimaNotaReference()
    void refreshLocaleAccessMeta()
  }, [])

  useEffect(() => {
    const stored = readStoredPrimaNotaAccessCode(activeActivity)
    setLocaleAccessCode(stored || '')
  }, [activeActivity])

  useEffect(() => {
    const onDataSynced = () => {
      void loadEntries()
      void loadSummary()
    }
    window.addEventListener('atlas-refresh-data', onDataSynced)
    return () => window.removeEventListener('atlas-refresh-data', onDataSynced)
  })

  useEffect(() => {
    const onApply = (ev) => {
      const s = ev?.detail || {}
      if (s.description) setFormDescription(String(s.description))
      if (s.amount != null) setFormAmount(String(s.amount))
      if (s.type === 'entrata' || s.type === 'uscita') setFormType(s.type)
      if (s.payment_method_hint) {
        const hit = paymentMethods.find((p) => (p.name || '').toLowerCase().includes(String(s.payment_method_hint).toLowerCase()))
        if (hit) setFormPaymentMethodId(String(hit.id))
      }
      if (s.category_hint) {
        const hit = categories.find((c) => (c.name || '').toLowerCase().includes(String(s.category_hint).toLowerCase()))
        if (hit) setFormCategoryId(String(hit.id))
      }
      if (s.account_hint) {
        const hit = accounts.find((a) => (a.name || '').toLowerCase().includes(String(s.account_hint).toLowerCase()))
        if (hit) setFormAccountId(String(hit.id))
      }
    }
    window.addEventListener('ai-apply-prima-nota', onApply)
    return () => window.removeEventListener('ai-apply-prima-nota', onApply)
  }, [paymentMethods, categories, accounts])

  useEffect(() => {
    const onAiFilter = (ev) => {
      const d = ev?.detail || {}
      if (d?.movementKind && MOVEMENT_KIND_OPTIONS.includes(String(d.movementKind))) {
        setMovementKind(String(d.movementKind))
        setSuccess('Filtro AI applicato')
      }
      if (typeof d?.search === 'string') {
        setMovementSearch(d.search)
        setMovementSearchDraft(d.search)
        setSuccess('Filtro AI applicato')
      }
    }
    const onAiReset = () => {
      setMovementKind('all')
      setMovementSearch('')
      setMovementSearchDraft('')
      setDashboardFilterActive(false)
      setSuccess('Filtri resettati da AI')
    }
    window.addEventListener('ai-prima-nota-filter', onAiFilter)
    window.addEventListener('ai-reset-filters', onAiReset)
    return () => {
      window.removeEventListener('ai-prima-nota-filter', onAiFilter)
      window.removeEventListener('ai-reset-filters', onAiReset)
    }
  }, [])

  async function loadPrimaNotaReference() {
    try {
      const [acc, pm, cat, cust, links] = await Promise.all([
        fetchAccounts(),
        fetchPaymentMethods(),
        fetchCategories(),
        fetchCustomers(),
        fetchPrimaNotaLinkOptions(),
      ])
      setAccounts(acc)
      setPaymentMethods(pm)
      setCategories(cat)
      setCustomers(cust)
      setLinkOptions(links || { invoices: [], deliveries: [] })
    } catch {
      // non bloccare Prima Nota
    }
  }

  function applyPrimaNotaFocusPayload(data) {
    if (!data || typeof data !== 'object') return
    if (data.activity && !operatorMode) {
      const nextAct = normalizePrimaNotaActivity(String(data.activity), locales)
      desiredActivityRef.current = String(nextAct || '').trim().toLowerCase()
      setLocaleAccessCode('')
      setActiveActivity(nextAct)
      try {
        sessionStorage.setItem('primaNotaActivity', nextAct)
      } catch {
        // ignore
      }
      setDrawerEntry(null)
      setOpeningCashInput('')
      setSuccess(`Registro «${localeLabel(nextAct, locales)}» aperto dalla fattura`)
    }
    if (data.date) {
      setSelectedDate(data.date)
      setFormEntryDate(data.date)
      setMovementPeriodFrom(defaultMovementPeriodFrom(data.date))
      setMovementPeriodTo(data.date)
    }
    if (data.supplierId) setFormSupplierId(String(data.supplierId))
    if (data.invoiceId) setFormInvoiceId(String(data.invoiceId))
    setFormType('uscita')
    if (data.description) setFormDescription(String(data.description))
    if (data.invoiceNumber) {
      const rif = String(data.invoiceNumber).trim()
      if (rif) setFormRifDocumento(`Fattura n. ${rif}`)
    }
    if (data.cashEntryId != null && data.cashEntryId !== '') {
      setHighlightEntryId(Number(data.cashEntryId))
      setFocusEntryMessage('')
      highlightScrollDoneRef.current = null
    } else {
      setHighlightEntryId(null)
    }
  }

  useEffect(() => {
    try {
      const raw = sessionStorage.getItem('primaNotaFocus')
      if (!raw) return
      const data = JSON.parse(raw)
      sessionStorage.removeItem('primaNotaFocus')
      applyPrimaNotaFocusPayload(data)
    } catch {
      sessionStorage.removeItem('primaNotaFocus')
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  // Se Prima Nota è già aperta, applica subito il registro corretto dalla fattura
  useEffect(() => {
    const onFocus = () => {
      try {
        const raw = sessionStorage.getItem('primaNotaFocus')
        if (!raw) return
        const data = JSON.parse(raw)
        sessionStorage.removeItem('primaNotaFocus')
        applyPrimaNotaFocusPayload(data)
      } catch {
        sessionStorage.removeItem('primaNotaFocus')
      }
    }
    window.addEventListener('open-prima-nota', onFocus)
    return () => window.removeEventListener('open-prima-nota', onFocus)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [operatorMode, locales])

  useEffect(() => {
    try {
      const raw = sessionStorage.getItem('primaNotaDashboardFilter')
      if (!raw) return
      const data = JSON.parse(raw)
      dashboardPreFiltersRef.current = {
        selectedDate,
        movementKind,
        movementSearch,
        movementPeriodFrom,
        movementPeriodTo,
      }
      sessionStorage.removeItem('primaNotaDashboardFilter')
      let applied = false
      if (data?.monthKey && /^\d{4}-\d{2}$/.test(data.monthKey)) {
        const firstDay = `${data.monthKey}-01`
        const ms = new Date(`${data.monthKey}-01T12:00:00`)
        const lastDay = formatLocalIsoDate(new Date(ms.getFullYear(), ms.getMonth() + 1, 0))
        setSelectedDate(firstDay)
        setMovementPeriodFrom(firstDay)
        setMovementPeriodTo(lastDay)
        applied = true
      }
      if (data?.movementKind && MOVEMENT_KIND_OPTIONS.includes(String(data.movementKind))) {
        setMovementKind(String(data.movementKind))
        applied = true
      }
      if (data?.search) {
        const q = String(data.search)
        setMovementSearch(q)
        setMovementSearchDraft(q)
        applied = true
      }
      if (data?.activity && !operatorMode) {
        const nextAct = normalizePrimaNotaActivity(String(data.activity), locales)
        setActiveActivity(nextAct)
        try {
          sessionStorage.setItem('primaNotaActivity', nextAct)
        } catch {
          // ignore
        }
        applied = true
      }
      setDashboardFilterActive(applied)
      setSuccess('Filtro dashboard applicato')
    } catch {
      sessionStorage.removeItem('primaNotaDashboardFilter')
    }
  }, [])

  function resetDashboardFilters() {
    if (!dashboardFilterActive) return
    const prev = dashboardPreFiltersRef.current
    if (prev) {
      setSelectedDate(prev.selectedDate || todayIso)
      setMovementKind(prev.movementKind || 'all')
      const q = prev.movementSearch || ''
      setMovementSearch(q)
      setMovementSearchDraft(q)
      if (prev.movementPeriodFrom) setMovementPeriodFrom(prev.movementPeriodFrom)
      if (prev.movementPeriodTo) setMovementPeriodTo(prev.movementPeriodTo)
    } else {
      setMovementKind('all')
      setMovementSearch('')
      setMovementSearchDraft('')
    }
    setDashboardFilterActive(false)
    setSuccess('Filtri dashboard rimossi')
  }

  function resolveListPeriod(periodOverride = null) {
    if (periodOverride?.from && periodOverride?.to) {
      return normalizeDateRange(periodOverride.from, periodOverride.to)
    }
    // Giorno: elenco = sola «Data giornata». Intervallo: date «Periodo elenco».
    if (summaryScope === 'day') {
      const day = isIsoDate(selectedDate) ? selectedDate : formatLocalIsoDate(new Date())
      return { from: day, to: day }
    }
    return normalizeDateRange(movementPeriodFrom, movementPeriodTo)
  }

  function applyMovementPeriodPreset(which) {
    const now = new Date()
    const today = formatLocalIsoDate(now)
    setSummaryScope('interval')
    if (which === 'today') {
      setSelectedDate(today)
      setMovementPeriodFrom(today)
      setMovementPeriodTo(today)
    } else if (which === 'month') {
      setMovementPeriodFrom(currentMonthFrom)
      setMovementPeriodTo(currentMonthTo)
    } else if (which === 'week') {
      const d = new Date(now)
      d.setDate(d.getDate() - 6)
      setMovementPeriodFrom(formatLocalIsoDate(d))
      setMovementPeriodTo(today)
    }
  }

  function alignMovementPeriodToSelectedDay() {
    // Allinea periodo e elenco alla sola giornata selezionata
    setSummaryScope('day')
    setMovementPeriodFrom(selectedDate)
    setMovementPeriodTo(selectedDate)
  }

  function expandMovementPeriodToInclude(ymd) {
    const day = String(ymd || '').slice(0, 10)
    if (!day) {
      return { from: movementPeriodFrom, to: movementPeriodTo, changed: false }
    }
    let from = movementPeriodFrom || day
    let to = movementPeriodTo || day
    let changed = false
    if (day < from) {
      from = day
      changed = true
    }
    if (day > to) {
      to = day
      changed = true
    }
    if (!movementPeriodFrom || !movementPeriodTo) changed = true
    return { from, to, changed }
  }

  function applyMovementPeriodRange(from, to) {
    const nextFrom = String(from || '').slice(0, 10)
    const nextTo = String(to || '').slice(0, 10)
    if (!nextFrom || !nextTo) return
    setSummaryScope('interval')
    if (nextFrom !== movementPeriodFrom) setMovementPeriodFrom(nextFrom)
    if (nextTo !== movementPeriodTo) setMovementPeriodTo(nextTo)
  }

  useEffect(() => {
    if (highlightEntryId == null) return
    const t = window.setTimeout(() => {
      setHighlightEntryId(null)
      highlightScrollDoneRef.current = null
      setFocusEntryMessage('')
    }, 12000)
    return () => window.clearTimeout(t)
  }, [highlightEntryId])

  useEffect(() => {
    if (loading || highlightEntryId == null) return
    const id = Number(highlightEntryId)
    if (Number.isNaN(id)) {
      setHighlightEntryId(null)
      return
    }
    const found = entries.some(e => Number(e.id) === id)
    if (!found) {
      {
        const { from, to } = resolveListPeriod()
        setFocusEntryMessage(
          summaryScope === 'day'
            ? `Movimento cassa #${id} non è nella giornata ${formatDate(selectedDate)}. Passa a Intervallo o cambia Data giornata.`
            : `Movimento cassa #${id} non è nell’elenco del periodo (dal ${formatDate(from)} al ${formatDate(to)}). Allarga il periodo o vai al giorno giusto.`,
        )
      }
      return
    }
    setFocusEntryMessage('')
    if (highlightScrollDoneRef.current === id) return
    highlightScrollDoneRef.current = id
    window.setTimeout(() => {
      const el = document.getElementById(`cash-entry-row-${id}`)
      if (el) el.scrollIntoView({ behavior: 'smooth', block: 'center' })
    }, 200)
  }, [loading, entries, highlightEntryId, movementPeriodFrom, movementPeriodTo])


  useEffect(() => {
    if (!operatorMode) return
    if (!isIsoDate(selectedDate)) return
    // Stesso comportamento del gestionale: Data giornata → ambito Giorno, periodo = quel giorno.
    // L'intervallo si attiva solo se l'operatore tocca Periodo / Oggi / 7gg / Mese.
    if (summaryScope !== 'day') return
    setMovementPeriodFrom(selectedDate)
    setMovementPeriodTo(selectedDate)
  }, [operatorMode, selectedDate, summaryScope])

  useEffect(() => {
    loadSummary()
  }, [selectedDate, activeActivity, unlockedSlugs, localeAccessCode, localeAccessMetaReady, protectedSlugs, summaryScope, movementPeriodFrom, movementPeriodTo])

  useEffect(() => {
    setLetturaDay(selectedDate)
  }, [selectedDate, activeActivity])

  useEffect(() => {
    const dayChanged = letturaDaySeenRef.current !== letturaDay
    letturaDaySeenRef.current = letturaDay
    if (dayChanged) letturaDirtyRef.current = false
    const gen = ++letturaFetchGen.current
    let cancelled = false
    async function loadLettura() {
      const day = isIsoDate(letturaDay) ? letturaDay : selectedDate
      const stillCurrent = () => !cancelled && gen === letturaFetchGen.current && !letturaDirtyRef.current
      if (!canQueryCashData() || !activeActivity || !day) {
        if (!stillCurrent()) return
        setLetturaContanti('')
        setLetturaPos('')
        setLetturaNc('')
        setLetturaFatture('')
        return
      }
      try {
        const data = await fetchPaperClosings({
          activity: activeActivity,
          dateFrom: day,
          dateTo: day,
          accessCode: resolveActiveAccessCode(),
        })
        if (!stillCurrent()) return
        const row = Array.isArray(data?.rows) ? data.rows.find((r) => r.day === day) : null
        setLetturaContanti(row?.contanti != null ? String(row.contanti) : '')
        setLetturaPos(row?.pos != null ? String(row.pos) : '')
        setLetturaNc(row?.nc != null ? String(row.nc) : '')
        setLetturaFatture(row?.fatture != null ? String(row.fatture) : '')
      } catch {
        if (stillCurrent()) {
          setLetturaContanti('')
          setLetturaPos('')
          setLetturaNc('')
          setLetturaFatture('')
        }
      }
    }
    loadLettura()
    return () => {
      cancelled = true
    }
  }, [letturaDay, selectedDate, activeActivity, unlockedSlugs, localeAccessCode, localeAccessMetaReady, protectedSlugs])

  useEffect(() => {
    let cancelled = false
    async function ensureSelectedDayEntries() {
      if (!canQueryCashData()) return
      const from = movementPeriodFrom
      const to = movementPeriodTo
      if (from && to && from <= selectedDate && selectedDate <= to) return
      try {
        const dayEntries = await fetchEntries({
          date_from: selectedDate,
          date_to: selectedDate,
          activity: activeActivity,
          access_code: resolveActiveAccessCode(),
        })
        if (cancelled || !Array.isArray(dayEntries)) return
        setEntries((prev) => {
          const byId = new Map((prev || []).map((e) => [e.id, e]))
          for (const e of dayEntries) byId.set(e.id, e)
          return Array.from(byId.values()).sort((a, b) => {
            const da = String(a.entry_date || '')
            const db = String(b.entry_date || '')
            return da.localeCompare(db) || Number(a.id) - Number(b.id)
          })
        })
      } catch {
        // ignore: il riepilogo usa comunque i totali dal server
      }
    }
    ensureSelectedDayEntries()
    return () => {
      cancelled = true
    }
  }, [selectedDate, activeActivity, movementPeriodFrom, movementPeriodTo, localeAccessMetaReady, unlockedSlugs, localeAccessCode, protectedSlugs])

  useEffect(() => {
    loadEntries()
  }, [movementPeriodFrom, movementPeriodTo, selectedDate, summaryScope, activeActivity, unlockedSlugs, localeAccessCode, localeAccessMetaReady, protectedSlugs])

  function selectActivity(activityId) {
    if (operatorMode) return
    const next = normalizePrimaNotaActivity(activityId, locales)
    desiredActivityRef.current = String(next || '').trim().toLowerCase()
    if (next === activeActivity) return
    setLocaleAccessCode('')
    setError('')
    setActiveActivity(next)
    try {
      sessionStorage.setItem('primaNotaActivity', next)
    } catch {
      // ignore
    }
    handleCancelEdit()
    setDrawerEntry(null)
    setHighlightEntryId(null)
    setOpeningCashInput('')
  }

  async function loadSuppliers() {
    try {
      const data = await fetchSuppliers()
      setSuppliers(Array.isArray(data) ? data : [])
    } catch {
      // noop
    }
  }

  function backupRowsForPeriod(activity, from, to) {
    const latest = getLatestPrimaNotaBackup(operatorMode ? operatorPrimaNotaBackupScope : '')
    const rows = latest?.payload?.entries
    if (!Array.isArray(rows) || !rows.length) return []
    const act = String(activity || '').trim().toLowerCase()
    const backupAct = String(latest.payload.activity || act).trim().toLowerCase()
    if (act && backupAct && backupAct !== act && !(act === 'via_abba' && backupAct === 'mediazione')) return []
    return rows.filter((row) => {
      const day = String(row?.entry_date || '').slice(0, 10)
      if (!day) return false
      if (from && day < from) return false
      if (to && day > to) return false
      return true
    })
  }

  async function readLocalMovementRows(activity, from, to) {
    let cached = []
    try {
      cached = await collectCachedCashEntries({ activity, dateFrom: from, dateTo: to })
    } catch {
      cached = []
    }
    const backup = backupRowsForPeriod(activity, from, to)
    if (!backup.length) return Array.isArray(cached) ? cached : []
    const seen = new Set((cached || []).map((row) => movementBackupKey(row)))
    const extra = backup.filter((row) => !seen.has(movementBackupKey(row)))
    return [...(cached || []), ...extra].sort((a, b) => {
      const da = String(a.entry_date || '')
      const db = String(b.entry_date || '')
      return da.localeCompare(db) || Number(a.id || 0) - Number(b.id || 0)
    })
  }

  async function loadEntries(periodOverride = null) {
    const seq = ++entriesLoadSeq.current
    if (!localeAccessMetaReady) {
      setLoading(true)
      return
    }
    if (!hasActiveLocaleAccess()) {
      if (seq !== entriesLoadSeq.current) return
      setEntries([])
      setLoading(false)
      return
    }
    const { from, to } = resolveListPeriod(periodOverride)
    try {
      setLoading(true)
      setError('')
      const activity = activeActivity
      const data = await fetchEntries({
        date_from: from || undefined,
        date_to: to || undefined,
        activity,
        access_code: resolveActiveAccessCode(),
      })
      if (seq !== entriesLoadSeq.current) return
      if (String(desiredActivityRef.current || '') !== String(activity || '').trim().toLowerCase()) return
      setEntries(Array.isArray(data) ? data : [])
      setError('')
    } catch (e) {
      if (seq !== entriesLoadSeq.current) return
      if (String(desiredActivityRef.current || '') !== String(activeActivity || '').trim().toLowerCase()) return
      const offline = !isOnline() || /offline|failed to fetch|networkerror|api non raggiungibile/i.test(String(e?.message || ''))
      if (offline) {
        const localRows = await readLocalMovementRows(activeActivity, from, to)
        if (seq !== entriesLoadSeq.current) return
        if (localRows.length) {
          setEntries(localRows)
          setError('')
          setSuccess('Connessione assente: movimenti letti da questo dispositivo.')
          return
        }
        setError('Connessione assente: su questo dispositivo non ci sono movimenti salvati per questo giorno.')
        return
      }
      setError(e?.message?.includes('Codice') ? 'Codice locale non valido o mancante.' : 'Errore nel caricamento dei movimenti')
    } finally {
      if (seq === entriesLoadSeq.current) setLoading(false)
    }
  }

  async function loadSummary() {
    if (!canQueryCashData()) {
      setSummary(null)
      return
    }
    try {
      if (summaryScope === 'interval') {
        const { from, to } = normalizeDateRange(movementPeriodFrom, movementPeriodTo)
        if (!from || !to) {
          setSummary(null)
          return
        }
        const data = await fetchRangeSummary(from, to, activeActivity, resolveActiveAccessCode())
        setSummary(data)
      } else {
        const data = await fetchDailySummary(selectedDate, activeActivity, resolveActiveAccessCode())
        setSummary(data)
      }
    } catch {
      setSummary(null)
    }
  }

  async function refreshRiepilogo() {
    setError('')
    setSuccess('')
    try {
      setRefreshingRiepilogo(true)
      await loadEntries()
      await loadSummary()
      setSuccess('Riepilogo aggiornato')
    } catch {
      setError('Errore nell\'aggiornamento del riepilogo')
    } finally {
      setRefreshingRiepilogo(false)
    }
  }

  async function handleSaveLetturaOperatore() {
    const day = isIsoDate(letturaDay) ? letturaDay : selectedDate
    if (!isIsoDate(day)) {
      setError('Scegli il giorno della lettura operatore.')
      return
    }
    const cash = String(letturaContanti || '').trim().replace(',', '.')
    const cardRaw = String(letturaPos || '').trim().replace(',', '.')
    const ncRaw = String(letturaNc || '').trim().replace(',', '.')
    const fattureRaw = String(letturaFatture || '').trim().replace(',', '.')
    if (!cash && !cardRaw && !ncRaw && !fattureRaw) {
      setError('Inserisci contanti, pagato elettronico o preventivi dalla lettura operatore.')
      return
    }
    const pos = cardRaw ? Number(cardRaw) : null
    const nc = ncRaw ? Number(ncRaw) : null
    if ((pos != null && Number.isNaN(pos)) || (nc != null && Number.isNaN(nc))) {
      setError('Importo non valido nella lettura operatore.')
      return
    }
    setError('')
    setSuccess('')
    try {
      setLetturaBusy(true)
      letturaFetchGen.current += 1
      letturaDirtyRef.current = false
      await upsertPaperClosing({
        activity: activeActivity,
        day,
        contanti: cash || null,
        pos,
        nc,
        fatture: fattureRaw || null,
        accessCode: resolveActiveAccessCode(),
      })
      if (day !== selectedDate) {
        setSelectedDate(day)
      } else {
        await loadEntries()
        await loadSummary()
      }
      const parts = []
      if (cash) parts.push(`contanti ${formatAmount(Number(cash))}`)
      if (pos != null) parts.push(`elettronico ${formatAmount(pos)}`)
      if (nc != null) parts.push(`preventivi ${formatAmount(nc)}`)
      if (fattureRaw) parts.push(`fatture emesse ${formatAmount(Number(fattureRaw))}`)
      setSuccess(
        `Lettura operatore salvata · ${formatDate(day)} · ${parts.join(' · ')}. Contanti, elettronico e preventivi restano come scritti.`,
      )
    } catch (err) {
      letturaDirtyRef.current = true
      setError(err?.message || 'Salvataggio lettura operatore non riuscito')
    } finally {
      setLetturaBusy(false)
    }
  }

  function handleAzzeraCassaIniziale() {
    setOpeningCashInput('')
    setSuccess('Cassa iniziale ripristinata (automatica)')
  }

  async function handleEliminaGiornata() {
    if (!window.confirm(`Eliminare tutti i movimenti di ${activeActivityLabel} del ${formatDate(selectedDate)}? Il riepilogo tornerà a zero.`)) return
    try {
      setDeletingDay(true)
      setError('')
      await deleteEntriesForDay(selectedDate, activeActivity, resolveActiveAccessCode())
      handleCancelEdit()
      setOpeningCashInput('')
      await loadEntries()
      await loadSummary()
      setSuccess('Movimenti del giorno eliminati')
    } catch {
      setError('Errore nell\'eliminazione dei movimenti del giorno')
    } finally {
      setDeletingDay(false)
    }
  }

  async function handleEliminaIntervallo() {
    if (!resetRangeFrom || !resetRangeTo) {
      setError('Seleziona data inizio e data fine dell\'intervallo')
      return
    }
    if (resetRangeFrom > resetRangeTo) {
      setError('La data inizio non puo essere successiva alla data fine')
      return
    }
    if (!window.confirm(`Eliminare tutti i movimenti di ${activeActivityLabel} dal ${formatDate(resetRangeFrom)} al ${formatDate(resetRangeTo)}?`)) return
    try {
      setDeletingRange(true)
      setError('')
      await deleteEntriesForRange(resetRangeFrom, resetRangeTo, activeActivity, resolveActiveAccessCode())
      handleCancelEdit()
      setOpeningCashInput('')
      await loadEntries()
      await loadSummary()
      setSuccess('Movimenti dell\'intervallo eliminati')
    } catch {
      setError('Errore nell\'eliminazione dei movimenti dell\'intervallo')
    } finally {
      setDeletingRange(false)
    }
  }

  async function handleSubmit(e) {
    e.preventDefault()
    setError('')
    setSuccess('')

    const coverCount = copertiForm ? Math.round(Number(formAmount)) : 0
    if (copertiForm) {
      if (!Number.isFinite(coverCount) || coverCount < 1) {
        setError('Inserisci il numero di coperti')
        return
      }
    } else if (!formAmount || Number(formAmount) <= 0) {
      setError('Inserisci un importo valido')
      return
    }

    const descTrimmed = formDescription.trim()
    if (!descTrimmed) {
      setError('La descrizione operazione è obbligatoria')
      document.getElementById('prima-nota-description')?.focus()
      return
    }

    if (isRegisterClosed()) {
      setError(REGISTRO_CHIUSO_SAVE_MSG)
      return
    }

    try {
      setSaving(true)
      const entryDate = formEntryDate || selectedDate
      const payload = {
        entry_date: entryDate.includes('T') ? entryDate : `${entryDate}T12:00:00`,
        type: copertiForm || extraCassaEntrataOnly ? 'entrata' : cassaUscitaOnly ? 'uscita' : formType,
        amount: copertiForm ? coverCount : Number(formAmount),
        description: descTrimmed,
        note: null,
        conto:
          formFlowTag === 'non_fiscale'
            ? CONTO_NON_FISCALE
            : formFlowTag === 'pos'
              ? CONTO_POS
              : formFlowTag === 'fatture_emesse'
                ? CONTO_FATTURE_EMESSE
              : formFlowTag === 'contanti'
                ? CONTO_CONTANTI
              : formFlowTag === 'refill'
                ? CONTO_REFILL
                : formFlowTag === 'stacker_svuotamento'
                  ? CONTO_STACKER_SVUOTAMENTO
                  : formFlowTag === 'coperti'
                    ? CONTO_COPERTI
                  : formFlowTag === 'versamento_banca'
                    ? CONTO_VERSAMENTO_BANCA
                    : formFlowTag === 'movimento_cassetto'
                      ? CONTO_MOVIMENTO_CASSETTO
                    : (formConto.trim() || null),
        riferimento_documento: formRifDocumento.trim() || null,
        supplier_id: formSupplierId ? Number(formSupplierId) : null,
        invoice_id: formInvoiceId ? Number(formInvoiceId) : null,
        delivery_id: formDeliveryId ? Number(formDeliveryId) : null,
        customer_id: formCustomerId ? Number(formCustomerId) : null,
        account_id: formAccountId ? Number(formAccountId) : null,
        payment_method_id: formPaymentMethodId ? Number(formPaymentMethodId) : null,
        category_id: formCategoryId ? Number(formCategoryId) : null,
        activity: activeActivity,
      }

      if (editingId) {
        await updateEntry(editingId, payload, resolveActiveAccessCode())
        setSuccess('Movimento aggiornato')
      } else {
        await createEntry(payload, resolveActiveAccessCode())
        setSuccess('Movimento registrato')
      }

      setFormAmount('')
      setFormDescription('')
      setFormNote('')
      setFormConto('')
      setFormFlowTag('fiscale')
      setFormRifDocumento('')
      setFormSupplierId('')
      setFormInvoiceId('')
      setFormDeliveryId('')
      setFormCustomerId('')
      setFormAccountId('')
      setFormPaymentMethodId('')
      setFormCategoryId('')
      // Mantieni la data scelta (es. agosto) per registrare più movimenti storici di fila
      const entryYmd = String(entryDate).slice(0, 10)
      setFormEntryDate(entryYmd)
      setSelectedDate(entryYmd)
      setFormType('entrata')
      setEditingId(null)
      const period = expandMovementPeriodToInclude(entryYmd)
      applyMovementPeriodRange(period.from, period.to)
      await invalidateCachePrefix('/cash/entries')
      await loadEntries({ from: period.from, to: period.to })
      await loadSummary()
    } catch (err) {
      setError(
        movementMutationError(
          err,
          editingId ? 'Errore nella modifica del movimento' : 'Errore nel salvataggio del movimento',
        ),
      )
    } finally {
      setSaving(false)
    }
  }

  function handleEdit(entry) {
    setDrawerEntry(null)
    setEditingId(entry.id)
    setFormType(entry.type || 'entrata')
    setFormAmount(String(entry.amount ?? ''))
    setFormDescription(entry.description || '')
    setFormNote(entry.note || '')
    setFormConto(entry.conto || '')
    setFormFlowTag(flowTagFromConto(entry.conto))
    if (entry.conto === CONTO_FATTURE_EMESSE || entry.conto === CONTO_CONTANTI) setFormType('entrata')
    if (entry.conto === CONTO_POS && String(entry.activity || activeActivity || '').trim().toLowerCase() !== 'pg') {
      setFormType('entrata')
    }
    if (isCassaUscitaForcedConto(entry.conto)) setFormType('uscita')
    setFormRifDocumento(entry.riferimento_documento || '')
    setFormSupplierId(entry.supplier_id ? String(entry.supplier_id) : '')
    setFormInvoiceId(entry.invoice_id ? String(entry.invoice_id) : '')
    setFormDeliveryId(entry.delivery_id ? String(entry.delivery_id) : '')
    setFormCustomerId(entry.customer_id ? String(entry.customer_id) : '')
    setFormAccountId(entry.account_id ? String(entry.account_id) : '')
    setFormPaymentMethodId(entry.payment_method_id ? String(entry.payment_method_id) : '')
    setFormCategoryId(entry.category_id ? String(entry.category_id) : '')
    const editYmd = entry.entry_date ? entry.entry_date.slice(0, 10) : selectedDate
    setFormEntryDate(editYmd)
    if (editYmd) setSelectedDate(editYmd)
    setError('')
    setSuccess('')
  }

  function handleCancelEdit() {
    setEditingId(null)
    setFormType('entrata')
    setFormAmount('')
    setFormDescription('')
    setFormNote('')
    setFormConto('')
    setFormFlowTag('fiscale')
    setFormRifDocumento('')
    setFormSupplierId('')
    setFormInvoiceId('')
    setFormDeliveryId('')
    setFormCustomerId('')
    setFormAccountId('')
    setFormPaymentMethodId('')
    setFormCategoryId('')
    // Non resettare la data a oggi: resta quella della giornata selezionata
    setFormEntryDate(selectedDate)
    setError('')
  }

  async function handleDelete(entry) {
    if (!window.confirm('Eliminare questo movimento?')) return
    if (isRegisterClosed()) {
      setError(REGISTRO_CHIUSO_SAVE_MSG)
      return
    }
    try {
      await deleteEntry(entry.id, resolveActiveAccessCode())
      setDrawerEntry((prev) => (prev && prev.id === entry.id ? null : prev))
      if (editingId === entry.id) handleCancelEdit()
      setSuccess('Movimento eliminato')
      await loadEntries()
      await loadSummary()
    } catch (err) {
      setError(movementMutationError(err, 'Errore nell\'eliminazione del movimento'))
    }
  }

  function handleDownloadReport(e) {
    e.preventDefault()
    const url = getExportUrl(exportDateFrom || undefined, exportDateTo || undefined, activeActivity, resolveActiveAccessCode())
    window.open(url, '_blank')
  }

  function normalizedMovementPeriod() {
    let from = movementPeriodFrom
    let to = movementPeriodTo
    if (from && to && from > to) {
      const swap = from
      from = to
      to = swap
    }
    return { from, to }
  }

  function bumpBackupMeta() {
    setBackupMeta(getLatestPrimaNotaBackup(operatorPrimaNotaBackupScope)?.savedAt ?? null)
  }

  function serializeEntryForBackup(entry) {
    return {
      entry_date: entry.entry_date,
      type: entry.type,
      amount: Number(entry.amount),
      description: entry.description || '',
      note: entry.note || null,
      conto: entry.conto || null,
      riferimento_documento: entry.riferimento_documento || null,
      supplier_id: entry.supplier_id ?? null,
      invoice_id: entry.invoice_id ?? null,
      delivery_id: entry.delivery_id ?? null,
      customer_id: entry.customer_id ?? null,
      account_id: entry.account_id ?? null,
      payment_method_id: entry.payment_method_id ?? null,
      category_id: entry.category_id ?? null,
      activity: entry.activity || activeActivity,
    }
  }

  async function handleBackupMovements() {
    setBackupBusy(true)
    setError('')
    try {
      const { from, to } = normalizedMovementPeriod()
      let list = Array.isArray(entries) ? entries : []
      if (!list.length) {
        list = await fetchEntries({
          date_from: from || undefined,
          date_to: to || undefined,
          activity: activeActivity,
          access_code: resolveActiveAccessCode(),
        })
        list = Array.isArray(list) ? list : []
      }
      if (!list.length) {
        setError(
          `Nessun movimento nel periodo ${from ? formatDate(from) : '—'} → ${to ? formatDate(to) : '—'}. Carica l'elenco prima del backup.`,
        )
        return
      }
      savePrimaNotaBackup(
        {
          activity: activeActivity,
          activityLabel: activeActivityLabel,
          periodFrom: from || null,
          periodTo: to || null,
          openingCashInput,
          entries: list.map(serializeEntryForBackup),
        },
        operatorPrimaNotaBackupScope,
      )
      bumpBackupMeta()
      setSuccess(
        `Backup movimenti creato (${list.length} voci, ${activeActivityLabel}, solo su questo browser).`,
      )
    } catch (err) {
      setError(err?.message || 'Backup movimenti non riuscito')
    } finally {
      setBackupBusy(false)
    }
  }

  async function handleRestoreMovementsBackup() {
    const latest = getLatestPrimaNotaBackup(operatorPrimaNotaBackupScope)
    const rows = latest?.payload?.entries
    if (!rows?.length) {
      setError('Nessun backup movimenti da ripristinare.')
      return
    }
    const when = formatPrimaNotaBackupLabel(latest.savedAt) || 'backup'
    const from = latest.payload.periodFrom || movementPeriodFrom
    const to = latest.payload.periodTo || movementPeriodTo
    const label = latest.payload.activityLabel || activeActivityLabel
    if (
      !window.confirm(
        `Ripristinare ${rows.length} movimenti dal backup del ${when}?\n\nLocale backup: ${label}\nPeriodo: ${formatDate(from)} → ${formatDate(to)}.\nVengono ricreati solo i movimenti mancanti (duplicati saltati).`,
      )
    ) {
      return
    }
    setBackupBusy(true)
    setError('')
    try {
      const activity = latest.payload.activity || activeActivity
      const existing = await fetchEntries({
        date_from: from || undefined,
        date_to: to || undefined,
        activity,
        access_code: resolveActiveAccessCode(),
      })
      const existingList = Array.isArray(existing) ? existing : []
      const existingKeys = new Set(existingList.map((e) => movementBackupKey(e)))
      let created = 0
      let skipped = 0
      for (const row of rows) {
        const key = movementBackupKey(row)
        if (existingKeys.has(key)) {
          skipped += 1
          continue
        }
        const entryDate = String(row.entry_date || '').slice(0, 10)
        if (!entryDate) {
          skipped += 1
          continue
        }
        await createEntry({
          entry_date: row.entry_date?.includes('T') ? row.entry_date : `${entryDate}T12:00:00`,
          type: row.type,
          amount: Number(row.amount),
          description: String(row.description || '').trim() || 'Movimento ripristinato',
          note: row.note,
          conto: row.conto,
          riferimento_documento: row.riferimento_documento,
          supplier_id: row.supplier_id,
          invoice_id: row.invoice_id,
          delivery_id: row.delivery_id,
          customer_id: row.customer_id,
          account_id: row.account_id,
          payment_method_id: row.payment_method_id,
          category_id: row.category_id,
          activity,
        }, resolveActiveAccessCode())
        created += 1
        existingKeys.add(key)
      }
      if (latest.payload.openingCashInput != null && latest.payload.openingCashInput !== '') {
        setOpeningCashInput(String(latest.payload.openingCashInput))
      }
      await loadEntries()
      await loadSummary()
      bumpBackupMeta()
      setSuccess(
        created > 0
          ? `Ripristinati ${created} movimenti${skipped ? ` (${skipped} già presenti)` : ''}.`
          : `Nessun nuovo movimento: tutti già presenti (${skipped} saltati).`,
      )
    } catch (err) {
      setError(err?.message || 'Ripristino backup movimenti non riuscito')
      await loadEntries()
      await loadSummary()
    } finally {
      setBackupBusy(false)
    }
  }

  function buildMovementsPdfBlob() {
    return generatePrimaNotaMovementsPdf({
      activityLabel: activeActivityLabel,
      periodLabel: movementsSectionHeading.replace(/^Movimenti /, ''),
      rows: filteredMovementRows,
      totals: movementPeriodTotals,
      fiscaleEntLabel,
      fiscaleUscLabel,
      coversMode: gazzaStation,
    })
  }

  function handlePrintMovementsPdf() {
    if (!filteredMovementRows.length) {
      setError('Nessun movimento da stampare nel periodo/filtri correnti.')
      return
    }
    setPdfBusy(true)
    setError('')
    try {
      const blob = buildMovementsPdfBlob()
      const { from, to } = normalizedMovementPeriod()
      const safeLocale = String(activeActivity || 'locale').replace(/[^\w.-]+/g, '_')
      const range = from && to ? `${from}_${to}` : selectedDate
      downloadPrimaNotaMovementsPdf(blob, `prima-nota-movimenti-${safeLocale}-${range}.pdf`)
      setSuccess('PDF movimenti generato')
    } catch (err) {
      setError(err?.message || 'Errore nella generazione del PDF')
    } finally {
      setPdfBusy(false)
    }
  }

  function handleExportMovementsExcel() {
    if (!filteredMovementRows.length) {
      setError('Nessun movimento da esportare nel periodo/filtri correnti.')
      return
    }
    setExcelBusy(true)
    setError('')
    try {
      const { from, to } = normalizedMovementPeriod()
      const safeLocale = String(activeActivity || 'locale').replace(/[^\w.-]+/g, '_')
      const range = from && to ? `${from}_${to}` : selectedDate
      const periodLabel = movementsSectionHeading.replace(/^Movimenti /, '')
      downloadVneTableExcel({
        title: `prima-nota-movimenti-${safeLocale}-${range}`,
        sheetName: 'Movimenti',
        columns: movementColumns,
        rows: filteredMovementRows,
        cellValue: primaNotaMovementCellValue,
        totalsLabel: primaNotaMovementTotalsLabel,
        totals: movementPeriodTotals,
      })
      setSuccess(`Excel movimenti generato · ${activeActivityLabel} · ${periodLabel}`)
    } catch (err) {
      setError(err?.message || 'Errore nella generazione del file Excel')
    } finally {
      setExcelBusy(false)
    }
  }

  function formatDate(value) {
    if (!value) return ''
    const d = new Date(value)
    if (Number.isNaN(d.getTime())) return String(value)
    return d.toLocaleDateString('it-IT')
  }

  const movementsSectionHeading = useMemo(() => {
    let from = movementPeriodFrom
    let to = movementPeriodTo
    if (from && to && from > to) {
      const s = from
      from = to
      to = s
    }
    if (!from && !to) return `Movimenti del ${formatDate(selectedDate)}`
    if (from === to) return `Movimenti del ${formatDate(from)}`
    return `Movimenti dal ${formatDate(from)} al ${formatDate(to)}`
  }, [movementPeriodFrom, movementPeriodTo, selectedDate])

  function formatTime(value) {
    if (!value) return ''
    const d = new Date(value)
    if (Number.isNaN(d.getTime())) return ''
    return d.toLocaleTimeString('it-IT', { hour: '2-digit', minute: '2-digit' })
  }

  function formatAmount(value) {
    if (value == null) return ''
    return Number(value).toLocaleString('it-IT', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
  }

  function isNonFiscale(entry) {
    return entry?.conto === CONTO_NON_FISCALE
  }

  function isPos(entry) {
    return entry?.conto === CONTO_POS
  }

  function isFattureEmesse(entry) {
    return entry?.conto === CONTO_FATTURE_EMESSE
  }

  function isContanti(entry) {
    return entry?.conto === CONTO_CONTANTI
  }

  function isRefill(entry) {
    return entry?.conto === CONTO_REFILL
  }

  function isStackerSvuotamento(entry) {
    return entry?.conto === CONTO_STACKER_SVUOTAMENTO
  }

  function isCoperti(entry) {
    return entry?.conto === CONTO_COPERTI
  }

  function isVersamentoBanca(entry) {
    return entry?.conto === CONTO_VERSAMENTO_BANCA
  }

  function isMovimentoCassetto(entry) {
    return entry?.conto === CONTO_MOVIMENTO_CASSETTO
  }

  function isExtraCassa(entry) {
    return isExtraCassaConto(entry?.conto)
  }

  function cashDeltaFromRaw(entry) {
    if (isExtraCassaConto(entry?.conto)) return 0
    const amount = Number(entry?.amount || 0)
    if (isCassaUscitaForcedConto(entry?.conto)) return -Math.abs(amount)
    return entry?.type === 'entrata' ? amount : -amount
  }

  function buildLedgerFields(entry) {
    const amount = Number(entry.amount || 0)
    const nonFiscaleTag = entry.conto === CONTO_NON_FISCALE
    const posTag = entry.conto === CONTO_POS
    const fattureTag = entry.conto === CONTO_FATTURE_EMESSE
    const contantiTag = entry.conto === CONTO_CONTANTI
    const refillTag = entry.conto === CONTO_REFILL
    const stackerTag = entry.conto === CONTO_STACKER_SVUOTAMENTO
    const copertiTag = entry.conto === CONTO_COPERTI
    const versamentoTag = entry.conto === CONTO_VERSAMENTO_BANCA
    const cassettoTag = entry.conto === CONTO_MOVIMENTO_CASSETTO
    const extraCassaTag = posTag || refillTag || fattureTag || copertiTag
    const uscitaForced = stackerTag || versamentoTag || cassettoTag
    const isEntrata = !uscitaForced && entry.type === 'entrata'
    const isUscita = uscitaForced || entry.type === 'uscita'
    const entrata = !extraCassaTag && isEntrata ? amount : 0
    const uscita = !extraCassaTag && isUscita && !isEntrata ? amount : 0
    const nonFiscaleEntrata = nonFiscaleTag && isEntrata ? amount : 0
    const nonFiscaleUscita = nonFiscaleTag && !isEntrata ? amount : 0
    const nonFiscale = nonFiscaleEntrata - nonFiscaleUscita
    const pos = posTag ? (isEntrata ? amount : -amount) : 0
    const fattureEmesse = fattureTag && isEntrata ? amount : 0
    const contanti = contantiTag && isEntrata ? amount : 0
    const refill = refillTag ? (isEntrata ? amount : -amount) : 0
    const stackerSvuotamento = stackerTag ? Math.abs(amount) : 0
    const coperti = copertiTag ? Math.round(Math.abs(amount)) : 0
    const versamentoBanca = versamentoTag ? Math.abs(amount) : 0
    const movimentoCassetto = cassettoTag ? Math.abs(amount) : 0
    const fiscaleEntrata = !nonFiscaleTag && !extraCassaTag && !uscitaForced ? entrata : 0
    const fiscaleUscita = !nonFiscaleTag && !extraCassaTag && !uscitaForced ? uscita : 0
    const totaleMovimento = fiscaleEntrata - fiscaleUscita
    const affectsSaldo = !extraCassaTag
    const cashDelta = affectsSaldo ? entrata - uscita : 0
    const incasso = totaleMovimento + nonFiscale + pos + refill
    return {
      entrata,
      uscita,
      nonFiscale,
      nonFiscaleEntrata,
      nonFiscaleUscita,
      pos,
      fattureEmesse,
      contanti,
      refill,
      stackerSvuotamento,
      coperti,
      versamentoBanca,
      movimentoCassetto,
      fiscaleEntrata,
      fiscaleUscita,
      totaleMovimento,
      affectsSaldo,
      cashDelta,
      incasso,
    }
  }

  function mapEntriesWithLedger(entryList, openingDefault, openingInputOverride) {
    const openingField = openingInputOverride !== undefined ? openingInputOverride : openingCashInput
    const cassaIniziale = openingField === '' ? openingDefault : Number(openingField || 0)
    let running = cassaIniziale
    const rows = entryList.map((entry) => {
      const ledger = buildLedgerFields(entry)
      if (ledger.affectsSaldo) running += ledger.cashDelta
      return {
        ...entry,
        ...ledger,
        registroLabel: localeLabel(entry.activity || activeActivity, locales),
        cassaMattina: cassaIniziale,
        cassaSera: running,
      }
    })
    return { rows, cassaIniziale, cassaFinale: running }
  }

  const rowsWithLedger = React.useMemo(() => {
    if (!entries || entries.length === 0) return { rows: [], cassaIniziale: 0, cassaFinale: 0 }

    const firstCash = entries.find((e) => !isExtraCassa(e))
    const defaultOpening = firstCash
      ? Number(firstCash.saldo_progressivo) - cashDeltaFromRaw(firstCash)
      : Number(entries[0].saldo_progressivo || 0)
    return mapEntriesWithLedger(entries, defaultOpening)
  }, [entries, openingCashInput, activeActivity, locales])

  const entriesForSummary = useMemo(() => {
    if (!entries?.length) return []
    if (summaryScope === 'day') {
      return entries.filter((e) => (e.entry_date ? String(e.entry_date).slice(0, 10) : '') === selectedDate)
    }
    const { from, to } = normalizeDateRange(movementPeriodFrom, movementPeriodTo)
    if (!from || !to) return []
    return entries.filter((e) => {
      const d = e.entry_date ? String(e.entry_date).slice(0, 10) : ''
      return d >= from && d <= to
    })
  }, [entries, summaryScope, selectedDate, movementPeriodFrom, movementPeriodTo])

  const rowsWithLedgerSummary = React.useMemo(() => {
    if (!entriesForSummary || entriesForSummary.length === 0) {
      return { rows: [], cassaIniziale: 0, cassaFinale: 0 }
    }

    const firstCash = entriesForSummary.find((e) => !isExtraCassa(e))
    const defaultOpening = firstCash
      ? Number(firstCash.saldo_progressivo) - cashDeltaFromRaw(firstCash)
      : Number(entriesForSummary[0].saldo_progressivo || 0)
    return mapEntriesWithLedger(entriesForSummary, defaultOpening, summaryScope === 'day' ? undefined : '')
  }, [entriesForSummary, openingCashInput, summaryScope, activeActivity, locales])

  const filteredMovementRows = useMemo(() => {
    const { from, to } = resolveListPeriod()
    const q = movementSearch.trim().toLowerCase()
    return rowsWithLedger.rows.filter((entry) => {
      const d = entry.entry_date ? String(entry.entry_date).slice(0, 10) : ''
      if (from && to && d && (d < from || d > to)) return false
      if (movementKind === 'entrata' && !(Number(entry.entrata) > 0)) return false
      if (movementKind === 'uscita' && !(Number(entry.uscita) > 0)) return false
      if (movementKind === 'fiscale' && (isNonFiscale(entry) || isExtraCassa(entry) || isCassaUscitaForcedConto(entry.conto))) return false
      if (movementKind === 'nf' && !isNonFiscale(entry)) return false
      if (movementKind === 'nf_ent' && (!isNonFiscale(entry) || entry.type !== 'entrata')) return false
      if (movementKind === 'nf_usc' && (!isNonFiscale(entry) || entry.type !== 'uscita')) return false
      if (movementKind === 'pos' && (!isPos(entry) || entry.type !== 'entrata')) return false
      if (movementKind === 'fatture_emesse' && (!isFattureEmesse(entry) || entry.type !== 'entrata')) return false
      if (movementKind === 'contanti' && (!isContanti(entry) || entry.type !== 'entrata')) return false
      if (movementKind === 'refill' && !isRefill(entry)) return false
      if (movementKind === 'stacker_svuotamento' && !isStackerSvuotamento(entry)) return false
      if (movementKind === 'coperti' && !isCoperti(entry)) return false
      if (movementKind === 'versamento_banca' && !isVersamentoBanca(entry)) return false
      if (movementKind === 'movimento_cassetto' && !isMovimentoCassetto(entry)) return false
      return primaNotaMovementMatchesSearch(entry, q)
    })
  }, [rowsWithLedger.rows, movementSearch, movementKind, movementPeriodFrom, movementPeriodTo, selectedDate, summaryScope])

  function sumMovementRows(rows) {
    return (rows || []).reduce(
      (acc, entry) => ({
        entrata: acc.entrata + Number(entry.entrata || 0),
        uscita: acc.uscita + Number(entry.uscita || 0),
        fiscaleEntrata: acc.fiscaleEntrata + Number(entry.fiscaleEntrata || 0),
        fiscaleUscita: acc.fiscaleUscita + Number(entry.fiscaleUscita || 0),
        fiscale: acc.fiscale + Number(entry.totaleMovimento || 0),
        nonFiscale: acc.nonFiscale + Number(entry.nonFiscale || 0),
        nonFiscaleEntrata: acc.nonFiscaleEntrata + Number(entry.nonFiscaleEntrata || 0),
        nonFiscaleUscita: acc.nonFiscaleUscita + Number(entry.nonFiscaleUscita || 0),
        pos: acc.pos + Number(entry.pos || 0),
        fattureEmesse: acc.fattureEmesse + Number(entry.fattureEmesse || 0),
        contanti: acc.contanti + Number(entry.contanti || 0),
        refill: acc.refill + Number(entry.refill || 0),
        stackerSvuotamento: acc.stackerSvuotamento + Number(entry.stackerSvuotamento || 0),
        coperti: acc.coperti + Number(entry.coperti || 0),
        versamentoBanca: acc.versamentoBanca + Number(entry.versamentoBanca || 0),
        movimentoCassetto: acc.movimentoCassetto + Number(entry.movimentoCassetto || 0),
        incasso: acc.incasso + Number(entry.incasso || 0),
        count: acc.count + 1,
      }),
      {
        entrata: 0,
        uscita: 0,
        fiscaleEntrata: 0,
        fiscaleUscita: 0,
        fiscale: 0,
        nonFiscale: 0,
        nonFiscaleEntrata: 0,
        nonFiscaleUscita: 0,
        pos: 0,
        fattureEmesse: 0,
        contanti: 0,
        refill: 0,
        stackerSvuotamento: 0,
        coperti: 0,
        versamentoBanca: 0,
        movimentoCassetto: 0,
        incasso: 0,
        count: 0,
      },
    )
  }

  const movementPeriodTotals = useMemo(
    () => sumMovementRows(filteredMovementRows),
    [filteredMovementRows],
  )

  function supplierName(id) {
    if (!id) return null
    const s = suppliers.find((x) => Number(x.id) === Number(id))
    return s ? s.name : `#${id}`
  }

  function customerName(id) {
    if (!id) return null
    const c = customers.find((x) => Number(x.id) === Number(id))
    return c ? c.name : `#${id}`
  }

  function accountLabel(id) {
    if (!id) return null
    const a = accounts.find((x) => Number(x.id) === Number(id))
    return a ? `${a.code ? `${a.code} — ` : ''}${a.name}` : `#${id}`
  }

  function paymentLabel(id) {
    if (!id) return null
    const p = paymentMethods.find((x) => Number(x.id) === Number(id))
    return p ? p.name : `#${id}`
  }

  function categoryLabel(id) {
    if (!id) return null
    const c = categories.find((x) => Number(x.id) === Number(id))
    return c ? `${c.name} (${c.flow})` : `#${id}`
  }

  function linkedInvoiceLabel(id) {
    if (id == null || id === '') return null
    const inv = (linkOptions.invoices || []).find((x) => Number(x.id) === Number(id))
    if (inv) {
      return `n. ${inv.invoice_number} — ${inv.supplier_name} · € ${formatAmount(inv.total)}`
    }
    return `Collegamento #${id} (non tra le ultime fatture in elenco)`
  }

  function linkedDeliveryLabel(id) {
    if (id == null || id === '') return null
    const d = (linkOptions.deliveries || []).find((x) => Number(x.id) === Number(id))
    if (d) {
      const dateStr = d.delivery_date ? formatDate(d.delivery_date) : ''
      const desc = (d.product_description || 'Consegna').slice(0, 56)
      return `${desc} — ${d.supplier_name}${dateStr ? ` · ${dateStr}` : ''}`
    }
    return `Collegamento #${id} (non tra le ultime consegne in elenco)`
  }

  function scrollToNewMovement() {
    setDrawerEntry(null)
    window.setTimeout(() => {
      formAnchorRef.current?.scrollIntoView({ behavior: 'smooth', block: 'start' })
      document.getElementById('prima-nota-amount')?.focus()
    }, 100)
  }

  const cassaContantiGiornoComputed = React.useMemo(() => {
    return entriesForSummary.reduce((acc, e) => acc + cashDeltaFromRaw(e), 0)
  }, [entriesForSummary])

  const entrateCassaGiornoComputed = React.useMemo(() => {
    return entriesForSummary.reduce((acc, e) => {
      if (isExtraCassaConto(e.conto) || isCassaUscitaForcedConto(e.conto) || e.type !== 'entrata') return acc
      return acc + Number(e.amount || 0)
    }, 0)
  }, [entriesForSummary])

  const usciteCassaGiornoComputed = React.useMemo(() => {
    return entriesForSummary.reduce((acc, e) => {
      if (isExtraCassaConto(e.conto)) return acc
      if (isCassaUscitaForcedConto(e.conto)) return acc + Math.abs(Number(e.amount || 0))
      if (e.type !== 'uscita') return acc
      return acc + Number(e.amount || 0)
    }, 0)
  }, [entriesForSummary])

  const nonFiscaleGiornoComputed = React.useMemo(() => {
    return entriesForSummary.reduce((acc, e) => {
      if (e.conto !== CONTO_NON_FISCALE) return acc
      const delta = e.type === 'entrata' ? Number(e.amount || 0) : -Number(e.amount || 0)
      return acc + delta
    }, 0)
  }, [entriesForSummary])

  const posGiornoComputed = React.useMemo(() => {
    return entriesForSummary.reduce((acc, e) => {
      if (e.conto !== CONTO_POS) return acc
      const delta = e.type === 'uscita' ? -Number(e.amount || 0) : Number(e.amount || 0)
      return acc + delta
    }, 0)
  }, [entriesForSummary])

  const fattureEmesseGiornoComputed = React.useMemo(() => {
    return entriesForSummary.reduce((acc, e) => {
      if (e.conto !== CONTO_FATTURE_EMESSE || e.type !== 'entrata') return acc
      return acc + Number(e.amount || 0)
    }, 0)
  }, [entriesForSummary])

  const contantiGiornoComputed = React.useMemo(() => {
    return entriesForSummary.reduce((acc, e) => {
      if (e.conto !== CONTO_CONTANTI || e.type !== 'entrata') return acc
      return acc + Number(e.amount || 0)
    }, 0)
  }, [entriesForSummary])

  const refillGiornoComputed = React.useMemo(() => {
    return entriesForSummary.reduce((acc, e) => {
      if (e.conto !== CONTO_REFILL) return acc
      const delta = e.type === 'entrata' ? Number(e.amount || 0) : -Number(e.amount || 0)
      return acc + delta
    }, 0)
  }, [entriesForSummary])

  const fiscaleGiornoComputed = React.useMemo(() => {
    return entriesForSummary.reduce((acc, e) => {
      if (e.conto === CONTO_NON_FISCALE || isExtraCassaConto(e.conto) || isCassaUscitaForcedConto(e.conto)) return acc
      const delta = e.type === 'entrata' ? Number(e.amount || 0) : -Number(e.amount || 0)
      return acc + delta
    }, 0)
  }, [entriesForSummary])

  const nonFiscaleGiorno = summary?.totale_non_fiscale != null ? Number(summary.totale_non_fiscale) : nonFiscaleGiornoComputed
  const posGiorno = summary?.totale_pos != null ? Number(summary.totale_pos) : posGiornoComputed
  const fattureEmesseGiorno = summary?.totale_fatture_emesse != null
    ? Number(summary.totale_fatture_emesse)
    : fattureEmesseGiornoComputed
  const contantiGiorno = summary?.totale_contanti != null ? Number(summary.totale_contanti) : contantiGiornoComputed
  const refillGiorno = summary?.totale_refill != null ? Number(summary.totale_refill) : refillGiornoComputed
  const fiscaleGiorno = summary?.totale_fiscale != null ? Number(summary.totale_fiscale) : fiscaleGiornoComputed
  const totaleVenditaGiorno = summary?.totale_vendita != null
    ? Number(summary.totale_vendita)
    : Number(fiscaleGiorno || 0)
      + Number(nonFiscaleGiorno || 0)
      + Number(posGiorno || 0)
      + Number(refillGiorno || 0)
  const cassaFinaleRiepilogo = Number(totaleVenditaGiorno || 0)
  const needsLocaleUnlock = activeLocaleNeedsCode() && !hasActiveLocaleAccess()
  // Aperto in UI = sessione sbloccata o codice ancora in memoria browser.
  const localeRegisterOpen = !activeLocaleNeedsCode() || isActiveLocaleUnlocked()

  const totaleEntrateGiorno = summary?.totale_entrate != null ? Number(summary.totale_entrate) : entrateCassaGiornoComputed
  const totaleUsciteGiorno = summary?.totale_uscite != null ? Number(summary.totale_uscite) : usciteCassaGiornoComputed
  const saldoGiornalieroFiscale = summary?.saldo_giornaliero != null ? Number(summary.saldo_giornaliero) : cassaContantiGiornoComputed

  const dailySalesRows = useMemo(
    () =>
      buildPrimaNotaDailySalesRows({
        fiscale: fiscaleGiorno,
        nonFiscale: nonFiscaleGiorno,
        pos: posGiorno,
        fattureEmesse: fattureEmesseGiorno,
        refill: refillGiorno,
        totale: totaleVenditaGiorno,
      }),
    [fiscaleGiorno, nonFiscaleGiorno, posGiorno, fattureEmesseGiorno, refillGiorno, totaleVenditaGiorno],
  )

  const dailyCashRows = useMemo(
    () =>
      buildPrimaNotaDailyCashRows({
        entrate: totaleEntrateGiorno,
        uscite: totaleUsciteGiorno,
        saldo: saldoGiornalieroFiscale,
        cassaIniziale: rowsWithLedgerSummary.cassaIniziale,
        cassaFinale: cassaFinaleRiepilogo,
        scope: summaryScope === 'interval' ? 'interval' : 'day',
      }),
    [
      totaleEntrateGiorno,
      totaleUsciteGiorno,
      saldoGiornalieroFiscale,
      rowsWithLedgerSummary.cassaIniziale,
      cassaFinaleRiepilogo,
      summaryScope,
    ],
  )

  const summaryPeriodLabel = useMemo(() => {
    if (summaryScope === 'day') return formatDate(selectedDate)
    const { from, to } = normalizeDateRange(movementPeriodFrom, movementPeriodTo)
    return `${formatDate(from)} – ${formatDate(to)}`
  }, [summaryScope, selectedDate, movementPeriodFrom, movementPeriodTo])

  return (
    <div>
      <section className="staff-page-hero">
        <h1 className="page-header staff-page-title">{operatorMode ? 'Prima Nota' : 'Prima Nota di Cassa'}</h1>
        <p className="staff-page-lead">
          {operatorMode ? (
            <>
              Registra entrate e uscite per il registro locale. Con <strong>Giorno</strong> vedi solo la Data giornata;
              con <strong>Intervallo</strong> il Periodo elenco. Stessi dati del gestionale ATLAS.
            </>
          ) : (
            <>
              Registro separato per locale: <strong>{activeActivityLabel}</strong>.
              Riepilogo ed elenco: con «Giorno» vale la Data giornata; con «Intervallo» vale il Periodo elenco.
            </>
          )}
        </p>
      </section>

      {error && <div className="alert alert-danger">{error}</div>}
      {success && <div className="alert alert-success">{success}</div>}

      <PrimaNotaLocalePicker
        locales={pickerLocales}
        activeActivity={activeActivity}
        onSelect={selectActivity}
        onLocalesChange={setLocales}
        onNotify={(msg) => setSuccess(msg)}
        operatorMode={operatorMode}
        localeAccessCode={localeAccessCode}
        onLocaleAccessCodeChange={setLocaleAccessCode}
        onVerifyAndSelectLocale={handleVerifyAndSelectLocale}
        onCloseLocaleAccess={handleCloseLocaleAccess}
        localeRegisterOpen={localeRegisterOpen}
        onSaveLocaleAccessCode={handleSaveLocaleAccessCode}
        onClearLocaleAccessCode={handleClearLocaleAccessCode}
        onDeleteCustomLocale={handleDeleteCustomLocale}
        protectedSlugs={protectedSlugs}
        unlockedSlugs={unlockedSlugsList}
        staffLocaleHintFor={(id) => staffLocaleHint(id, staffLocaleSummaries)}
        activeUsesStaffCode={activeUsesStaffCode}
        activeStaffLocaleHint={activeStaffLocaleHint}
        unlockBusy={unlockBusy}
        saveCodeBusy={saveCodeBusy}
        deleteBusy={deleteBusy}
        autoPromptLocaleId={needsLocaleUnlock ? activeActivity : ''}
        resolveAccessCode={resolveLocaleAccessCode}
        pauseAutoUnlockId={pauseAutoUnlockSlug}
        onResumeAutoUnlock={() => setPauseAutoUnlockSlug('')}
      />

      {needsLocaleUnlock ? (
        <div className="alert alert-warning" style={{ marginBottom: '1rem' }}>
          {String(pauseAutoUnlockSlug || '').trim().toLowerCase() === String(activeActivity || '').trim().toLowerCase()
            ? <>Registro «{activeActivityLabel}» chiuso. Riselezionalo: il codice si applica da solo.</>
            : <>Il registro di <strong>{activeActivityLabel}</strong> si apre da solo con il codice del locale.</>}
        </div>
      ) : null}

      <div className="ui-toolbar-one card" style={{ padding: '0.85rem 1rem', marginBottom: '1rem' }}>
        <div className="form-group">
          <label>Ambito elenco</label>
          <div className="btn-group" role="group" aria-label="Giorno o intervallo">
            <button
              type="button"
              className={`btn btn-sm ${summaryScope === 'day' ? 'btn-primary' : 'btn-secondary'}`}
              onClick={() => setSummaryScope('day')}
              title="Mostra solo i movimenti della Data giornata"
            >
              Giorno
            </button>
            <button
              type="button"
              className={`btn btn-sm ${summaryScope === 'interval' ? 'btn-primary' : 'btn-secondary'}`}
              onClick={() => setSummaryScope('interval')}
              title="Mostra i movimenti del Periodo elenco"
            >
              Intervallo
            </button>
          </div>
        </div>
        <div className="form-group">
          <label>Data giornata</label>
          <input
            type="date"
            className="form-control"
            value={selectedDate}
            onChange={e => {
              const ymd = e.target.value
              setSelectedDate(ymd)
              setSummaryScope('day')
              if (ymd) setFormEntryDate(ymd)
            }}
            style={{ maxWidth: 160 }}
          />
        </div>
        <div className="form-group" style={{ minWidth: 220 }}>
          <label>Periodo elenco movimenti</label>
          <div style={{ display: 'flex', flexWrap: 'wrap', gap: '0.35rem', alignItems: 'center' }}>
            <input
              type="date"
              className="form-control"
              value={movementPeriodFrom}
              onChange={e => {
                setSummaryScope('interval')
                setMovementPeriodFrom(e.target.value)
              }}
              aria-label="Data inizio periodo movimenti"
              style={{ maxWidth: 150 }}
            />
            <span style={{ color: 'var(--text-muted)' }}>–</span>
            <input
              type="date"
              className="form-control"
              value={movementPeriodTo}
              onChange={e => {
                setSummaryScope('interval')
                setMovementPeriodTo(e.target.value)
              }}
              aria-label="Data fine periodo movimenti"
              style={{ maxWidth: 150 }}
            />
            <button type="button" className="btn btn-secondary btn-sm" onClick={() => applyMovementPeriodPreset('today')} title="Solo oggi">
              Oggi
            </button>
            <button type="button" className="btn btn-secondary btn-sm" onClick={() => applyMovementPeriodPreset('week')} title="Ultimi 7 giorni">
              7 gg
            </button>
            <button type="button" className="btn btn-secondary btn-sm" onClick={() => applyMovementPeriodPreset('month')} title="Mese corrente">
              Mese
            </button>
            <button type="button" className="btn btn-outline-secondary btn-sm" onClick={alignMovementPeriodToSelectedDay} title="Elenco = sola Data giornata">
              = giornata
            </button>
          </div>
        </div>
        <div className="form-group">
          <label>Tipo</label>
          <select className="form-control" value={movementKind} onChange={e => setMovementKind(e.target.value)} style={{ minWidth: 130 }}>
            <option value="all">Tutti</option>
            <option value="fiscale">Fiscale</option>
            <option value="entrata">Solo entrate</option>
            <option value="uscita">Solo uscite</option>
            <option value="nf">NC (tutti)</option>
            <option value="nf_ent">NC ent</option>
            <option value="nf_usc">NC usc</option>
            <option value="pos">POS</option>
            <option value="fatture_emesse">Fatture emesse</option>
            <option value="refill">Refill</option>
            {gazzaStation ? (
              <option value="coperti">Coperti N</option>
            ) : (
              <option value="stacker_svuotamento">Svuotamento stacker</option>
            )}
            <option value="versamento_banca">Versamento banca</option>
            <option value="movimento_cassetto">Movimento cassetto</option>
          </select>
        </div>
        <div className="form-group">
          <button type="button" className="btn btn-primary" onClick={refreshRiepilogo} disabled={refreshingRiepilogo || loading}>
            {refreshingRiepilogo ? 'Aggiornamento...' : 'Aggiorna'}
          </button>
        </div>
        {!operatorMode && dashboardFilterActive && (
          <div className="ui-filter-pill">
            <span>Dashboard · {selectedDate.slice(0, 7)} · {movementKind}</span>
            <button type="button" className="btn btn-secondary btn-sm" onClick={resetDashboardFilters}>Reset</button>
          </div>
        )}
      </div>

      <section className="card" ref={formAnchorRef} id="prima-nota-form">
        <h2 className="page-subheader" style={{ marginTop: 0 }}>{editingId ? 'Modifica movimento' : 'Nuovo movimento'}</h2>
        <form onSubmit={handleSubmit}>
          <div className="form-row">
            <div className="form-group">
              <label>Data operazione</label>
              <input
                type="date"
                className="form-control"
                value={formEntryDate || selectedDate}
                onChange={e => {
                  const ymd = e.target.value
                  setFormEntryDate(ymd)
                  if (ymd) setSelectedDate(ymd)
                }}
                style={{ maxWidth: 160 }}
              />
            </div>
            <div className="form-group">
              <label>Movimento cassa</label>
              <div className="btn-group" style={{ marginTop: 0 }}>
                <button
                  type="button"
                  className={!copertiForm && (formType === 'entrata' || extraCassaEntrataOnly) ? 'btn btn-primary' : 'btn btn-secondary'}
                  onClick={() => {
                    setFormType('entrata')
                    if (posUscitaAllowed && formFlowTag === 'pos') {
                      setFormDescription((prev) => {
                        const text = String(prev || '').trim()
                        if (text && text !== 'Storno POS PostePay') return prev
                        return 'Incasso POS PostePay'
                      })
                    }
                  }}
                  disabled={cassaUscitaOnly || copertiForm}
                  title={copertiForm ? 'I coperti non muovono la cassa.' : cassaUscitaOnly ? 'Svuotamento stacker e versamento banca sono uscite di cassa.' : undefined}
                >
                  Cassa entrata
                </button>
                <button
                  type="button"
                  className={(formType === 'uscita' || cassaUscitaOnly) && !extraCassaEntrataOnly ? 'btn btn-primary' : 'btn btn-secondary'}
                  onClick={() => {
                    setFormType('uscita')
                    if (posUscitaAllowed && formFlowTag === 'pos') {
                      setFormDescription((prev) => {
                        const text = String(prev || '').trim()
                        if (text && text !== 'Incasso POS PostePay') return prev
                        return 'Storno POS PostePay'
                      })
                    }
                  }}
                  disabled={extraCassaEntrataOnly || copertiForm}
                  title={copertiForm ? 'I coperti non muovono la cassa.' : extraCassaEntrataOnly ? 'POS e fatture emesse registrano solo entrate.' : undefined}
                >
                  Cassa uscita
                </button>
              </div>
              {copertiForm ? (
                <p style={{ margin: '0.35rem 0 0', fontSize: '0.85rem', color: 'var(--text-muted)' }}>
                  Coperti N: numero di coperti. Non è un importo in euro e non cambia la cassa.
                </p>
              ) : extraCassaEntrataOnly ? (
                <p style={{ margin: '0.35rem 0 0', fontSize: '0.85rem', color: 'var(--text-muted)' }}>
                  {formFlowTag === 'fatture_emesse'
                    ? 'Fatture emesse: restano fuori dal bancomat e dalla cassa fisica.'
                    : 'POS: solo pagamenti ricevuti (cassa entrata).'}
                </p>
              ) : formFlowTag === 'pos' && posUscitaAllowed ? (
                <p style={{ margin: '0.35rem 0 0', fontSize: '0.85rem', color: 'var(--text-muted)' }}>
                  POS PostePay Gazza: entrata è l’incasso carta, uscita è lo storno o il rimborso. I contanti non cambiano.
                </p>
              ) : cassaUscitaOnly ? (
                <p style={{ margin: '0.35rem 0 0', fontSize: '0.85rem', color: 'var(--text-muted)' }}>
                  {formFlowTag === 'stacker_svuotamento'
                    ? 'Svuotamento stacker: banconote prelevate dallo stacker e uscite dalla cassa fisica.'
                    : formFlowTag === 'movimento_cassetto'
                      ? 'Movimento cassetto: contanti usciti dal cassetto (uscita cassa, non è una vendita).'
                      : 'Versamento banca: contanti prelevati dalla cassa e versati in banca (uscita cassa).'}
                </p>
              ) : null}
            </div>
            <div className="form-group" style={{ flex: '1 1 220px', minWidth: 200 }}>
              <label>Tipologia voce</label>
              <div className="btn-group" style={{ marginTop: 0 }}>
                <button
                  type="button"
                  className={formFlowTag === 'fiscale' && formType === 'entrata' && !cassaUscitaOnly ? 'btn btn-primary' : 'btn btn-secondary'}
                  onClick={() => {
                    setFormFlowTag('fiscale')
                    setFormType('entrata')
                  }}
                  title={`Entrata fiscale e contanti: Cassa entrata e ${fiscaleEntLabel}.`}
                >
                  {fiscaleEntLabel}
                </button>
                <button
                  type="button"
                  className={formFlowTag === 'fiscale' && formType === 'uscita' && !cassaUscitaOnly ? 'btn btn-primary' : 'btn btn-secondary'}
                  onClick={() => {
                    setFormFlowTag('fiscale')
                    setFormType('uscita')
                  }}
                  title={`Uscita fiscale e contanti: entra nei conteggi di cassa e nel riepilogo giornaliero (colonna ${fiscaleUscLabel}).`}
                >
                  {fiscaleUscLabel}
                </button>
                <button
                  type="button"
                  className={formFlowTag === 'non_fiscale' && formType === 'entrata' ? 'btn btn-outline-danger' : 'btn btn-secondary'}
                  onClick={() => {
                    setFormFlowTag('non_fiscale')
                    setFormType('entrata')
                  }}
                  title="NC entrata (non contabilizzato): colonna NC ent; entra in cassa e nel riepilogo vendite (escluso dal totale fiscale)."
                >
                  NC ent
                </button>
                <button
                  type="button"
                  className={formFlowTag === 'non_fiscale' && formType === 'uscita' ? 'btn btn-outline-danger' : 'btn btn-secondary'}
                  onClick={() => {
                    setFormFlowTag('non_fiscale')
                    setFormType('uscita')
                  }}
                  title="NC uscita (non contabilizzato): colonna NC usc; entra in cassa e nel riepilogo vendite (escluso dal totale fiscale)."
                >
                  NC usc
                </button>
                <button
                  type="button"
                  className={formFlowTag === 'pos' ? 'btn btn-vino' : 'btn btn-secondary'}
                  onClick={() => {
                    setFormFlowTag('pos')
                    setFormType('entrata')
                    if (posUscitaAllowed) {
                      setFormDescription((prev) => (String(prev || '').trim() ? prev : 'Incasso POS PostePay'))
                    }
                  }}
                  title={
                    posUscitaAllowed
                      ? 'POS PostePay Gazza: incasso in entrata, storno in uscita. Escluso dalla cassa fisica.'
                      : 'Flusso POS/Bancomat: solo pagamenti in entrata, escluso dalla cassa fisica.'
                  }
                >
                  POS
                </button>
                <button
                  type="button"
                  className={formFlowTag === 'fatture_emesse' ? 'btn btn-vino' : 'btn btn-secondary'}
                  onClick={() => {
                    setFormFlowTag('fatture_emesse')
                    setFormType('entrata')
                    setFormDescription((prev) => (String(prev || '').trim() ? prev : 'Fatture emesse'))
                  }}
                  title="Fatture emesse della lettura: non entrano nel bancomat/POS."
                >
                  Fatture emesse
                </button>
                <button
                  type="button"
                  className={formFlowTag === 'refill' ? 'btn btn-vino' : 'btn btn-secondary'}
                  onClick={() => setFormFlowTag('refill')}
                  title="Refill monete VNE: registrato nelle vendite ma escluso dalla cassa fisica."
                >
                  Refill
                </button>
                {gazzaStation ? (
                  <button
                    type="button"
                    className={formFlowTag === 'coperti' ? 'btn btn-vino' : 'btn btn-secondary'}
                    onClick={() => {
                      setFormFlowTag('coperti')
                      setFormType('entrata')
                      setFormDescription((prev) => (String(prev || '').trim() ? prev : 'Coperti'))
                    }}
                    title="Numero di coperti. Non è un importo in euro e non cambia la cassa."
                  >
                    Coperti N
                  </button>
                ) : (
                  <button
                    type="button"
                    className={formFlowTag === 'stacker_svuotamento' ? 'btn btn-vino' : 'btn btn-secondary'}
                    onClick={() => {
                      setFormFlowTag('stacker_svuotamento')
                      setFormType('uscita')
                      setFormDescription((prev) => (String(prev || '').trim() ? prev : 'Svuotamento stacker'))
                    }}
                    title="Svuotamento stacker: prelievo banconote, uscita di cassa (non è un’entrata)."
                  >
                    Svuotamento stacker
                  </button>
                )}
                <button
                  type="button"
                  className={formFlowTag === 'versamento_banca' ? 'btn btn-vino' : 'btn btn-secondary'}
                  onClick={() => {
                    setFormFlowTag('versamento_banca')
                    setFormType('uscita')
                    setFormDescription((prev) => (String(prev || '').trim() ? prev : 'Versamento banca'))
                  }}
                  title="Versamento banca: contanti prelevati dalla cassa e versati sul conto corrente (uscita cassa)."
                >
                  Versamento banca
                </button>
                <button
                  type="button"
                  className={formFlowTag === 'movimento_cassetto' ? 'btn btn-vino' : 'btn btn-secondary'}
                  onClick={() => {
                    setFormFlowTag('movimento_cassetto')
                    setFormType('uscita')
                    setFormDescription((prev) => (String(prev || '').trim() ? prev : 'Movimento cassetto'))
                  }}
                  title="Contanti usciti dal cassetto. Si scrive in prima nota come uscita di cassa."
                >
                  Movimento cassetto
                </button>
              </div>
            </div>
            <div className="form-group">
              <label>{copertiForm ? 'Coperti N' : `Importo ${extraCassaEntrataOnly || (!cassaUscitaOnly && formType === 'entrata') ? 'entrata' : 'uscita'} (€)`}</label>
              <input
                id="prima-nota-amount"
                type="number"
                step={copertiForm ? '1' : '0.01'}
                min={copertiForm ? '1' : '0.01'}
                className="form-control"
                value={formAmount}
                onChange={e => setFormAmount(e.target.value)}
                style={{ maxWidth: 140 }}
              />
            </div>
          </div>
          <div className="form-row">
            <div className="form-group" style={{ flex: '1 1 300px' }}>
              <label htmlFor="prima-nota-description">Descrizione operazione (obbligatorio)</label>
              <input
                id="prima-nota-description"
                className="form-control"
                value={formDescription}
                onChange={e => setFormDescription(e.target.value)}
                placeholder="Perché hai pagato o ricevuto questa somma"
                required
                aria-required="true"
                autoComplete="off"
              />
            </div>
          </div>
          <div className="form-row">
            <div className="form-group" style={{ flex: '1 1 220px' }}>
              <label>Riferimento documento fiscale</label>
              <input className="form-control" value={formRifDocumento} onChange={e => setFormRifDocumento(e.target.value)} placeholder="Es. Fattura n. 123" />
            </div>
          </div>
          <div className="form-row">
            <div className="form-group">
              <label>Fornitore (opzionale)</label>
              <select className="form-control" value={formSupplierId} onChange={e => setFormSupplierId(e.target.value)} style={{ minWidth: 200 }}>
                <option value="">–</option>
                {suppliers.map(s => (
                  <option key={s.id} value={s.id}>{s.name}</option>
                ))}
              </select>
            </div>
            <div className="form-group" style={{ flex: '1 1 200px' }}>
              <label>Conto testuale (opzionale)</label>
              <input
                className="form-control"
                value={formConto}
                onChange={e => setFormConto(e.target.value)}
                placeholder="Es. Cassa, Banca… (alternativa al conto anagrafico sotto)"
                disabled={formFlowTag !== 'fiscale'}
              />
            </div>
          </div>

          <details className="prima-nota-links" style={{ marginBottom: '1rem', border: '1px solid var(--border)', borderRadius: 'var(--radius)', padding: '0.75rem 1rem', background: 'var(--bg-card)' }}>
            <summary style={{ cursor: 'pointer', fontWeight: 600, color: 'var(--text-heading)' }}>
              Collegamenti contabili (fattura, consegna, cliente, conto, pagamento, categoria)
            </summary>
            <p style={{ color: 'var(--text-muted)', fontSize: '0.88rem', margin: '0.75rem 0' }}>
              Collega il movimento a documenti e soggetti: così la Prima Nota non resta isolata da fatture fornitori, consegne, clienti e piano dei conti. Gli allegati sono gestiti dalla tabella <code>attachments</code> (API <code>GET /attachments</code>).
            </p>
            <div className="form-row">
              <div className="form-group" style={{ flex: '1 1 260px' }}>
                <label>Fattura fornitore</label>
                <select className="form-control" value={formInvoiceId} onChange={e => setFormInvoiceId(e.target.value)}>
                  <option value="">–</option>
                  {(linkOptions.invoices || []).map(inv => (
                    <option key={inv.id} value={inv.id}>
                      {inv.invoice_number} — {inv.supplier_name} (€ {formatAmount(inv.total)})
                    </option>
                  ))}
                </select>
              </div>
              <div className="form-group" style={{ flex: '1 1 260px' }}>
                <label>Consegna (riga merce)</label>
                <select className="form-control" value={formDeliveryId} onChange={e => setFormDeliveryId(e.target.value)}>
                  <option value="">–</option>
                  {(linkOptions.deliveries || []).map(d => (
                    <option key={d.id} value={d.id}>
                      {(d.product_description || 'Merce').slice(0, 40)} — {d.supplier_name}
                    </option>
                  ))}
                </select>
              </div>
            </div>
            <div className="form-row">
              <div className="form-group" style={{ flex: '1 1 200px' }}>
                <label>Cliente</label>
                <select className="form-control" value={formCustomerId} onChange={e => setFormCustomerId(e.target.value)}>
                  <option value="">–</option>
                  {customers.map(c => (
                    <option key={c.id} value={c.id}>{c.name}</option>
                  ))}
                </select>
              </div>
              <div className="form-group" style={{ flex: '1 1 200px' }}>
                <label>Conto (piano conti)</label>
                <select className="form-control" value={formAccountId} onChange={e => setFormAccountId(e.target.value)}>
                  <option value="">–</option>
                  {accounts.map(a => (
                    <option key={a.id} value={a.id}>{a.code ? `${a.code} — ` : ''}{a.name}</option>
                  ))}
                </select>
              </div>
            </div>
            <div className="form-row">
              <div className="form-group" style={{ flex: '1 1 200px' }}>
                <label>Metodo di pagamento</label>
                <select className="form-control" value={formPaymentMethodId} onChange={e => setFormPaymentMethodId(e.target.value)}>
                  <option value="">–</option>
                  {paymentMethods.map(p => (
                    <option key={p.id} value={p.id}>{p.name}</option>
                  ))}
                </select>
              </div>
              <div className="form-group" style={{ flex: '1 1 200px' }}>
                <label>Categoria</label>
                <select className="form-control" value={formCategoryId} onChange={e => setFormCategoryId(e.target.value)}>
                  <option value="">–</option>
                  {categories.map(c => (
                    <option key={c.id} value={c.id}>{c.name} ({c.flow})</option>
                  ))}
                </select>
              </div>
            </div>
          </details>

          <div className="btn-group">
            <button type="submit" className="btn btn-primary" disabled={saving}>
              {saving ? 'Salvataggio...' : editingId ? 'Salva modifiche' : 'Registra movimento'}
            </button>
            {editingId && (
              <button type="button" className="btn btn-secondary" onClick={handleCancelEdit}>
                Annulla
              </button>
            )}
          </div>
        </form>
      </section>

      <section className="card pagamenti-workbook-card suppliers-workbook-card" id="prima-nota-movimenti">
        <div className="pagamenti-workbook-toolbar pn-movements-toolbar">
          <div className="pagamenti-workbook-toolbar-left">
            <span className="pagamenti-workbook-title">{movementsSectionHeading}</span>
            <span className="pagamenti-workbook-sheet-label">
              {filteredMovementRows.length} movimenti visibili
            </span>
          </div>
          <div className="pn-movements-toolbar-search">
            <label className="sr-only" htmlFor="pn-movements-search">Cerca operazioni</label>
            <input
              id="pn-movements-search"
              type="search"
              className="form-control pn-movements-search-input"
              value={movementSearchDraft}
              onChange={(e) => setMovementSearchDraft(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === 'Enter') {
                  e.preventDefault()
                  setMovementSearch(movementSearchDraft.trim())
                }
              }}
              placeholder="Cerca operazione (es. latte 25)"
              aria-label="Cerca operazioni per descrizione o importo"
              autoComplete="off"
            />
            <button
              type="button"
              className="btn btn-primary btn-sm"
              onClick={() => setMovementSearch(movementSearchDraft.trim())}
              title="Cerca nelle operazioni del periodo"
            >
              Cerca
            </button>
            {movementSearch.trim() || movementSearchDraft.trim() ? (
              <button
                type="button"
                className="btn btn-secondary btn-sm"
                onClick={() => {
                  setMovementSearch('')
                  setMovementSearchDraft('')
                }}
                title="Azzera ricerca"
              >
                Pulisci
              </button>
            ) : null}
          </div>
          {tabletTable ? null : (
          <div className="pagamenti-workbook-actions">
            <button
              type="button"
              className="btn btn-secondary btn-sm"
              disabled={loading || pdfBusy || excelBusy || filteredMovementRows.length === 0}
              onClick={handlePrintMovementsPdf}
              title="Scarica PDF delle operazioni visibili (tutte le colonne)"
            >
              {pdfBusy ? 'Generazione…' : 'Stampa PDF'}
            </button>
            <button
              type="button"
              className="btn btn-primary btn-sm"
              disabled={loading || pdfBusy || excelBusy || filteredMovementRows.length === 0}
              onClick={handleExportMovementsExcel}
              title="Scarica Excel (.xlsx) con tutte le righe e colonne visibili (filtrate dalla ricerca)"
            >
              {excelBusy ? 'Generazione…' : 'Excel'}
            </button>
          </div>
          )}
        </div>
        <StaffSectionBackupBar
          sectionTitle="movimenti"
          lastSavedAt={backupMeta}
          formatBackupLabel={formatPrimaNotaBackupLabel}
          onBackup={handleBackupMovements}
          onRestore={handleRestoreMovementsBackup}
          disabled={loading || saving || backupBusy || pdfBusy || excelBusy || deletingDay || deletingRange}
          busy={backupBusy}
        />
        {tabletTable ? null : (
        <p style={{ color: 'var(--text-muted)', fontSize: '0.88rem', margin: '0 1rem 0.75rem' }}>
          Cerca un articolo o un importo senza scorrere l’elenco. Excel e PDF stampano le stesse righe e colonne visibili.
        </p>
        )}
        {focusEntryMessage && (
          <div className="alert alert-danger" style={{ margin: '0 1rem 0.75rem' }}>{focusEntryMessage}</div>
        )}
        {!tabletTable && !loading && !error && filteredMovementRows.length > 0 && (
          <div className="pn-movement-totals" style={{ margin: '0 1rem 0.75rem' }} aria-label="Totali movimenti nel periodo">
            <span className="pn-movement-totals-label">
              {summaryScope === 'day' ? 'Totali giornata' : 'Totali periodo'} ({movementPeriodTotals.count} movimenti)
            </span>
            <span className="pn-movement-totals-item">
              {fiscaleEntLabel}: <strong>€ {formatAmount(movementPeriodTotals.fiscaleEntrata)}</strong>
            </span>
            <span className="pn-movement-totals-item">
              {fiscaleUscLabel}: <strong>€ {formatAmount(movementPeriodTotals.fiscaleUscita)}</strong>
            </span>
            <span className="pn-movement-totals-item pn-movement-totals-item--nf">
              NC ent: <strong>€ {formatAmount(movementPeriodTotals.nonFiscaleEntrata)}</strong>
            </span>
            <span className="pn-movement-totals-item pn-movement-totals-item--nf">
              NC usc: <strong>€ {formatAmount(movementPeriodTotals.nonFiscaleUscita)}</strong>
            </span>
            <span className="pn-movement-totals-item">
              POS: <strong>€ {formatAmount(movementPeriodTotals.pos)}</strong>
            </span>
            <span className="pn-movement-totals-item">
              Fatture emesse: <strong>€ {formatAmount(movementPeriodTotals.fattureEmesse)}</strong>
            </span>
            <span className="pn-movement-totals-item">
              Refill: <strong>€ {formatAmount(movementPeriodTotals.refill)}</strong>
            </span>
            <span className="pn-movement-totals-item">
              {gazzaStation ? (
                <>Coperti N: <strong>{Math.round(Number(movementPeriodTotals.coperti || 0)).toLocaleString('it-IT')}</strong></>
              ) : (
                <>Stacker: <strong>€ {formatAmount(movementPeriodTotals.stackerSvuotamento)}</strong></>
              )}
            </span>
            <span className="pn-movement-totals-item">
              Banca: <strong>€ {formatAmount(movementPeriodTotals.versamentoBanca)}</strong>
            </span>
            <span className="pn-movement-totals-item">
              Cassetto: <strong>€ {formatAmount(movementPeriodTotals.movimentoCassetto)}</strong>
            </span>
            <span className="pn-movement-totals-item">
              Incasso: <strong>€ {formatAmount(movementPeriodTotals.incasso)}</strong>
            </span>
          </div>
        )}
        <WorkbookGrid
            title={`${PRIMA_NOTA_MOVEMENTS_WORKBOOK_TITLE} — ${activeActivityLabel}`}
            sheetLabel={`${filteredMovementRows.length} righe · registro ${activeActivityLabel}`}
            columns={movementColumns}
            rows={filteredMovementRows}
            cellValue={primaNotaMovementCellValue}
            totalsLabel={primaNotaMovementTotalsLabel}
            totals={movementPeriodTotals}
            gridClassName={tabletTable ? 'prima-nota-movements-grid workbook-grid-light' : 'prima-nota-movements-grid'}
            plainCells={tabletTable}
            loading={loading}
            emptyMessage={
              rowsWithLedger.rows.length === 0
                ? (summaryScope === 'day'
                  ? `Nessun movimento nella giornata ${formatDate(selectedDate)}.`
                  : 'Nessun movimento nel periodo selezionato.')
                : movementSearch.trim()
                  ? `Nessuna operazione per «${movementSearch.trim()}». ${summaryScope === 'day' ? 'Cambia giornata o testo.' : 'Allarga il periodo o cambia il testo.'}`
                  : 'Nessun movimento corrisponde ai filtri.'
            }
            rowKey={(row) => String(row.id)}
            getRowId={(row) => `cash-entry-row-${row.id}`}
            onRowClick={(entry) => setDrawerEntry(entry)}
            getRowClassName={(entry) =>
              highlightEntryId != null && Number(entry.id) === Number(highlightEntryId)
                ? 'workbook-row-selected'
                : ''
            }
            getTotalsCellClassName={(columnId) =>
              columnId === 'non_fiscale_ent' || columnId === 'non_fiscale_usc' ? 'pn-table-totals-nf' : ''
            }
            actionsHeader="Azioni"
            renderActions={(entry) => (
              <div className="sup-actions-btns" onClick={(e) => e.stopPropagation()}>
                <button
                  type="button"
                  className="btn btn-secondary btn-sm"
                  onClick={() => handleEdit(entry)}
                >
                  Modifica
                </button>
                <button
                  type="button"
                  className="btn btn-outline-danger btn-sm"
                  onClick={() => handleDelete(entry)}
                >
                  Elimina
                </button>
              </div>
            )}
          />
      </section>

      <section className="card">
        <div style={{ display: 'flex', flexWrap: 'wrap', gap: '0.75rem', alignItems: 'center', justifyContent: 'space-between', marginBottom: '0.75rem' }}>
          <h2 className="page-subheader" style={{ marginTop: 0, marginBottom: 0 }}>
            {summaryScope === 'interval' ? 'Riepilogo periodo' : 'Riepilogo giornaliero'}
          </h2>
          <div style={{ display: 'flex', flexWrap: 'wrap', gap: '0.5rem', alignItems: 'center' }}>
            <div className="btn-group" role="group" aria-label="Ambito riepilogo">
              <button
                type="button"
                className={`btn btn-sm ${summaryScope === 'day' ? 'btn-primary' : 'btn-secondary'}`}
                onClick={() => setSummaryScope('day')}
              >
                Giorno
              </button>
              <button
                type="button"
                className={`btn btn-sm ${summaryScope === 'interval' ? 'btn-primary' : 'btn-secondary'}`}
                onClick={() => setSummaryScope('interval')}
              >
                Intervallo
              </button>
            </div>
            <button
              type="button"
              className="btn btn-secondary btn-sm"
              onClick={refreshRiepilogo}
              disabled={refreshingRiepilogo || loading}
              title={
                summaryScope === 'interval'
                  ? 'Ricarica movimenti e riepilogo del periodo dal server'
                  : 'Ricarica movimenti e riepilogo del giorno dal server'
              }
            >
              {refreshingRiepilogo ? 'Aggiornamento...' : 'Aggiorna'}
            </button>
          </div>
        </div>
        {tabletTable ? null : (
        <p style={{ color: 'var(--text-muted)', fontSize: '0.9rem', marginBottom: '0.75rem' }}>
          {summaryScope === 'day' ? (
            <>
              Riferito al giorno <strong>{formatDate(selectedDate)}</strong> (calendario in alto). I totali includono fiscale, NC, POS e Refill calcolati dal server per quel giorno.
            </>
          ) : (
            <>
              Riferito al periodo <strong>{summaryPeriodLabel}</strong> (date «Periodo elenco movimenti» in alto). Totali aggregati su tutte le giornate dell’intervallo.
            </>
          )}{' '}
          {gazzaStation
            ? 'Il saldo cassa usa movimenti fiscali, NC e versamento banca (esclusi POS, Refill e coperti).'
            : 'Il saldo cassa usa movimenti fiscali, NC, svuotamento stacker e versamento banca (esclusi POS e Refill).'}
        </p>
        )}
        {summaryScope === 'day' ? (
        <div className="form-row">
          <div className="form-group">
            <label>Cassa iniziale giornata</label>
            <input
              type="number"
              step="0.01"
              className="form-control"
              value={openingCashInput}
              onChange={e => setOpeningCashInput(e.target.value)}
              placeholder="auto"
              title="Contanti in cassa all'inizio del giorno selezionato. Lascia vuoto per calcolo automatico dal primo movimento."
              style={{ maxWidth: 180 }}
            />
          </div>
        </div>
        ) : null}
        <div className="btn-group" style={{ marginBottom: '0.75rem' }}>
          {summaryScope === 'day' ? (
          <>
          <button type="button" className="btn btn-secondary" onClick={handleAzzeraCassaIniziale}>
            Azzera cassa iniziale
          </button>
          {!operatorMode && (
          <button
            type="button"
            className="btn btn-outline-danger"
            onClick={handleEliminaGiornata}
            disabled={deletingDay}
            title="Elimina tutti i movimenti della data selezionata nel calendario. Aggiorna il saldo giornaliero."
          >
            {deletingDay ? 'Eliminazione...' : 'Elimina tutti i movimenti del giorno'}
          </button>
          )}
          </>
          ) : (
          <button
            type="button"
            className="btn btn-outline-secondary btn-sm"
            onClick={() => applyMovementPeriodPreset('month')}
            title="Imposta periodo movimenti = mese corrente"
          >
            Periodo: mese corrente
          </button>
          )}
        </div>
        {!operatorMode && (
        <div className="form-row" style={{ alignItems: 'end', marginBottom: '0.75rem' }}>
          <div className="form-group">
            <label>Reset movimenti intervallo - data inizio</label>
            <input
              type="date"
              className="form-control"
              value={resetRangeFrom}
              onChange={e => setResetRangeFrom(e.target.value)}
              style={{ maxWidth: 180 }}
            />
          </div>
          <div className="form-group">
            <label>Data fine</label>
            <input
              type="date"
              className="form-control"
              value={resetRangeTo}
              onChange={e => setResetRangeTo(e.target.value)}
              style={{ maxWidth: 180 }}
            />
          </div>
          <div className="form-group">
            <button
              type="button"
              className="btn btn-outline-danger"
              onClick={handleEliminaIntervallo}
              disabled={deletingRange}
              title="Elimina riepilogo giornaliero periodo"
            >
              {deletingRange ? 'Eliminazione intervallo...' : 'Elimina riepilogo giornaliero periodo'}
            </button>
          </div>
        </div>
        )}

        <PrimaNotaExcelSummaryTable
          title={summaryScope === 'interval' ? `Vendite del periodo — ${activeActivityLabel}` : `Vendite del giorno — ${activeActivityLabel}`}
          hint={
            <>
              Fiscale, NC, POS, fatture emesse e Refill per <strong>{summaryPeriodLabel}</strong>.
              I pagamenti in contanti della chiusura sono in {fiscaleEntLabel} e Cassa entrata. Le fatture emesse non entrano nel bancomat.
            </>
          }
          rows={dailySalesRows}
        />

        {summaryScope === 'day' ? (
          <div className="pn-lettura-box" style={{ margin: '1rem 0', padding: '0.85rem 1rem', border: '1px solid var(--border)', borderRadius: 10, background: '#f8fafc' }}>
            <h3 className="page-subheader" style={{ marginTop: 0, marginBottom: '0.35rem', fontSize: '1rem' }}>
              Lettura operatore
              {isIsoDate(letturaDay) ? ` · ${formatDate(letturaDay)}` : ''}
            </h3>
            <p style={{ color: 'var(--text-muted)', fontSize: '0.88rem', margin: '0 0 0.75rem' }}>
              Contanti = IN CASSA. Pagato elettronico = bancomat già senza fatture (sulla carta di Zanardelli è «PAGATO ELETTRONICO», non la riga BANCOMAT). Preventivi = NC entrata. Le fatture emesse vanno solo nella loro colonna e non cambiano questi tre importi.
            </p>
            <div className="form-row" style={{ alignItems: 'flex-end', gap: '0.75rem', flexWrap: 'wrap' }}>
              <div className="form-group" style={{ marginBottom: 0 }}>
                <label htmlFor="pn-lettura-day">Giorno lettura</label>
                <input
                  id="pn-lettura-day"
                  type="date"
                  className="form-control"
                  value={isIsoDate(letturaDay) ? letturaDay : selectedDate}
                  max={todayIso}
                  onChange={(e) => {
                    const next = e.target.value
                    if (isIsoDate(next)) setLetturaDay(next)
                  }}
                  style={{ maxWidth: 170 }}
                  title="Giorno della carta lettura da salvare/correggere"
                />
              </div>
              <div className="form-group" style={{ marginBottom: 0 }}>
                <label>Contanti IN CASSA (€)</label>
                <input
                  type="number"
                  step="0.01"
                  min="0"
                  className="form-control"
                  value={letturaContanti}
                  onChange={(e) => { letturaDirtyRef.current = true; setLetturaContanti(e.target.value) }}
                  placeholder="es. 1403.15"
                  style={{ maxWidth: 160 }}
                />
              </div>
              <div className="form-group" style={{ marginBottom: 0 }}>
                <label>Pagato elettronico (€)</label>
                <input
                  type="number"
                  step="0.01"
                  min="0"
                  className="form-control"
                  value={letturaPos}
                  onChange={(e) => { letturaDirtyRef.current = true; setLetturaPos(e.target.value) }}
                  placeholder="es. 1872.78"
                  style={{ maxWidth: 160 }}
                  title="Bancomat già senza fatture emesse"
                />
              </div>
              <div className="form-group" style={{ marginBottom: 0 }}>
                <label>Preventivi NC (€)</label>
                <input
                  type="number"
                  step="0.01"
                  min="0"
                  className="form-control"
                  value={letturaNc}
                  onChange={(e) => { letturaDirtyRef.current = true; setLetturaNc(e.target.value) }}
                  placeholder="es. 538.72"
                  style={{ maxWidth: 140 }}
                  title="Preventivi / non fiscali: solo colonna NC entrata"
                />
              </div>
              <div className="form-group" style={{ marginBottom: 0 }}>
                <label>Fatture emesse (€)</label>
                <input
                  type="number"
                  step="0.01"
                  min="0"
                  className="form-control"
                  value={letturaFatture}
                  onChange={(e) => { letturaDirtyRef.current = true; setLetturaFatture(e.target.value) }}
                  placeholder="es. 143.99"
                  style={{ maxWidth: 140 }}
                  title="Importo FATTURE della lettura: non entra nel bancomat/POS di chiusura"
                />
              </div>
              <button
                type="button"
                className="btn btn-primary"
                disabled={letturaBusy || loading || saving || needsLocaleUnlock}
                onClick={handleSaveLetturaOperatore}
              >
                {letturaBusy ? 'Salvataggio…' : 'Salva lettura e allinea'}
              </button>
            </div>
            {isIsoDate(letturaDay) && letturaDay !== selectedDate ? (
              <p style={{ color: 'var(--text-muted)', fontSize: '0.82rem', margin: '0.55rem 0 0' }}>
                Correzione per <strong>{formatDate(letturaDay)}</strong> (calendario in alto: {formatDate(selectedDate)}). Al salvataggio apriamo quel giorno.
              </p>
            ) : null}
          </div>
        ) : null}

        <PrimaNotaExcelSummaryTable
          title={summaryScope === 'interval' ? 'Cassa del periodo' : 'Cassa del giorno'}
          hint={gazzaStation
            ? `Entrate, uscite e saldi cassa fisica per ${summaryPeriodLabel}. POS, Refill e coperti non muovono i contanti; il versamento banca sì (uscita).`
            : `Entrate, uscite e saldi cassa fisica per ${summaryPeriodLabel}. POS e Refill non muovono i contanti; stacker e versamento banca sì (uscite).`}
          rows={dailyCashRows}
        />

        {!summary && (
          <p className="prima-nota-riepilogo-warn" role="status">
            Riepilogo cassa dal server non disponibile: i totali vendite sopra usano i movimenti caricati per {summaryScope === 'interval' ? 'il periodo impostato' : 'il giorno selezionato'}.
          </p>
        )}
      </section>

      <section className="card">
        <h2 className="page-subheader" style={{ marginTop: 0 }}>Scarica report entrate/uscite</h2>
        <p style={{ color: 'var(--text-muted)', marginBottom: '1rem', fontSize: '0.95rem' }}>
          Esporta un file CSV con tutti i movimenti nel periodo indicato, da inviare al commercialista.
        </p>
        <form onSubmit={handleDownloadReport} className="filter-bar">
          <div className="form-group">
            <label>Data da</label>
            <input type="date" className="form-control" value={exportDateFrom} onChange={e => setExportDateFrom(e.target.value)} style={{ minWidth: 140 }} />
          </div>
          <div className="form-group">
            <label>Data a</label>
            <input type="date" className="form-control" value={exportDateTo} onChange={e => setExportDateTo(e.target.value)} style={{ minWidth: 140 }} />
          </div>
          <button type="submit" className="btn btn-primary">
            Scarica report CSV
          </button>
        </form>
      </section>

      <button type="button" className="ui-fab" onClick={scrollToNewMovement} title="Vai al form nuovo movimento">
        + Nuovo movimento
      </button>

      {drawerEntry && (
        <>
          <div className="ui-drawer-backdrop" onClick={() => setDrawerEntry(null)} aria-hidden />
          <aside className="ui-drawer" role="dialog" aria-label="Dettaglio movimento" style={{ width: isMovimentoCassetto(drawerEntry) ? 'min(560px, 100vw)' : 'min(440px, 100vw)' }}>
            <div className="ui-drawer-header">
              <div>
                <h2 className="ui-drawer-title">Movimento cassa</h2>
                <div style={{ fontSize: '0.85rem', color: 'var(--text-muted)' }}>
                  {formatDate(drawerEntry.entry_date)} {formatTime(drawerEntry.entry_date)}
                </div>
              </div>
              <button type="button" className="ui-drawer-close" onClick={() => setDrawerEntry(null)} aria-label="Chiudi">×</button>
            </div>
            <div className="ui-drawer-body">
              <p style={{ marginTop: 0 }}>
                {isNonFiscale(drawerEntry) ? (
                  <span className="badge-pn badge-pn--nf">
                    {drawerEntry.type === 'uscita' ? 'NC usc' : 'NC ent'}
                  </span>
                ) : isPos(drawerEntry) ? (
                  <span className="badge-pn badge-pn--nf">POS</span>
                ) : isRefill(drawerEntry) ? (
                  <span className="badge-pn badge-pn--nf">Refill</span>
                ) : isCoperti(drawerEntry) ? (
                  <span className="badge-pn badge-pn--nf">Coperti N</span>
                ) : isStackerSvuotamento(drawerEntry) ? (
                  <span className="badge-pn badge-pn--out">Svuotamento stacker</span>
                ) : isVersamentoBanca(drawerEntry) ? (
                  <span className="badge-pn badge-pn--out">Versamento banca</span>
                ) : drawerEntry.type === 'entrata' ? (
                  <span className="badge-pn badge-pn--in">Entrata</span>
                ) : (
                  <span className="badge-pn badge-pn--out">Uscita</span>
                )}
              </p>
              <p className="pn-amount-cell" style={{ fontSize: '1.35rem', margin: '0.5rem 0 1rem', color: isExtraCassa(drawerEntry) ? 'var(--text-muted)' : isCassaUscitaForcedConto(drawerEntry.conto) || drawerEntry.type === 'uscita' ? 'var(--danger)' : 'var(--success)' }}>
                {isCoperti(drawerEntry)
                  ? `Coperti ${Math.round(Number(drawerEntry.amount || 0)).toLocaleString('it-IT')}`
                  : `€ ${formatAmount(drawerEntry.amount)}${String(drawerEntry.note || drawerEntry.description || '').includes('[auto-chiusura]') || /\(\s*A\s*\)/.test(String(drawerEntry.description || '')) ? ' (A)' : ''}`}
              </p>
              {isMovimentoCassetto(drawerEntry) && cassettoOperazioni(drawerEntry).length > 0 && (
                <div style={{ marginBottom: '1rem' }}>
                  <p style={{ margin: '0 0 0.4rem', fontWeight: 650 }}>Operazioni del cassetto</p>
                  <ul style={{ listStyle: 'none', margin: 0, padding: 0 }}>
                    {cassettoOperazioni(drawerEntry).map((op, index) => (
                      <li key={`${op.ora}-${op.testo}-${index}`} style={{ display: 'grid', gridTemplateColumns: '1fr auto', gap: '0.35rem 0.75rem', padding: '0.45rem 0', borderTop: '1px solid var(--border, rgba(0,0,0,0.08))' }}>
                        <span>
                          <span style={{ display: 'block' }}>{op.testo}</span>
                          {(op.ora || op.verso) && (
                            <span style={{ display: 'block', fontSize: '0.8rem', color: 'var(--text-muted)' }}>
                              {[op.ora, op.verso].filter(Boolean).join(' · ')}
                            </span>
                          )}
                        </span>
                        <strong style={{ whiteSpace: 'nowrap' }}>
                          {op.importo != null && Number.isFinite(op.importo) ? `€ ${formatAmount(op.importo)}` : ''}
                        </strong>
                      </li>
                    ))}
                  </ul>
                </div>
              )}
              <dl style={{ display: 'grid', gridTemplateColumns: '120px 1fr', gap: '0.35rem 0.75rem', fontSize: '0.9rem' }}>
                <dt style={{ color: 'var(--text-muted)' }}>Descrizione</dt>
                <dd style={{ margin: 0 }}>{drawerEntry.description || '–'}</dd>
                <dt style={{ color: 'var(--text-muted)' }}>Versamento banca</dt>
                <dd style={{ margin: 0 }}>
                  {isVersamentoBanca(drawerEntry) ? `€ ${formatAmount(drawerEntry.amount)}` : '–'}
                </dd>
                <dt style={{ color: 'var(--text-muted)' }}>Rif. documento</dt>
                <dd style={{ margin: 0 }}>{drawerEntry.riferimento_documento || '–'}</dd>
                <dt style={{ color: 'var(--text-muted)' }}>Conto testuale</dt>
                <dd style={{ margin: 0 }}>{drawerEntry.conto || '–'}</dd>
                <dt style={{ color: 'var(--text-muted)' }}>Fornitore</dt>
                <dd style={{ margin: 0 }}>{supplierName(drawerEntry.supplier_id) || '–'}</dd>
                <dt style={{ color: 'var(--text-muted)' }}>Cliente</dt>
                <dd style={{ margin: 0 }}>{customerName(drawerEntry.customer_id) || '–'}</dd>
                <dt style={{ color: 'var(--text-muted)' }}>Fattura fornitore</dt>
                <dd style={{ margin: 0 }}>{drawerEntry.invoice_id != null ? linkedInvoiceLabel(drawerEntry.invoice_id) : '–'}</dd>
                <dt style={{ color: 'var(--text-muted)' }}>Consegna</dt>
                <dd style={{ margin: 0 }}>{drawerEntry.delivery_id != null ? linkedDeliveryLabel(drawerEntry.delivery_id) : '–'}</dd>
                <dt style={{ color: 'var(--text-muted)' }}>Conto</dt>
                <dd style={{ margin: 0 }}>{accountLabel(drawerEntry.account_id) || '–'}</dd>
                <dt style={{ color: 'var(--text-muted)' }}>Pagamento</dt>
                <dd style={{ margin: 0 }}>{paymentLabel(drawerEntry.payment_method_id) || '–'}</dd>
                <dt style={{ color: 'var(--text-muted)' }}>Categoria</dt>
                <dd style={{ margin: 0 }}>{categoryLabel(drawerEntry.category_id) || '–'}</dd>
                <dt style={{ color: 'var(--text-muted)' }}>Saldo cassa progressivo</dt>
                <dd style={{ margin: 0, fontWeight: 600 }}>€ {formatAmount(drawerEntry.cassaSera)}</dd>
              </dl>
              <div className="btn-group" style={{ marginTop: '1.25rem' }}>
                <button type="button" className="btn btn-primary" onClick={() => handleEdit(drawerEntry)}>Modifica</button>
                <button type="button" className="btn btn-outline-danger" onClick={() => handleDelete(drawerEntry)}>Elimina</button>
              </div>
            </div>
          </aside>
        </>
      )}
    </div>
  )
}

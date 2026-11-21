export const GESTIONALE_MENU = [
  {
    title: 'Home',
    text: 'Panoramica e analisi',
    children: [
      { title: 'Panoramica', text: 'Cruscotto del gestionale', screen: 'Dati', params: { kind: 'panoramica', title: 'Panoramica' } },
      { title: 'Analisi', text: 'Dashboard analitica', screen: 'Dati', params: { kind: 'analisi', title: 'Analisi' } },
      { title: 'Giornaliero', screen: 'Dati', params: { kind: 'giornaliero', title: 'Giornaliero' } },
      { title: 'Settimanale', screen: 'Dati', params: { kind: 'settimanale', title: 'Settimanale' } },
      { title: 'Mensile', screen: 'Dati', params: { kind: 'mensile', title: 'Mensile' } },
      { title: 'Analisi oraria', screen: 'Dati', params: { kind: 'oraria', title: 'Analisi oraria' } },
      { title: 'Pianificazione personale', screen: 'Dati', params: { kind: 'pianificazione', title: 'Pianificazione personale' } },
    ],
  },
  { title: 'Fornitori', text: 'Anagrafica fornitori', screen: 'Fornitori' },
  { title: 'Nuovo ordine', text: 'Ordini ai fornitori', screen: 'Dati', params: { kind: 'ordini', title: 'Ordini' } },
  {
    title: 'Nuova consegna',
    text: 'Consegne, magazzino e storico',
    children: [
      { title: 'Nuova consegna', screen: 'Dati', params: { kind: 'consegna', title: 'Consegne' } },
      { title: 'Trasportatori', screen: 'Dati', params: { kind: 'trasportatori', title: 'Trasportatori' } },
      { title: 'Magazzino', screen: 'Dati', params: { kind: 'magazzino', title: 'Magazzino' } },
      { title: 'Storico consegne', screen: 'Dati', params: { kind: 'storico', title: 'Storico consegne' } },
    ],
  },
  { title: 'Gestione locali', text: 'Gazza, Risacca, Mani in Pasta, Mucche', screen: 'Locali' },
  {
    title: 'Amministrazione',
    text: 'Mastrini, banca, fatture, prima nota',
    children: [
      { title: 'Dashboard', screen: 'Dati', params: { kind: 'dashboard', title: 'Dashboard' } },
      { title: 'Mastrini contabili', screen: 'Mastrini' },
      { title: 'Banca', text: 'Conti ed estratto', screen: 'Banca' },
      { title: 'Fatture fornitori', text: 'Ultime fatture registrate', screen: 'Fatture' },
      { title: 'Prima Nota', text: 'Movimenti di cassa per sede', screen: 'PrimaNota' },
      { title: 'Impostazioni', screen: 'Dati', params: { kind: 'impostazioni', title: 'Impostazioni' } },
    ],
  },
  {
    title: 'Personale',
    text: 'Dipendenti, report e stipendi',
    children: [
      { title: 'Dipendenti e turni', screen: 'Personale' },
      { title: 'Report personale', screen: 'Dati', params: { kind: 'report', title: 'Report personale' } },
      { title: 'Stipendi', text: 'Buste del mese', screen: 'Stipendi' },
      { title: 'Link operatori', screen: 'Dati', params: { kind: 'operatori', title: 'Link operatori' } },
      { title: 'Link codici', screen: 'Dati', params: { kind: 'codici', title: 'Link codici' } },
    ],
  },
  { title: 'Assistenza tecnici', text: 'Interventi tecnici', screen: 'Dati', params: { kind: 'tecnici', title: 'Assistenza tecnici' } },
  { title: 'VNE', text: 'Casse automatiche', screen: 'Dati', params: { kind: 'vne', title: 'VNE' } },
]

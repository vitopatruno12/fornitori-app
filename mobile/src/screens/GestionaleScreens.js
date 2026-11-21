import { ScrollView, StyleSheet, Text, View } from 'react-native'
import { Card } from '../components/ui'
import { colors, space } from '../theme'

const LOCALI = [
  { id: 'gazza', label: 'Gazza Ladra', kind: 'Ristorante', note: 'Sala e coperti attivi.', ready: true },
  { id: 'risacca', label: 'La Risacca', kind: 'Bar / locale', note: 'Sala non ancora attiva.', ready: false },
  { id: 'mani', label: 'Mani in Pasta', kind: 'Abba e Zanardelli', note: 'Sala dedicata in seguito.', ready: false },
  { id: 'mucche', label: 'Le Mucche Volanti', kind: 'Locale', note: 'Sala non ancora attiva.', ready: false },
]

export function openGestionaleItem(navigation, item) {
  if (item.children) {
    navigation.push('Menu', { title: item.title, items: item.children })
    return
  }
  if (item.screen) navigation.navigate(item.screen, item.params)
}

export function MenuScreen({ route, navigation }) {
  const items = route.params?.items || []
  return (
    <ScrollView style={styles.screen} contentContainerStyle={styles.body}>
      {items.map((item) => (
        <Card key={item.title} onPress={() => openGestionaleItem(navigation, item)}>
          <Text style={styles.title}>{item.title}</Text>
          {item.text ? <Text style={styles.text}>{item.text}</Text> : null}
        </Card>
      ))}
    </ScrollView>
  )
}

export function SezioneScreen({ route }) {
  const title = route.params?.title || 'Sezione'
  const text = route.params?.text || ''
  return (
    <View style={styles.page}>
      <Text style={styles.pageTitle}>{title}</Text>
      <Text style={styles.text}>{text}</Text>
      <Text style={styles.text}>Questa è una voce del gestionale grande, non della postazione.</Text>
    </View>
  )
}

export function LocaliScreen({ navigation }) {
  return (
    <ScrollView style={styles.screen} contentContainerStyle={styles.body}>
      {LOCALI.map((locale) => (
        <Card
          key={locale.id}
          onPress={locale.ready ? () => navigation.navigate('Sala', { stationId: 'gazza' }) : undefined}
        >
          <Text style={styles.title}>{locale.label}</Text>
          <Text style={styles.text}>{locale.kind}</Text>
          <Text style={styles.text}>{locale.note}</Text>
        </Card>
      ))}
    </ScrollView>
  )
}

const styles = StyleSheet.create({
  screen: { flex: 1, backgroundColor: colors.bg },
  body: { padding: space.md, paddingBottom: space.lg },
  page: { flex: 1, backgroundColor: colors.bg, padding: space.lg },
  pageTitle: { color: colors.text, fontSize: 24, fontWeight: '800', marginBottom: space.sm },
  title: { color: colors.text, fontSize: 18, fontWeight: '800' },
  text: { color: colors.muted, marginTop: 4 },
})

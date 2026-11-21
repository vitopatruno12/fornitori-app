import { ScrollView, StyleSheet, Text, View } from 'react-native'
import { Banner } from '../components/Banner'
import { Card } from '../components/ui'
import { GESTIONALE_MENU } from '../gestionaleMenu'
import { openGestionaleItem } from './GestionaleScreens'
import { useSession } from '../session'
import { colors, space } from '../theme'

const STATION = [
  { id: 'Sala', title: 'Gestione sala', text: 'Tavoli, conti e pagato', gazzaOnly: true },
  { id: 'PrimaNota', title: 'Prima nota', text: 'Entrate, uscite e coperti' },
  { id: 'Personale', title: 'Personale', text: 'Dipendenti e turni della settimana' },
  { id: 'Stipendi', title: 'Stipendi', text: 'Busta, fuori e saldo del mese' },
]

export default function HomeScreen({ navigation }) {
  const { home, station, openGestionale, openStation, signOut } = useSession()
  const gestionale = home !== 'station'
  const links = gestionale ? GESTIONALE_MENU : STATION.filter((item) => !item.gazzaOnly || station?.sala)

  return (
    <View style={styles.screen}>
      <Banner
        kicker={gestionale ? 'Gestionale' : 'Postazione operativa'}
        title={gestionale ? 'Atlas' : station?.label || 'Scegli la sede'}
        onGestionale={openGestionale}
        onStation={openStation}
        onSignOut={signOut}
      />
      <ScrollView contentContainerStyle={styles.body}>
        {links.map((item) => (
          <Card
            key={item.title || item.id}
            onPress={() => (gestionale ? openGestionaleItem(navigation, item) : navigation.navigate(item.id, item.params))}
          >
            <Text style={styles.cardTitle}>{item.title}</Text>
            {item.text ? <Text style={styles.cardText}>{item.text}</Text> : null}
          </Card>
        ))}
      </ScrollView>
    </View>
  )
}

const styles = StyleSheet.create({
  screen: { flex: 1, backgroundColor: colors.bg },
  body: { padding: space.md, paddingBottom: space.lg },
  cardTitle: { color: colors.text, fontSize: 18, fontWeight: '800' },
  cardText: { color: colors.muted, marginTop: 4 },
})

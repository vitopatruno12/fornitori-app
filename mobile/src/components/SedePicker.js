import { StyleSheet, Text, View } from 'react-native'
import { STATIONS } from '../stations'
import { Card } from './ui'
import { colors, space } from '../theme'

export function SedePicker({ title, onPick }) {
  return (
    <View style={styles.wrap}>
      <Text style={styles.title}>{title}</Text>
      {STATIONS.map((station) => (
        <Card key={station.id} onPress={() => onPick(station.id)}>
          <Text style={styles.name}>{station.label}</Text>
        </Card>
      ))}
    </View>
  )
}

const styles = StyleSheet.create({
  wrap: { flex: 1, backgroundColor: colors.bg, padding: space.md },
  title: { color: colors.text, fontSize: 18, fontWeight: '800', marginBottom: space.md },
  name: { color: colors.text, fontSize: 16, fontWeight: '700' },
})

import { useState } from 'react'
import { Modal, Pressable, StyleSheet, Text, View } from 'react-native'
import { STATIONS } from '../stations'
import { colors, space } from '../theme'

export function Banner({ kicker, title, onGestionale, onStation, onSignOut }) {
  const [open, setOpen] = useState(false)

  function choose(action) {
    setOpen(false)
    action?.()
  }

  return (
    <View style={styles.hero}>
      <View style={styles.row}>
        <View style={styles.titles}>
          <Text style={styles.kicker}>{kicker}</Text>
          <Text style={styles.title}>{title}</Text>
        </View>
        <Pressable onPress={() => setOpen(true)} accessibilityLabel="Apri menu" style={styles.burger}>
          <Text style={styles.burgerIcon}>☰</Text>
        </Pressable>
      </View>
      <Modal visible={open} transparent animationType="fade" onRequestClose={() => setOpen(false)}>
        <Pressable style={styles.backdrop} onPress={() => setOpen(false)}>
          <Pressable style={styles.sheet} onPress={() => {}}>
            <Text style={styles.sheetTitle}>Apri</Text>
            <Pressable onPress={() => choose(onGestionale)} style={styles.item}>
              <Text style={styles.itemText}>Gestionale</Text>
            </Pressable>
            <Text style={styles.group}>Postazione operativa</Text>
            {STATIONS.map((station) => (
              <Pressable key={station.id} onPress={() => choose(() => onStation(station.id))} style={styles.item}>
                <Text style={styles.itemText}>{station.label}</Text>
              </Pressable>
            ))}
            {onSignOut ? (
              <Pressable onPress={() => choose(onSignOut)} style={styles.item}>
                <Text style={styles.signOut}>Esci</Text>
              </Pressable>
            ) : null}
          </Pressable>
        </Pressable>
      </Modal>
    </View>
  )
}

const styles = StyleSheet.create({
  hero: { backgroundColor: colors.header, paddingTop: 58, paddingBottom: 22, paddingHorizontal: space.lg },
  row: { flexDirection: 'row', alignItems: 'center', gap: 12 },
  titles: { flex: 1 },
  kicker: { color: '#D5E7E6', fontSize: 13, fontWeight: '600' },
  title: { color: '#fff', fontSize: 26, fontWeight: '800', marginTop: 4 },
  burger: { width: 44, height: 44, alignItems: 'center', justifyContent: 'center' },
  burgerIcon: { color: '#fff', fontSize: 28, lineHeight: 30 },
  backdrop: { flex: 1, backgroundColor: 'rgba(18, 32, 40, 0.45)', justifyContent: 'flex-start' },
  sheet: { marginTop: 108, marginHorizontal: space.md, backgroundColor: colors.card, borderRadius: 16, paddingVertical: 8 },
  sheetTitle: { color: colors.muted, fontWeight: '700', paddingHorizontal: space.md, paddingTop: 8, paddingBottom: 4 },
  group: { color: colors.muted, fontSize: 12, fontWeight: '700', paddingHorizontal: space.md, paddingTop: 10 },
  item: { paddingHorizontal: space.md, paddingVertical: 12 },
  itemText: { color: colors.text, fontSize: 16, fontWeight: '700' },
  signOut: { color: colors.danger, fontSize: 16, fontWeight: '700' },
})

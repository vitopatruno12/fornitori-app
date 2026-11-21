import { FlatList, Pressable, StyleSheet, Text, View } from 'react-native'
import { Notice } from './ui'
import { colors, space } from '../theme'

export function RecordList({ rows, error, hint, onRefresh, onPressItem, empty = 'Nessun dato.', header }) {
  return (
    <FlatList
      style={styles.screen}
      contentContainerStyle={styles.list}
      data={rows}
      keyExtractor={(item, index) => String(item.id ?? index)}
      onRefresh={onRefresh}
      refreshing={false}
      ListHeaderComponent={
        <View>
          {header}
          <Notice>{error}</Notice>
          {hint ? <Text style={styles.hint}>{hint}</Text> : null}
        </View>
      }
      ListEmptyComponent={<Text style={styles.empty}>{empty}</Text>}
      renderItem={({ item }) => {
        const body = (
          <View style={styles.card}>
            <View style={styles.top}>
              <Text style={styles.title}>{item.title}</Text>
              {item.extra ? <Text style={styles.extra}>{item.extra}</Text> : null}
            </View>
            {item.meta ? <Text style={styles.meta}>{item.meta}</Text> : null}
            {item.state ? <Text style={styles.state}>{item.state}</Text> : null}
          </View>
        )
        if (!onPressItem) return body
        return (
          <Pressable style={styles.press} onPress={() => onPressItem(item)}>
            {body}
          </Pressable>
        )
      }}
    />
  )
}

const styles = StyleSheet.create({
  screen: { flex: 1, backgroundColor: colors.bg },
  press: { width: '100%' },
  list: { padding: space.md, paddingBottom: space.lg },
  hint: { color: colors.muted, marginBottom: space.sm },
  card: {
    backgroundColor: colors.card,
    borderRadius: 14,
    padding: space.md,
    marginBottom: space.sm,
    borderWidth: 1,
    borderColor: colors.line,
  },
  top: { flexDirection: 'row', justifyContent: 'space-between', gap: 12 },
  title: { color: colors.text, fontWeight: '800', fontSize: 16, flex: 1 },
  extra: { color: colors.text, fontWeight: '800' },
  meta: { color: colors.muted, marginTop: 4 },
  state: { color: colors.accent, marginTop: 6, fontWeight: '700' },
  empty: { color: colors.muted },
})

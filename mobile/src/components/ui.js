import { Pressable, StyleSheet, Text, TextInput, View } from 'react-native'
import { colors, space } from '../theme'

export function Field({ label, value, onChangeText, secureTextEntry, keyboardType, placeholder }) {
  return (
    <View style={styles.field}>
      <Text style={styles.label}>{label}</Text>
      <TextInput
        value={value}
        onChangeText={onChangeText}
        secureTextEntry={secureTextEntry}
        keyboardType={keyboardType}
        placeholder={placeholder}
        placeholderTextColor={colors.muted}
        autoCapitalize="none"
        autoCorrect={false}
        style={styles.input}
      />
    </View>
  )
}

export function Button({ label, onPress, tone = 'primary', disabled }) {
  return (
    <Pressable
      onPress={onPress}
      disabled={disabled}
      style={({ pressed }) => [
        styles.button,
        tone === 'ghost' && styles.buttonGhost,
        tone === 'danger' && styles.buttonDanger,
        disabled && styles.buttonDisabled,
        pressed && !disabled && styles.pressed,
      ]}
    >
      <Text style={[styles.buttonText, tone === 'ghost' && styles.buttonTextGhost]}>{label}</Text>
    </Pressable>
  )
}

export function Notice({ children, tone = 'danger' }) {
  if (!children) return null
  return (
    <Text style={[styles.notice, tone === 'ok' && styles.noticeOk]}>{children}</Text>
  )
}

export function Card({ children, onPress }) {
  const body = <View style={styles.card}>{children}</View>
  if (!onPress) return body
  return (
    <Pressable onPress={onPress} style={({ pressed }) => [styles.press, pressed && styles.pressed]}>
      {body}
    </Pressable>
  )
}

const styles = StyleSheet.create({
  field: { marginBottom: space.md },
  label: { color: colors.muted, fontSize: 13, marginBottom: 6, fontWeight: '600' },
  input: {
    backgroundColor: colors.card,
    borderWidth: 1,
    borderColor: colors.line,
    borderRadius: 12,
    paddingHorizontal: 14,
    paddingVertical: 12,
    fontSize: 16,
    color: colors.text,
  },
  button: {
    backgroundColor: colors.accent,
    borderRadius: 14,
    paddingVertical: 14,
    alignItems: 'center',
    marginTop: space.sm,
  },
  buttonGhost: { backgroundColor: colors.card, borderWidth: 1, borderColor: colors.line },
  buttonDanger: { backgroundColor: colors.danger },
  buttonDisabled: { opacity: 0.5 },
  buttonText: { color: '#fff', fontSize: 16, fontWeight: '700' },
  buttonTextGhost: { color: colors.text },
  press: { width: '100%' },
  pressed: { opacity: 0.85 },
  notice: { color: colors.danger, marginBottom: space.sm, fontSize: 14 },
  noticeOk: { color: colors.ok },
  card: {
    backgroundColor: colors.card,
    borderRadius: 16,
    padding: space.md,
    marginBottom: space.sm,
    borderWidth: 1,
    borderColor: colors.line,
  },
})

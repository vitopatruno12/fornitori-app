import { useState } from 'react'
import { KeyboardAvoidingView, Platform, StyleSheet, View } from 'react-native'
import { matchLogin } from '../auth'
import { Banner } from '../components/Banner'
import { Button, Field, Notice } from '../components/ui'
import { useSession } from '../session'
import { colors, space } from '../theme'

export default function LoginScreen() {
  const { signIn } = useSession()
  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [door, setDoor] = useState('gestionale')

  async function onSubmit() {
    setError('')
    const result = matchLogin(username, password)
    if (!result) {
      setError('Email o password non riconosciuti.')
      return
    }
    setBusy(true)
    try {
      await signIn(result)
    } catch (err) {
      setError(err?.message || 'Accesso non riuscito')
    } finally {
      setBusy(false)
    }
  }

  return (
    <KeyboardAvoidingView style={styles.screen} behavior={Platform.OS === 'ios' ? 'padding' : undefined}>
      <Banner
        kicker="ATLAS"
        title={door === 'gestionale' ? 'Gestionale' : 'Postazione operativa'}
        onGestionale={() => setDoor('gestionale')}
        onStation={() => setDoor('station')}
      />
      <View style={styles.form}>
        <Notice>{error}</Notice>
        <Field label="Email" value={username} onChangeText={setUsername} keyboardType="email-address" placeholder="Email" />
        <Field label="Password" value={password} onChangeText={setPassword} secureTextEntry placeholder="Password" />
        <Button label={busy ? 'Accesso…' : 'Entra'} onPress={onSubmit} disabled={busy} />
      </View>
    </KeyboardAvoidingView>
  )
}

const styles = StyleSheet.create({
  screen: { flex: 1, backgroundColor: colors.bg },
  form: { padding: space.lg },
})

import { NavigationContainer } from '@react-navigation/native'
import { createNativeStackNavigator } from '@react-navigation/native-stack'
import { ActivityIndicator, StyleSheet, View } from 'react-native'
import { SafeAreaProvider } from 'react-native-safe-area-context'
import { StatusBar } from 'expo-status-bar'
import BancaScreen, { EstrattoScreen } from './src/screens/BancaScreen'
import DatiScreen from './src/screens/DatiScreen'
import { LocaliScreen, MenuScreen } from './src/screens/GestionaleScreens'
import MastriniScreen from './src/screens/MastriniScreen'
import FattureScreen from './src/screens/FattureScreen'
import FornitoriScreen from './src/screens/FornitoriScreen'
import HomeScreen from './src/screens/HomeScreen'
import LoginScreen from './src/screens/LoginScreen'
import PersonaleScreen from './src/screens/PersonaleScreen'
import PrimaNotaScreen from './src/screens/PrimaNotaScreen'
import SalaScreen from './src/screens/SalaScreen'
import StipendiScreen from './src/screens/StipendiScreen'
import { SessionProvider, useSession } from './src/session'
import { colors } from './src/theme'

const Stack = createNativeStackNavigator()

const screenOptions = {
  headerStyle: { backgroundColor: colors.header },
  headerTintColor: '#fff',
  headerTitleStyle: { fontWeight: '700' },
  contentStyle: { backgroundColor: colors.bg },
}

function Root() {
  const { ready, signedIn } = useSession()
  if (!ready) {
    return (
      <View style={styles.boot}>
        <ActivityIndicator color={colors.accent} />
      </View>
    )
  }
  return (
    <Stack.Navigator screenOptions={screenOptions}>
      {signedIn ? (
        <>
          <Stack.Screen name="Home" component={HomeScreen} options={{ title: 'Atlas', headerShown: false }} />
          <Stack.Screen name="Menu" component={MenuScreen} options={({ route }) => ({ title: route.params?.title || 'Menu' })} />
          <Stack.Screen name="Dati" component={DatiScreen} options={({ route }) => ({ title: route.params?.title || 'Dati' })} />
          <Stack.Screen name="Banca" component={BancaScreen} options={{ title: 'Banca' }} />
          <Stack.Screen name="Estratto" component={EstrattoScreen} options={({ route }) => ({ title: route.params?.title || 'Estratto' })} />
          <Stack.Screen name="Mastrini" component={MastriniScreen} options={{ title: 'Mastrini contabili' }} />
          <Stack.Screen name="Locali" component={LocaliScreen} options={{ title: 'Gestione locali' }} />
          <Stack.Screen name="Fornitori" component={FornitoriScreen} options={{ title: 'Fornitori' }} />
          <Stack.Screen name="Fatture" component={FattureScreen} options={{ title: 'Fatture' }} />
          <Stack.Screen name="Sala" component={SalaScreen} options={{ title: 'Gestione sala' }} />
          <Stack.Screen name="PrimaNota" component={PrimaNotaScreen} options={{ title: 'Prima nota' }} />
          <Stack.Screen name="Personale" component={PersonaleScreen} options={{ title: 'Personale' }} />
          <Stack.Screen name="Stipendi" component={StipendiScreen} options={{ title: 'Stipendi' }} />
        </>
      ) : (
        <Stack.Screen name="Login" component={LoginScreen} options={{ headerShown: false }} />
      )}
    </Stack.Navigator>
  )
}

export default function App() {
  return (
    <SafeAreaProvider>
      <SessionProvider>
        <NavigationContainer>
          <StatusBar style="light" />
          <Root />
        </NavigationContainer>
      </SessionProvider>
    </SafeAreaProvider>
  )
}

const styles = StyleSheet.create({
  boot: { flex: 1, alignItems: 'center', justifyContent: 'center', backgroundColor: colors.bg },
})

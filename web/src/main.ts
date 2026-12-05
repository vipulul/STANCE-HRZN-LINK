import { createApp } from 'vue'
import '@fontsource/jetbrains-mono/400.css'
import '@fontsource/jetbrains-mono/500.css'
import '@fontsource/jetbrains-mono/600.css'
import '@fontsource/jetbrains-mono/700.css'
import '@fontsource/jetbrains-mono/800.css'
import './style.css'
import App from './App.vue'

if (typeof document !== 'undefined' && document.fonts) {
  void Promise.all(
    ['400', '500', '600', '700', '800'].map((w) =>
      document.fonts.load(`${w} 16px "JetBrains Mono"`),
    ),
  ).catch(() => {})
}

createApp(App).mount('#app')

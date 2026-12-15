import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
// The interface's fonts, served by Octopus itself (tokens.css names them).
// They used to come from Google Fonts, which mainland China cannot reach: the
// page there waited on a request that never finished, and its Chinese text
// never got its font. Each face is split by unicode-range, so a browser
// fetches only the pieces for the characters a page shows.
import '@fontsource/hanken-grotesk/400.css'
import '@fontsource/hanken-grotesk/500.css'
import '@fontsource/hanken-grotesk/600.css'
import '@fontsource/hanken-grotesk/700.css'
import '@fontsource/ibm-plex-mono/400.css'
import '@fontsource/ibm-plex-mono/500.css'
import '@fontsource/ibm-plex-mono/600.css'
// Chinese in two weights: its declarations are most of the stylesheet's
// weight (101 ranges per weight), and a 500 asked of it falls back to 400.
import '@fontsource/noto-sans-sc/400.css'
import '@fontsource/noto-sans-sc/700.css'
import './styles/tokens.css'
import './index.css'
import App from './App.tsx'
import { AppCrashed } from './components/Crashed'
import { ErrorBoundary } from './components/ErrorBoundary'
import { preventAutoZoom } from './lib/noAutoZoom'

preventAutoZoom()

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <ErrorBoundary label="Octopus" fallback={(error) => <AppCrashed error={error} />}>
      <App />
    </ErrorBoundary>
  </StrictMode>,
)

/**
 * Capture entry: a new chat's start screen with the `first_run_cards` preview
 * on. Mounts the REAL WelcomeView; Crew serves no suggestions, so the three
 * first-run cards show. Every `/api/*` read is answered locally.
 *
 * - ?scene=more   "Show more ideas" pressed: three more cards below.
 * - ?scene=phone  the same page in a 390px-wide frame.
 * ?theme=dark|light
 */
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { Provider } from 'react-redux'
import { MemoryRouter } from 'react-router-dom'

import { initI18n } from '../src/i18n/all'
import { store } from '../src/store'
import { ThemeProvider } from '../src/hooks/useTheme'
import { api } from '../src/api/client'
import WelcomeView from '../src/components/WelcomeView'
import { PREVIEW_FIRST_RUN_CARDS } from '../src/utils/previewFlags'
import '../src/index.css'

const params = new URLSearchParams(location.search)
const theme = params.get('theme') === 'light' ? 'light' : 'dark'
localStorage.setItem('mc-theme', theme)
localStorage.setItem('mc-color-theme', 'kiro')
localStorage.setItem(PREVIEW_FIRST_RUN_CARDS, '1')
document.documentElement.setAttribute('data-theme', theme === 'light' ? 'kiro-light' : 'kiro-dark')

const realFetch = globalThis.fetch.bind(globalThis)
globalThis.fetch = ((input: RequestInfo | URL, init?: RequestInit) => {
  const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
  if (new URL(url, location.href).pathname.startsWith('/api/')) {
    return Promise.resolve(new Response('{}', { status: 200, headers: { 'content-type': 'application/json' } }))
  }
  return realFetch(input, init)
}) as typeof globalThis.fetch
Object.assign(api, { suggestions: async () => ({ suggestions: [], generated_at: 1, stale: false }) })

await initI18n()

createRoot(document.getElementById('root')!).render(
  <Provider store={store}><MemoryRouter><QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <ThemeProvider>
      {params.get('scene') === 'phone' ? (
        // A frame has its own viewport, so the page inside lays out at phone width.
        <iframe title="phone" src={`first-run-cards.html?theme=${theme}`} className="block mx-auto w-[390px] h-[760px] border border-border" data-capture-root />
      ) : (
        <div className="h-screen bg-bg text-text flex flex-col px-4" data-capture-root>
          <WelcomeView setInput={() => {}} onSend={() => {}} chatKey="capture" />
        </div>
      )}
    </ThemeProvider>
  </QueryClientProvider></MemoryRouter></Provider>,
)

if (params.get('scene') === 'more') {
  const press = () => {
    const button = document.querySelector<HTMLButtonElement>('[data-testid="show-more-ideas"]')
    if (button) button.click()
    else requestAnimationFrame(press)
  }
  press()
}

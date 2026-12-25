import { useEffect, useState } from 'react'

export type Theme = 'light' | 'dark'

const storageKey = 'ai-council-theme'

export function getInitialTheme(): Theme {
  try {
    const saved = window.localStorage.getItem(storageKey)
    if (saved === 'light' || saved === 'dark') return saved
  } catch {
    // Ignore storage access errors and fall back to system preference.
  }
  if (typeof window !== 'undefined' && window.matchMedia?.('(prefers-color-scheme: dark)').matches) {
    return 'dark'
  }
  return 'light'
}

export function useTheme() {
  const [theme, setTheme] = useState<Theme>(getInitialTheme)

  useEffect(() => {
    document.documentElement.dataset.theme = theme
  }, [theme])

  function toggleTheme() {
    setTheme((current) => {
      const next: Theme = current === 'dark' ? 'light' : 'dark'
      try {
        window.localStorage.setItem(storageKey, next)
      } catch {
        // Ignore storage errors while still updating live state.
      }
      return next
    })
  }

  return { theme, toggleTheme }
}

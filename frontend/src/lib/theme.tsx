import React, { createContext, useCallback, useContext, useEffect, useMemo, useState } from 'react';

export type ShareHouseTheme = 'calm' | 'pipboy-green' | 'pipboy-amber';

interface ThemeContextValue {
  theme: ShareHouseTheme;
  isPipBoy: boolean;
  setTheme: (next: ShareHouseTheme) => void;
}

const STORAGE_KEY = 'sh_theme';
const ThemeContext = createContext<ThemeContextValue>({
  theme: 'calm',
  isPipBoy: false,
  setTheme: () => {},
});

function readStoredTheme(): ShareHouseTheme {
  if (typeof window === 'undefined') return 'calm';
  try {
    const val = window.localStorage.getItem(STORAGE_KEY);
    if (val === 'pipboy-green' || val === 'pipboy-amber' || val === 'calm') {
      return val;
    }
  } catch {
    // ignore storage errors
  }
  return 'calm';
}

export function ThemeProvider({ children }: { children: React.ReactNode }) {
  const [theme, setThemeState] = useState<ShareHouseTheme>(readStoredTheme);

  useEffect(() => {
    document.documentElement.dataset.theme = theme;
    const metaTheme = document.querySelector('meta[name="theme-color"]');
    if (metaTheme) {
      metaTheme.setAttribute(
        'content',
        theme === 'pipboy-green' ? '#071107' : theme === 'pipboy-amber' ? '#120c04' : '#0f766e'
      );
    }
    try {
      window.localStorage.setItem(STORAGE_KEY, theme);
    } catch {
      // ignore
    }
  }, [theme]);

  const setTheme = useCallback((next: ShareHouseTheme) => {
    setThemeState(next);
  }, []);

  const value = useMemo<ThemeContextValue>(
    () => ({
      theme,
      isPipBoy: theme === 'pipboy-green' || theme === 'pipboy-amber',
      setTheme,
    }),
    [theme, setTheme]
  );

  return <ThemeContext.Provider value={value}>{children}</ThemeContext.Provider>;
}

export function useTheme(): ThemeContextValue {
  return useContext(ThemeContext);
}

import { useCallback, useEffect, useState } from 'react';
import { BrowserRouter, Navigate, Route, Routes, useSearchParams } from 'react-router-dom';
import {
  ApiClientError,
  apiFetch,
  flushOutboxMutations,
  getIngressBasePath,
  listOutboxMutations,
  setCsrfToken,
} from './lib/ingress';
import { ThemeProvider } from './lib/theme';
import type { AuthMeResponse, HouseSettings } from './lib/types';
import { NavShell } from './components/NavShell';
import { HomePage } from './pages/HomePage';
import { OnboardingWizardPage } from './pages/OnboardingWizardPage';
import { BillsPage } from './pages/BillsPage';
import { BankingPage } from './pages/BankingPage';
import { SettlementsPage } from './pages/SettlementsPage';
import { ChoresPage } from './pages/ChoresPage';
import { SuppliesPage } from './pages/SuppliesPage';
import { HouseHubPage } from './pages/HouseHubPage';
import { SettingsPage } from './pages/SettingsPage';
import { KioskPage } from './pages/KioskPage';
import { PortalAuthPage } from './pages/PortalAuthPage';

function InviteRouteWrapper({ onClaimed }: { onClaimed: (me: AuthMeResponse) => void }) {
  const [params] = useSearchParams();
  return (
    <PortalAuthPage
      mode="invite"
      initialToken={params.get('token') ?? ''}
      onAuthenticated={onClaimed}
    />
  );
}

function AppShell() {
  const [me, setMe] = useState<AuthMeResponse | null>(null);
  const [house, setHouse] = useState<HouseSettings | null>(null);
  const [loading, setLoading] = useState(true);
  const [needsBootstrap, setNeedsBootstrap] = useState(false);
  const [needsPortalLogin, setNeedsPortalLogin] = useState(false);
  const [unmappedIngress, setUnmappedIngress] = useState(false);
  const [authError, setAuthError] = useState<string | null>(null);
  const [outboxCount, setOutboxCount] = useState(0);
  const [isOnline, setIsOnline] = useState(
    typeof navigator !== 'undefined' ? navigator.onLine : true
  );

  const refreshOutbox = useCallback(async () => {
    const items = await listOutboxMutations();
    setOutboxCount(items.length);
  }, []);

  const syncOutbox = useCallback(async () => {
    await flushOutboxMutations();
    await refreshOutbox();
  }, [refreshOutbox]);

  useEffect(() => {
    const onOnline = () => {
      setIsOnline(true);
      syncOutbox();
    };
    const onOffline = () => setIsOnline(false);
    window.addEventListener('online', onOnline);
    window.addEventListener('offline', onOffline);
    refreshOutbox();
    return () => {
      window.removeEventListener('online', onOnline);
      window.removeEventListener('offline', onOffline);
    };
  }, [refreshOutbox, syncOutbox]);

  const loadSession = useCallback(async () => {
    setLoading(true);
    setAuthError(null);
    setNeedsBootstrap(false);
    setNeedsPortalLogin(false);
    setUnmappedIngress(false);
    try {
      const authMe = await apiFetch<AuthMeResponse>('/api/v1/auth/me');
      setCsrfToken(authMe.csrf_token);
      setMe(authMe);
      try {
        const hs = await apiFetch<HouseSettings>('/api/v1/house');
        setHouse(hs);
      } catch {
        // Former tenants or guests may receive limited/forbidden on /house
      }
    } catch (err: unknown) {
      setMe(null);
      const isIngress = Boolean(getIngressBasePath());
      if (err instanceof ApiClientError) {
        if (isIngress) {
          if (err.errorCode === 'resident_not_linked') {
            // Listener A (:8099): first-boot bootstrap or unmapped HA user requiring invite claim
            setNeedsBootstrap(true);
            setUnmappedIngress(true);
          } else {
            setAuthError(err.message);
          }
        } else if (err.status === 401 || err.errorCode === 'resident_not_linked') {
          // Listener B (:8098): external portal login
          setNeedsPortalLogin(true);
        } else {
          setAuthError(err.message);
        }
      } else {
        setAuthError(err instanceof Error ? err.message : 'Unable to connect to ShareHouse API.');
      }
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    loadSession();
  }, [loadSession]);

  return (
    <Routes>
      <Route path="/kiosk" element={<KioskPage />} />
      <Route
        path="/invite"
        element={
          <InviteRouteWrapper
            onClaimed={(authMe) => {
              setMe(authMe);
              loadSession();
            }}
          />
        }
      />
      <Route
        path="*"
        element={
          loading ? (
            <div className="min-h-screen flex items-center justify-center text-sm">
              Loading ShareHouse...
            </div>
          ) : needsPortalLogin ? (
            <PortalAuthPage
              mode="login"
              onAuthenticated={(authMe) => {
                setMe(authMe);
                setNeedsPortalLogin(false);
                loadSession();
              }}
            />
          ) : needsBootstrap && !me ? (
            <div className="p-4 space-y-6">
              {unmappedIngress && (
                <div className="max-w-3xl mx-auto space-y-4">
                  <OnboardingWizardPage isBootstrap onCompleted={loadSession} />
                  <div className="sh-card p-4 text-xs" style={{ color: 'var(--sh-text-muted)' }}>
                    Already initialized by another head tenant? Claim your single-use invite link instead:
                    <div className="mt-2">
                      <PortalAuthPage mode="invite" onAuthenticated={loadSession} />
                    </div>
                  </div>
                </div>
              )}
            </div>
          ) : !me ? (
            <div className="min-h-screen flex items-center justify-center p-4">
              <div className="sh-card p-6 max-w-md space-y-3 text-sm">
                <div className="font-bold">Access Restricted</div>
                <p style={{ color: 'var(--sh-text-muted)' }}>{authError ?? 'Authentication required.'}</p>
                <button type="button" onClick={loadSession} className="sh-btn-primary px-4 py-2 text-xs">
                  Retry
                </button>
              </div>
            </div>
          ) : (
            <NavShell
              me={me}
              house={house}
              outboxCount={outboxCount}
              isOnline={isOnline}
              onSyncOutbox={syncOutbox}
              onLoggedOut={() => {
                setMe(null);
                setNeedsPortalLogin(true);
              }}
            >
              <Routes>
                <Route path="/" element={<HomePage me={me} house={house} />} />
                <Route
                  path="/onboarding"
                  element={<OnboardingWizardPage isBootstrap={false} onCompleted={loadSession} />}
                />
                <Route path="/bills" element={<BillsPage me={me} house={house} />} />
                <Route path="/banking" element={<BankingPage me={me} house={house} />} />
                <Route path="/settlements" element={<SettlementsPage me={me} house={house} />} />
                <Route path="/chores" element={<ChoresPage me={me} />} />
                <Route path="/supplies" element={<SuppliesPage me={me} house={house} />} />
                <Route path="/house" element={<HouseHubPage me={me} house={house} />} />
                <Route
                  path="/settings"
                  element={<SettingsPage me={me} house={house} onHouseUpdated={loadSession} />}
                />
                <Route path="*" element={<Navigate to="/" replace />} />
              </Routes>
            </NavShell>
          )
        }
      />
    </Routes>
  );
}

export function App() {
  const basename = getIngressBasePath() || undefined;
  return (
    <ThemeProvider>
      <BrowserRouter basename={basename}>
        <AppShell />
      </BrowserRouter>
    </ThemeProvider>
  );
}

export default App;

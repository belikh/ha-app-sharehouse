import React from 'react';
import { Link, NavLink } from 'react-router-dom';
import {
  Home,
  Receipt,
  CheckSquare,
  ShoppingCart,
  Building2,
  Landmark,
  Scale,
  Settings,
  Monitor,
  Palette,
  RefreshCw,
  LogOut,
  WifiOff,
} from 'lucide-react';
import { useTheme, type ShareHouseTheme } from '../lib/theme';
import type { AuthMeResponse, HouseSettings } from '../lib/types';
import { apiFetch } from '../lib/ingress';

interface NavShellProps {
  me: AuthMeResponse;
  house: HouseSettings | null;
  outboxCount: number;
  isOnline: boolean;
  onSyncOutbox: () => void;
  onLoggedOut: () => void;
  children: React.ReactNode;
}

export function NavShell({
  me,
  house,
  outboxCount,
  isOnline,
  onSyncOutbox,
  onLoggedOut,
  children,
}: NavShellProps) {
  const { theme, setTheme } = useTheme();
  const isAdmin = me.role === 'admin';
  const isGuest = me.role === 'guest';
  const isFormer = me.role === 'former_tenant';

  const cycleTheme = () => {
    const order: ShareHouseTheme[] = ['calm', 'pipboy-green', 'pipboy-amber'];
    const idx = order.indexOf(theme);
    setTheme(order[(idx + 1) % order.length]);
  };

  const handleLogout = async () => {
    try {
      await apiFetch('/api/v1/auth/logout', { method: 'POST' });
    } catch {
      // ignore if ingress
    }
    onLoggedOut();
  };

  const primaryTabs = [
    { to: '/', label: 'Home', icon: Home, show: true },
    { to: '/bills', label: 'Bills', icon: Receipt, show: !isGuest },
    { to: '/chores', label: 'Chores', icon: CheckSquare, show: !isFormer },
    { to: '/supplies', label: 'Supplies', icon: ShoppingCart, show: !isFormer },
    { to: '/house', label: 'House', icon: Building2, show: !isFormer },
  ].filter((t) => t.show);

  const secondaryLinks = [
    { to: '/banking', label: 'Banking', icon: Landmark, show: isAdmin || me.role === 'member' },
    { to: '/settlements', label: 'Settlements', icon: Scale, show: !isGuest },
    { to: '/kiosk', label: 'Kiosk View', icon: Monitor, show: isAdmin || me.role === 'member' },
    { to: '/settings', label: 'Settings', icon: Settings, show: isAdmin },
  ].filter((t) => t.show);

  return (
    <div className="min-h-screen flex flex-col md:flex-row sh-crt-flicker">
      <div className="sh-crt-scanlines" aria-hidden="true" />

      {/* Desktop / Tablet Left Navigation Rail: collapsed 768-1199px, expanded >=1200px */}
      <aside
        className="hidden md:flex md:flex-col md:w-16 xl:w-64 shrink-0 border-r sticky top-0 h-screen"
        style={{
          backgroundColor: 'var(--sh-bg-elevated)',
          borderColor: 'var(--sh-border)',
        }}
      >
        <div
          className="p-3 xl:px-4 border-b flex items-center justify-between gap-2"
          style={{ borderColor: 'var(--sh-border)' }}
        >
          <Link to="/" className="flex items-center gap-2 font-bold tracking-tight sh-glow-text">
            <Home className="h-5 w-5 shrink-0" style={{ color: 'var(--sh-accent)' }} />
            <span className="hidden xl:inline truncate">
              {house?.house_name || 'ShareHouse'}
            </span>
          </Link>
        </div>

        <nav className="flex-1 p-2 space-y-1 overflow-y-auto" aria-label="Main Navigation">
          {[...primaryTabs, ...secondaryLinks].map((item) => {
            const Icon = item.icon;
            return (
              <NavLink
                key={item.to}
                to={item.to}
                end={item.to === '/'}
                className={({ isActive }) =>
                  `flex items-center gap-3 rounded-lg px-3 py-2 text-sm font-medium transition-colors ${
                    isActive ? 'font-semibold' : ''
                  }`
                }
                style={({ isActive }) => ({
                  backgroundColor: isActive ? 'var(--sh-accent-soft)' : 'transparent',
                  color: isActive ? 'var(--sh-accent)' : 'var(--sh-text)',
                })}
              >
                <Icon className="h-4 w-4 shrink-0" />
                <span className="hidden xl:inline">{item.label}</span>
              </NavLink>
            );
          })}
        </nav>

        <div
          className="p-2 xl:p-3 border-t space-y-2 text-xs"
          style={{ borderColor: 'var(--sh-border)' }}
        >
          <button
            type="button"
            onClick={cycleTheme}
            className="w-full sh-btn-secondary px-2.5 py-1.5 flex items-center justify-center xl:justify-start gap-2"
            title="Switch visual theme (Calm / Pip-Boy Green / Pip-Boy Amber)"
          >
            <Palette className="h-3.5 w-3.5 shrink-0" />
            <span className="hidden xl:inline capitalize">Theme: {theme}</span>
          </button>

          <div className="hidden xl:flex items-center justify-between px-1">
            <span className="truncate font-medium">{me.display_name}</span>
            <span
              className="rounded px-1.5 py-0.5 text-[10px] font-mono uppercase"
              style={{ backgroundColor: 'var(--sh-surface-muted)' }}
            >
              {me.role}
            </span>
          </div>

          {me.auth_channel === 'external_portal' && (
            <button
              type="button"
              onClick={handleLogout}
              className="w-full sh-btn-secondary px-2.5 py-1.5 flex items-center justify-center xl:justify-start gap-2"
            >
              <LogOut className="h-3.5 w-3.5 shrink-0" />
              <span className="hidden xl:inline">Sign Out</span>
            </button>
          )}
        </div>
      </aside>

      {/* Main Content Area */}
      <div className="flex-1 flex flex-col min-w-0">
        {/* Top Bar with HA 2026.8 Safe-Area Padding */}
        <header
          className="sh-header sticky top-0 z-30 border-b backdrop-blur-sm"
          style={{
            backgroundColor: 'var(--sh-bg-elevated)',
            borderColor: 'var(--sh-border)',
          }}
        >
          <div className="px-4 py-2.5 flex items-center justify-between gap-2">
            <div className="flex items-center gap-2 min-w-0">
              <span className="md:hidden font-bold truncate sh-glow-text">
                {house?.house_name || 'ShareHouse'}
              </span>
              <span
                className="hidden md:inline text-xs font-mono uppercase px-2 py-0.5 rounded"
                style={{ backgroundColor: 'var(--sh-surface-muted)', color: 'var(--sh-text-muted)' }}
              >
                {me.auth_channel === 'external_portal' ? 'External Portal' : 'HA Ingress'}
              </span>
              {!isOnline && (
                <span
                  className="inline-flex items-center gap-1 text-xs px-2 py-0.5 rounded"
                  style={{ backgroundColor: 'var(--sh-warn-soft)', color: 'var(--sh-warn)' }}
                >
                  <WifiOff className="h-3 w-3" />
                  Offline
                </span>
              )}
              {outboxCount > 0 && (
                <button
                  type="button"
                  onClick={onSyncOutbox}
                  className="inline-flex items-center gap-1 text-xs px-2 py-0.5 rounded sh-btn-secondary"
                >
                  <RefreshCw className="h-3 w-3" />
                  {outboxCount} queued
                </button>
              )}
            </div>

            <div className="flex items-center gap-2">
              <button
                type="button"
                onClick={cycleTheme}
                className="md:hidden sh-btn-secondary px-2 py-1 text-xs inline-flex items-center gap-1"
                aria-label="Switch theme"
              >
                <Palette className="h-3.5 w-3.5" />
                <span className="capitalize">{theme === 'calm' ? 'Calm' : 'Pip-Boy'}</span>
              </button>
              {secondaryLinks.map((item) => {
                const Icon = item.icon;
                return (
                  <NavLink
                    key={item.to}
                    to={item.to}
                    className="md:hidden sh-btn-secondary p-1.5 text-xs"
                    title={item.label}
                  >
                    <Icon className="h-4 w-4" />
                  </NavLink>
                );
              })}
              <span className="text-xs font-medium hidden sm:inline">
                {me.display_name} ({me.role})
              </span>
            </div>
          </div>
        </header>

        <main className="flex-1 p-4 md:p-6 pb-24 md:pb-8 max-w-7xl w-full mx-auto">
          {children}
        </main>
      </div>

      {/* Mobile <768px Fixed 5-Tab Bottom Bar with HA 2026.8 Bottom Safe-Area */}
      <nav
        className="md:hidden sh-bottom-nav fixed bottom-0 inset-x-0 z-40 border-t grid"
        style={{
          gridTemplateColumns: `repeat(${primaryTabs.length}, minmax(0, 1fr))`,
          backgroundColor: 'var(--sh-bg-elevated)',
          borderColor: 'var(--sh-border)',
        }}
        aria-label="Mobile Navigation"
      >
        {primaryTabs.map((item) => {
          const Icon = item.icon;
          return (
            <NavLink
              key={item.to}
              to={item.to}
              end={item.to === '/'}
              className="flex flex-col items-center justify-center py-2 text-[11px] font-medium"
              style={({ isActive }) => ({
                color: isActive ? 'var(--sh-accent)' : 'var(--sh-text-muted)',
              })}
            >
              <Icon className="h-5 w-5 mb-0.5" />
              <span>{item.label}</span>
            </NavLink>
          );
        })}
      </nav>
    </div>
  );
}

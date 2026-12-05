import { useCallback, useEffect, useState } from 'react';
import { Barcode, Check, Plus, ShoppingBag, ShoppingCart } from 'lucide-react';
import { apiFetch } from '../lib/ingress';
import { parseMajorToMinorCents } from '../lib/format';
import type { AuthMeResponse, ConsumableItem, HouseSettings, Resident } from '../lib/types';
import { ErrorBanner } from '../components/ErrorBanner';

interface SuppliesPageProps {
  me: AuthMeResponse;
  house: HouseSettings | null;
}

export function SuppliesPage({ me, house }: SuppliesPageProps) {
  const currency = house?.default_currency ?? 'AUD';
  const [items, setItems] = useState<ConsumableItem[]>([]);
  const [residents, setResidents] = useState<Resident[]>([]);
  const [newName, setNewName] = useState('');
  const [newMode, setNewMode] = useState<'bought_it_auto_split' | 'who_bought_last'>('bought_it_auto_split');
  const [barcode, setBarcode] = useState('');
  const [boughtItem, setBoughtItem] = useState<ConsumableItem | null>(null);
  const [boughtAmount, setBoughtAmount] = useState('');
  const [fundingSource, setFundingSource] = useState<'equal_split' | 'house_kitty'>('equal_split');
  const [pingStore, setPingStore] = useState('Woolworths');
  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const loadSupplies = useCallback(async () => {
    setError(null);
    try {
      const [itemRes, resList] = await Promise.all([
        apiFetch<ConsumableItem[]>('/api/v1/consumables'),
        apiFetch<Resident[]>('/api/v1/residents'),
      ]);
      setItems(itemRes);
      setResidents(resList);
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to load supplies.');
    }
  }, []);

  useEffect(() => {
    loadSupplies();
  }, [loadSupplies]);

  const residentName = (id: string | null | undefined) =>
    residents.find((r) => r.id === id)?.display_name ?? id ?? 'Any';

  const handleAdd = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!newName.trim()) return;
    setBusy(true);
    setError(null);
    try {
      const res = await apiFetch<{ queued_offline?: boolean }>('/api/v1/consumables', {
        method: 'POST',
        body: { name: newName.trim(), cost_mode: newMode },
        queueIfOffline: true,
        offlineLabel: `Add supply: ${newName.trim()}`,
      });
      setNewName('');
      if (res?.queued_offline) {
        setNotice('Added to offline outbox — will sync automatically when reconnected.');
      } else {
        await loadSupplies();
      }
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to add supply.');
    } finally {
      setBusy(false);
    }
  };

  const handleBoughtSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!boughtItem) return;
    const cents = boughtAmount.trim() ? parseMajorToMinorCents(boughtAmount, currency) : 0;
    if (cents === null || cents < 0) {
      setError('Enter a valid non-negative amount.');
      return;
    }
    setBusy(true);
    setError(null);
    try {
      const res = await apiFetch<{ queued_offline?: boolean }>(`/api/v1/consumables/${encodeURIComponent(boughtItem.id)}/bought`, {
        method: 'POST',
        body: {
          amount_cents: cents,
          funding_source: boughtItem.cost_mode === 'who_bought_last' && cents === 0 ? 'turn_rotation_no_ledger' : fundingSource,
          bought_by_resident_id: me.resident_id,
        },
        queueIfOffline: true,
        offlineLabel: `Bought ${boughtItem.name}`,
      });
      setBoughtItem(null);
      setBoughtAmount('');
      if (res?.queued_offline) {
        setNotice('Saved to offline outbox — will post split upon reconnect.');
      } else {
        await loadSupplies();
      }
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to record purchase.');
    } finally {
      setBusy(false);
    }
  };

  const handleBarcodeScan = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!barcode.trim()) return;
    setBusy(true);
    setError(null);
    try {
      await apiFetch('/api/v1/consumables/scan-barcode', {
        method: 'POST',
        body: { barcode_ean: barcode.trim(), action: 'mark_needed' },
      });
      setBarcode('');
      await loadSupplies();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Barcode scan failed.');
    } finally {
      setBusy(false);
    }
  };

  const triggerShoppingPing = async () => {
    setError(null);
    try {
      await apiFetch('/api/v1/consumables/shopping-trip-ping', {
        method: 'POST',
        body: { store_name: pingStore, eta_minutes: 20 },
      });
      setNotice(`Sent "Heading to ${pingStore}" ping to housemates.`);
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to send shopping trip ping.');
    }
  };

  const needed = items.filter((i) => i.status === 'NEEDED');
  const inStock = items.filter((i) => i.status === 'IN_STOCK');

  return (
    <div className="space-y-5">
      <ErrorBanner message={error} />
      {notice && (
        <div className="sh-card p-3 text-xs" style={{ backgroundColor: 'var(--sh-success-soft)', color: 'var(--sh-success)' }}>
          {notice}
        </div>
      )}

      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h1 className="text-2xl font-bold sh-glow-text">Shared Supplies & Shopping List</h1>
          <p className="text-xs" style={{ color: 'var(--sh-text-muted)' }}>
            Synced with HA <code className="font-mono">todo.*</code> · 1-tap Bought It split · Offline outbox ready
          </p>
        </div>
        <div className="flex items-center gap-2">
          <input className="sh-input text-xs w-32" value={pingStore} onChange={(e) => setPingStore(e.target.value)} />
          <button type="button" onClick={triggerShoppingPing} className="sh-btn-secondary px-3 py-1.5 text-xs inline-flex items-center gap-1">
            <ShoppingBag className="h-3.5 w-3.5" /> Shopping Ping
          </button>
        </div>
      </div>

      {/* Add Supply & Barcode */}
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
        <form onSubmit={handleAdd} className="sh-card p-3 flex flex-wrap sm:flex-nowrap gap-2">
          <input
            className="sh-input text-xs flex-1"
            placeholder="Add needed item (e.g. Toilet Paper, Dish Soap)"
            value={newName}
            onChange={(e) => setNewName(e.target.value)}
            required
          />
          <select className="sh-input text-xs w-40" value={newMode} onChange={(e) => setNewMode(e.target.value as 'bought_it_auto_split' | 'who_bought_last')}>
            <option value="bought_it_auto_split">Bought It Split</option>
            <option value="who_bought_last">Who Bought Last</option>
          </select>
          <button type="submit" disabled={busy} className="sh-btn-primary px-3 py-1.5 text-xs inline-flex items-center gap-1">
            <Plus className="h-3.5 w-3.5" /> Add
          </button>
        </form>

        <form onSubmit={handleBarcodeScan} className="sh-card p-3 flex gap-2">
          <input
            className="sh-input text-xs font-mono flex-1"
            placeholder="Scan / enter EAN/UPC barcode"
            value={barcode}
            onChange={(e) => setBarcode(e.target.value)}
          />
          <button type="submit" disabled={busy} className="sh-btn-secondary px-3 py-1.5 text-xs inline-flex items-center gap-1">
            <Barcode className="h-3.5 w-3.5" /> Scan Restock
          </button>
        </form>
      </div>

      {/* Bought It 3-second modal */}
      {boughtItem && (
        <form onSubmit={handleBoughtSubmit} className="sh-card p-4 space-y-3 border-l-4" style={{ borderLeftColor: 'var(--sh-accent)' }}>
          <div className="font-semibold text-sm">Bought: {boughtItem.name}</div>
          <div className="grid grid-cols-1 sm:grid-cols-3 gap-2">
            <input
              className="sh-input text-xs font-mono"
              placeholder={`Cost (${currency}, optional for turn rotation)`}
              value={boughtAmount}
              onChange={(e) => setBoughtAmount(e.target.value)}
            />
            <select className="sh-input text-xs" value={fundingSource} onChange={(e) => setFundingSource(e.target.value as 'equal_split' | 'house_kitty')}>
              <option value="equal_split">Equal Split</option>
              <option value="house_kitty">House Kitty</option>
            </select>
            <div className="flex gap-2">
              <button type="submit" disabled={busy} className="sh-btn-primary px-3 py-1.5 text-xs flex-1">
                Confirm Purchase
              </button>
              <button type="button" onClick={() => setBoughtItem(null)} className="sh-btn-secondary px-2.5 py-1.5 text-xs">
                Cancel
              </button>
            </div>
          </div>
        </form>
      )}

      {/* Needed List */}
      <div className="sh-card p-4 space-y-2">
        <h2 className="text-sm font-semibold flex items-center gap-2">
          <ShoppingCart className="h-4 w-4" />
          Needed Now ({needed.length})
        </h2>
        {needed.length === 0 ? (
          <p className="text-xs" style={{ color: 'var(--sh-text-muted)' }}>Shopping list is clear.</p>
        ) : (
          needed.map((item) => (
            <div key={item.id} className="rounded p-2.5 flex items-center justify-between gap-2" style={{ backgroundColor: 'var(--sh-surface-muted)' }}>
              <div>
                <div className="font-medium text-sm">{item.name}</div>
                <div className="text-xs" style={{ color: 'var(--sh-text-muted)' }}>
                  {item.cost_mode === 'who_bought_last'
                    ? `Turn: ${residentName(item.next_turn_resident_id)} (Last: ${residentName(item.last_bought_by_resident_id)})`
                    : `Auto-split (${item.funding_source ?? 'equal_split'})`}
                </div>
              </div>
              {me.role !== 'guest' && (
                <button type="button" onClick={() => setBoughtItem(item)} className="sh-btn-primary px-3 py-1 text-xs inline-flex items-center gap-1">
                  <Check className="h-3.5 w-3.5" /> Bought It
                </button>
              )}
            </div>
          ))
        )}
      </div>

      {/* In Stock */}
      {inStock.length > 0 && (
        <div className="sh-card p-4 space-y-2">
          <h2 className="text-sm font-semibold">In Stock ({inStock.length})</h2>
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
            {inStock.map((item) => (
              <div key={item.id} className="p-2.5 rounded flex items-center justify-between text-xs" style={{ backgroundColor: 'var(--sh-surface-muted)' }}>
                <div>
                  <div className="font-medium">{item.name}</div>
                  {item.stock_qty !== null && item.stock_qty !== undefined && (
                    <div style={{ color: 'var(--sh-text-muted)' }}>Stock: {item.stock_qty}</div>
                  )}
                </div>
                <button
                  type="button"
                  onClick={async () => {
                    setError(null);
                    try {
                      await apiFetch(`/api/v1/consumables/${encodeURIComponent(item.id)}/consume`, {
                        method: 'POST',
                        body: { delta_qty: 1 },
                      });
                      await loadSupplies();
                    } catch (err: unknown) {
                      setError(err instanceof Error ? err.message : 'Failed to update stock.');
                    }
                  }}
                  className="sh-btn-secondary px-2 py-1 text-xs"
                >
                  Use 1 / Mark Low
                </button>
              </div>
            ))}
          </div>
        </div>
      )}
    </div>
  );
}

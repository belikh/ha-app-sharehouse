import { useCallback, useEffect, useState } from 'react';
import {
  Building2,
  Download,
  KeyRound,
  Lock,
  Mail,
  Palette,
  Pause,
  Pencil,
  Play,
  Plus,
  RefreshCw,
  Search,
  Trash2,
  Unlock,
  UserPlus,
  Zap,
} from 'lucide-react';
import { apiFetch, apiFetchBlob } from '../lib/ingress';
import { formatMinorUnits, formatMinorUnitsForInput, parseMajorToMinorCents } from '../lib/format';
import { useTheme, type ShareHouseTheme } from '../lib/theme';
import type {
  AuthMeResponse,
  BillCategory,
  EmailAccount,
  HaPowerMeterCandidate,
  HaPowerMetersDiscoveryResponse,
  HouseSettings,
  MeterKind,
  PaymentMethod,
  Resident,
  ResidentPowerMeter,
  Room,
  SystemInfoResponse,
  VaultSecretMetadata,
  VendorProfile,
} from '../lib/types';
import { ErrorBanner } from '../components/ErrorBanner';
import { GmailOAuthConnectPanel } from '../components/GmailOAuthConnectPanel';

const HA_ENTITY_ID_RE = /^[a-z0-9_]+\.[a-z0-9_]+$/;

const METER_KIND_LABELS: Record<MeterKind, string> = {
  energy_kwh: 'Energy (kWh/Wh)',
  power_w: 'Power (W/kW)',
};

function parsePercentToBps(raw: string): number | null {
  const trimmed = raw.trim();
  if (!/^\d+(?:\.\d{1,2})?$/.test(trimmed)) return null;
  const [wholeStr, fracStr = ''] = trimmed.split('.');
  const bps = Number.parseInt(wholeStr, 10) * 100 + Number.parseInt(fracStr.padEnd(2, '0'), 10);
  if (!Number.isInteger(bps) || bps < 100 || bps > 10000) return null;
  return bps;
}

function formatBpsPercent(bps: number): string {
  const whole = Math.floor(bps / 100);
  const rem = bps % 100;
  if (rem === 0) return `${whole}%`;
  return `${whole}.${String(rem).padStart(2, '0').replace(/0+$/, '')}%`;
}

function formatBpsInput(bps: number): string {
  const whole = Math.floor(bps / 100);
  const rem = bps % 100;
  if (rem === 0) return String(whole);
  return `${whole}.${String(rem).padStart(2, '0').replace(/0+$/, '')}`;
}

const BILL_CATEGORIES: BillCategory[] = [
  'electricity',
  'gas',
  'water',
  'internet',
  'rent',
  'council_rates',
  'insurance',
  'streaming',
  'consumables',
  'other',
];

const PAYMENT_METHODS: PaymentMethod[] = ['manual', 'autopay', 'direct_debit', 'payto'];

interface SettingsPageProps {
  me: AuthMeResponse;
  house: HouseSettings | null;
  onHouseUpdated: () => void;
}

export function SettingsPage({ me, house, onHouseUpdated }: SettingsPageProps) {
  const { theme, setTheme } = useTheme();
  const defaultCurrency = house?.default_currency ?? 'AUD';
  const [sysInfo, setSysInfo] = useState<SystemInfoResponse | null>(null);
  const [vaultSecrets, setVaultSecrets] = useState<VaultSecretMetadata[]>([]);
  const [emailAccounts, setEmailAccounts] = useState<EmailAccount[]>([]);
  const [rooms, setRooms] = useState<Room[]>([]);
  const [vendors, setVendors] = useState<VendorProfile[]>([]);
  const [residents, setResidents] = useState<Resident[]>([]);
  const [powerMeters, setPowerMeters] = useState<ResidentPowerMeter[]>([]);
  const [haDiscovery, setHaDiscovery] = useState<HaPowerMetersDiscoveryResponse | null>(null);
  const [discoveringMeters, setDiscoveringMeters] = useState(false);
  const [discoverySearch, setDiscoverySearch] = useState('');
  const [discoveryKindFilter, setDiscoveryKindFilter] = useState<'all' | MeterKind>('all');
  const [newMeterResidentId, setNewMeterResidentId] = useState('');
  const [newMeterEntityId, setNewMeterEntityId] = useState('');
  const [newMeterLabel, setNewMeterLabel] = useState('');
  const [newMeterKind, setNewMeterKind] = useState<MeterKind>('energy_kwh');
  const [newMeterUnit, setNewMeterUnit] = useState('');
  const [newMeterSharePct, setNewMeterSharePct] = useState('100');
  const [editingMeterId, setEditingMeterId] = useState<string | null>(null);
  const [editMeterResidentId, setEditMeterResidentId] = useState('');
  const [editMeterLabel, setEditMeterLabel] = useState('');
  const [editMeterKind, setEditMeterKind] = useState<MeterKind>('energy_kwh');
  const [editMeterUnit, setEditMeterUnit] = useState('');
  const [editMeterSharePct, setEditMeterSharePct] = useState('100');
  const [editMeterActive, setEditMeterActive] = useState(true);
  const [houseName, setHouseName] = useState(house?.house_name ?? '');
  const [payidVal, setPayidVal] = useState(house?.house_payid_value ?? '');
  const [retention, setRetention] = useState(house?.raw_artifact_retention ?? '90d');

  // Room inline edit state
  const [editingRoomId, setEditingRoomId] = useState<string | null>(null);
  const [editRoomName, setEditRoomName] = useState('');
  const [editRoomWeight, setEditRoomWeight] = useState('1000');
  const [editRoomBaseRent, setEditRoomBaseRent] = useState('');
  const [editRoomSubmeter, setEditRoomSubmeter] = useState('');
  const [editRoomActive, setEditRoomActive] = useState(true);

  // Vendor inline edit state
  const [editingVendorId, setEditingVendorId] = useState<string | null>(null);
  const [editVendorName, setEditVendorName] = useState('');
  const [editVendorCategory, setEditVendorCategory] = useState<BillCategory>('electricity');
  const [editVendorPaymentMethod, setEditVendorPaymentMethod] = useState<PaymentMethod>('manual');
  const [editVendorBpay, setEditVendorBpay] = useState('');
  const [editVendorThreshold, setEditVendorThreshold] = useState('0.95');
  const [editVendorAutoApprove, setEditVendorAutoApprove] = useState(false);

  useEffect(() => {
    if (!house) return;
    setHouseName(house.house_name ?? '');
    setPayidVal(house.house_payid_value ?? '');
    setRetention(house.raw_artifact_retention ?? '90d');
  }, [house]);

  // Vault unlock + add secret
  const [unlockPass, setUnlockPass] = useState('');
  const [secCategory, setSecCategory] = useState('email_imap');
  const [secLabel, setSecLabel] = useState('');
  const [secPlain, setSecPlain] = useState('');

  // Invite creation
  const [inviteResId, setInviteResId] = useState('');
  const [inviteRole, setInviteRole] = useState<'member' | 'guest' | 'former_tenant'>('member');
  const [createdInvite, setCreatedInvite] = useState<{ claim_url: string; token: string } | null>(null);

  // Email account add / OAuth
  const [showAddEmail, setShowAddEmail] = useState(false);
  const [newEmailMode, setNewEmailMode] = useState<'gmail_oauth' | 'imap'>('gmail_oauth');
  const [newImapHost, setNewImapHost] = useState('imap.fastmail.com');
  const [newImapAddr, setNewImapAddr] = useState('');
  const [newImapPass, setNewImapPass] = useState('');
  const [reauthAccountId, setReauthAccountId] = useState<string | null>(null);
  const [deviceCodeInfo, setDeviceCodeInfo] = useState<{ accountId: string; user_code: string; verification_uri: string } | null>(null);

  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const loadSettings = useCallback(async () => {
    setError(null);
    try {
      const [infoRes, resList, emailRes, vendRes, roomRes, powerMeterRes] = await Promise.all([
        apiFetch<SystemInfoResponse>('/api/v1/system/info'),
        apiFetch<Resident[]>('/api/v1/residents'),
        apiFetch<EmailAccount[]>('/api/v1/email/accounts'),
        apiFetch<VendorProfile[]>('/api/v1/vendors'),
        apiFetch<Room[]>('/api/v1/rooms'),
        apiFetch<{ items?: ResidentPowerMeter[] }>('/api/v1/power-meters?include_inactive=true'),
      ]);
      const safeResidents = Array.isArray(resList) ? resList : [];
      setSysInfo(infoRes);
      setResidents(safeResidents);
      setEmailAccounts(Array.isArray(emailRes) ? emailRes : []);
      setVendors(Array.isArray(vendRes) ? vendRes : []);
      setRooms(Array.isArray(roomRes) ? roomRes : []);
      setPowerMeters(Array.isArray(powerMeterRes?.items) ? powerMeterRes.items : []);
      if (safeResidents.length > 0) {
        setInviteResId((prev) => prev || safeResidents[0].id);
        const eligibleMeterResident =
          safeResidents.find((r) => r.is_active && (r.role === 'admin' || r.role === 'member')) ??
          safeResidents[0];
        setNewMeterResidentId((prev) => prev || eligibleMeterResident.id);
      }

      try {
        const v = await apiFetch<VaultSecretMetadata[]>('/api/v1/vault');
        setVaultSecrets(Array.isArray(v) ? v : []);
      } catch {
        // Vault may be locked (423)
      }
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to load settings.');
    }
  }, []);

  useEffect(() => {
    loadSettings();
  }, [loadSettings]);

  const saveHouse = async (e: React.FormEvent) => {
    e.preventDefault();
    setBusy(true);
    try {
      await apiFetch('/api/v1/house', {
        method: 'PATCH',
        body: {
          house_name: houseName,
          house_payid_value: payidVal || null,
          house_payid_type: payidVal ? (payidVal.includes('@') ? 'email' : 'phone') : null,
          raw_artifact_retention: retention,
        },
      });
      setNotice('Household settings saved.');
      onHouseUpdated();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to update settings.');
    } finally {
      setBusy(false);
    }
  };

  const unlockVault = async (e: React.FormEvent) => {
    e.preventDefault();
    setBusy(true);
    try {
      await apiFetch('/api/v1/vault/unlock', {
        method: 'POST',
        body: { passphrase: unlockPass },
      });
      setUnlockPass('');
      setNotice('Encrypted vault unlocked in RAM.');
      await loadSettings();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Vault unlock failed.');
    } finally {
      setBusy(false);
    }
  };

  const addSecret = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!secLabel.trim() || !secPlain) return;
    setBusy(true);
    try {
      await apiFetch('/api/v1/vault', {
        method: 'POST',
        body: { category: secCategory, label: secLabel.trim(), plaintext_value: secPlain },
      });
      setSecLabel('');
      setSecPlain('');
      await loadSettings();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to store secret.');
    } finally {
      setBusy(false);
    }
  };

  const generateInvite = async () => {
    if (!inviteResId) return;
    setError(null);
    try {
      const res = await apiFetch<{ claim_url: string; token: string }>('/api/v1/auth/invites', {
        method: 'POST',
        body: { resident_id: inviteResId, role: inviteRole, invite_type: 'onboarding_invite', ttl_hours: 72 },
      });
      setCreatedInvite(res);
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to generate invite.');
    }
  };

  const startEditRoom = (room: Room) => {
    setError(null);
    setNotice(null);
    setEditingRoomId(room.id);
    setEditRoomName(room.name);
    setEditRoomWeight(String(room.weight_milli));
    setEditRoomBaseRent(
      room.base_rent_cents !== null && room.base_rent_cents !== undefined
        ? formatMinorUnitsForInput(room.base_rent_cents, defaultCurrency)
        : ''
    );
    setEditRoomSubmeter(room.ha_submeter_entity_id ?? '');
    setEditRoomActive(room.is_active);
  };

  const saveRoom = async (e: React.FormEvent, roomId: string) => {
    e.preventDefault();
    const trimmedName = editRoomName.trim();
    const parsedWeight = Number.parseInt(editRoomWeight, 10);
    if (!trimmedName) {
      setError('Room name is required.');
      return;
    }
    if (!Number.isFinite(parsedWeight) || parsedWeight < 1) {
      setError('Room milli-weight must be an integer of at least 1.');
      return;
    }
    let parsedRent: number | null = null;
    if (editRoomBaseRent.trim()) {
      const cents = parseMajorToMinorCents(editRoomBaseRent, defaultCurrency);
      if (cents === null || cents < 0) {
        setError('Base rent must be a valid non-negative amount.');
        return;
      }
      parsedRent = cents;
    }
    setBusy(true);
    setError(null);
    try {
      const updated = await apiFetch<Room>(`/api/v1/rooms/${encodeURIComponent(roomId)}`, {
        method: 'PATCH',
        body: {
          name: trimmedName,
          weight_milli: parsedWeight,
          base_rent_cents: parsedRent,
          ha_submeter_entity_id: editRoomSubmeter.trim() || null,
          is_active: editRoomActive,
        },
      });
      setEditingRoomId(null);
      setNotice(`Saved room ${updated?.name ?? trimmedName}.`);
      await loadSettings();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to update room.');
    } finally {
      setBusy(false);
    }
  };

  const startEditVendor = (vendor: VendorProfile) => {
    setError(null);
    setNotice(null);
    setEditingVendorId(vendor.id);
    setEditVendorName(vendor.vendor_name);
    setEditVendorCategory(vendor.category);
    const pm = PAYMENT_METHODS.includes(vendor.default_payment_method as PaymentMethod)
      ? (vendor.default_payment_method as PaymentMethod)
      : 'manual';
    setEditVendorPaymentMethod(pm);
    setEditVendorBpay(vendor.bpay_biller_code ?? '');
    setEditVendorThreshold(
      vendor.auto_approve_threshold !== undefined ? String(vendor.auto_approve_threshold) : '0.95'
    );
    setEditVendorAutoApprove(Boolean(vendor.auto_approve_enabled));
  };

  const saveVendor = async (e: React.FormEvent, vendor: VendorProfile) => {
    e.preventDefault();
    const trimmedName = editVendorName.trim();
    if (!trimmedName) {
      setError('Vendor name is required.');
      return;
    }
    const trimmedBpay = editVendorBpay.trim();
    if (trimmedBpay && !/^\d{3,10}$/.test(trimmedBpay)) {
      setError('BPAY biller code must be 3 to 10 digits.');
      return;
    }
    const parsedThreshold = Number(editVendorThreshold);
    if (!Number.isFinite(parsedThreshold) || parsedThreshold < 0 || parsedThreshold > 1) {
      setError('Auto-approve threshold must be between 0 and 1.');
      return;
    }
    const body: Record<string, unknown> = {
      vendor_name: trimmedName,
      category: editVendorCategory,
      default_payment_method: editVendorPaymentMethod,
      bpay_biller_code: trimmedBpay || null,
      auto_approve_threshold: parsedThreshold,
    };
    if (editVendorAutoApprove !== vendor.auto_approve_enabled) {
      body.auto_approve_enabled = editVendorAutoApprove;
    }
    setBusy(true);
    setError(null);
    try {
      const updated = await apiFetch<VendorProfile>(
        `/api/v1/vendors/${encodeURIComponent(vendor.id)}`,
        {
          method: 'PATCH',
          body,
        }
      );
      setEditingVendorId(null);
      setNotice(`Saved vendor ${updated?.vendor_name ?? trimmedName}.`);
      await loadSettings();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to update vendor.');
    } finally {
      setBusy(false);
    }
  };

  const discoverHaPowerMeters = async () => {
    setDiscoveringMeters(true);
    setError(null);
    try {
      const res = await apiFetch<HaPowerMetersDiscoveryResponse>('/api/v1/ha/power-meters');
      setHaDiscovery({
        available: Boolean(res?.available),
        reason: res?.reason ?? null,
        entities: Array.isArray(res?.entities) ? res.entities : [],
      });
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to discover Home Assistant power sensors.');
    } finally {
      setDiscoveringMeters(false);
    }
  };

  const syncDiscoveryAttribution = (
    action: 'upsert' | 'delete',
    meter: ResidentPowerMeter | { id: string; ha_entity_id?: string }
  ) => {
    setHaDiscovery((prev) => {
      if (!prev) return prev;
      return {
        ...prev,
        entities: prev.entities.map((ent) => {
          const withoutMeter = ent.already_attributed_to.filter((a) => a.meter_id !== meter.id);
          if (
            action === 'upsert' &&
            'resident_id' in meter &&
            meter.is_active &&
            ent.entity_id.toLowerCase() === meter.ha_entity_id.toLowerCase()
          ) {
            return {
              ...ent,
              already_attributed_to: [
                ...withoutMeter,
                {
                  meter_id: meter.id,
                  resident_id: meter.resident_id,
                  resident_name: meter.resident_name,
                  attribution_pct_bps: meter.attribution_pct_bps,
                },
              ],
            };
          }
          return { ...ent, already_attributed_to: withoutMeter };
        }),
      };
    });
  };

  const selectDiscoveredMeter = (entity: HaPowerMeterCandidate) => {
    setError(null);
    setNewMeterEntityId(entity.entity_id);
    setNewMeterLabel(entity.friendly_name || entity.entity_id);
    setNewMeterKind(entity.suggested_meter_kind);
    setNewMeterUnit(entity.unit_of_measurement ?? '');
    const allocatedBps = entity.already_attributed_to.reduce(
      (sum, item) => sum + item.attribution_pct_bps,
      0
    );
    const remainingBps = 10000 - allocatedBps;
    if (remainingBps >= 100 && remainingBps < 10000) {
      setNewMeterSharePct(formatBpsInput(remainingBps));
    } else {
      setNewMeterSharePct('100');
    }
  };

  const createPowerMeter = async (e: React.FormEvent) => {
    e.preventDefault();
    const entityId = newMeterEntityId.trim().toLowerCase();
    const label = newMeterLabel.trim();
    const bps = parsePercentToBps(newMeterSharePct);
    if (!newMeterResidentId) {
      setError('Select a resident to attribute this power meter to.');
      return;
    }
    if (!HA_ENTITY_ID_RE.test(entityId)) {
      setError('Enter a valid Home Assistant entity ID (for example, sensor.desk_pc_kwh).');
      return;
    }
    if (!label) {
      setError('Device label is required.');
      return;
    }
    if (bps === null) {
      setError('Attribution share must be between 1% and 100% (up to 2 decimal places).');
      return;
    }
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const created = await apiFetch<ResidentPowerMeter>('/api/v1/power-meters', {
        method: 'POST',
        body: {
          resident_id: newMeterResidentId,
          ha_entity_id: entityId,
          device_label: label,
          meter_kind: newMeterKind,
          unit_of_measurement: newMeterUnit.trim() || null,
          attribution_pct_bps: bps,
        },
      });
      if (created?.id) {
        syncDiscoveryAttribution('upsert', created);
      }
      setNewMeterEntityId('');
      setNewMeterLabel('');
      setNewMeterKind('energy_kwh');
      setNewMeterUnit('');
      setNewMeterSharePct('100');
      setNotice(`Attributed ${created?.device_label ?? label} to ${created?.resident_name ?? 'resident'}.`);
      await loadSettings();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to attribute power meter.');
    } finally {
      setBusy(false);
    }
  };

  const startEditMeter = (meter: ResidentPowerMeter) => {
    setError(null);
    setNotice(null);
    setEditingMeterId(meter.id);
    setEditMeterResidentId(meter.resident_id);
    setEditMeterLabel(meter.device_label);
    setEditMeterKind(meter.meter_kind);
    setEditMeterUnit(meter.unit_of_measurement ?? '');
    setEditMeterSharePct(formatBpsInput(meter.attribution_pct_bps));
    setEditMeterActive(meter.is_active);
  };

  const savePowerMeter = async (e: React.FormEvent, meter: ResidentPowerMeter) => {
    e.preventDefault();
    const label = editMeterLabel.trim();
    const bps = parsePercentToBps(editMeterSharePct);
    if (!editMeterResidentId) {
      setError('Select a resident for this device.');
      return;
    }
    if (!label) {
      setError('Device label is required.');
      return;
    }
    if (bps === null) {
      setError('Attribution share must be between 1% and 100% (up to 2 decimal places).');
      return;
    }
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const updated = await apiFetch<ResidentPowerMeter>(
        `/api/v1/power-meters/${encodeURIComponent(meter.id)}`,
        {
          method: 'PATCH',
          body: {
            resident_id: editMeterResidentId,
            device_label: label,
            meter_kind: editMeterKind,
            unit_of_measurement: editMeterUnit.trim() || null,
            attribution_pct_bps: bps,
            is_active: editMeterActive,
          },
        }
      );
      if (updated?.id) {
        syncDiscoveryAttribution('upsert', updated);
      }
      setEditingMeterId(null);
      setNotice(`Updated ${updated?.device_label ?? label}.`);
      await loadSettings();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to update power meter.');
    } finally {
      setBusy(false);
    }
  };

  const togglePowerMeterActive = async (meter: ResidentPowerMeter) => {
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const updated = await apiFetch<ResidentPowerMeter>(
        `/api/v1/power-meters/${encodeURIComponent(meter.id)}`,
        {
          method: 'PATCH',
          body: { is_active: !meter.is_active },
        }
      );
      if (updated?.id) {
        syncDiscoveryAttribution('upsert', updated);
      }
      setNotice(`${meter.is_active ? 'Paused' : 'Resumed'} ${meter.device_label}.`);
      await loadSettings();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to toggle power meter status.');
    } finally {
      setBusy(false);
    }
  };

  const deletePowerMeter = async (meter: ResidentPowerMeter) => {
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      await apiFetch<{ deleted: boolean; id: string }>(
        `/api/v1/power-meters/${encodeURIComponent(meter.id)}`,
        { method: 'DELETE' }
      );
      syncDiscoveryAttribution('delete', meter);
      if (editingMeterId === meter.id) {
        setEditingMeterId(null);
      }
      setNotice(`Removed ${meter.device_label}.`);
      await loadSettings();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to remove power meter.');
    } finally {
      setBusy(false);
    }
  };

  const eligibleMeterResidents = residents.filter(
    (r) => r.is_active && (r.role === 'admin' || r.role === 'member')
  );
  const selectableMeterResidents =
    eligibleMeterResidents.length > 0 ? eligibleMeterResidents : residents;

  const filteredDiscoveredEntities = (haDiscovery?.entities ?? []).filter((ent) => {
    if (discoveryKindFilter !== 'all' && ent.suggested_meter_kind !== discoveryKindFilter) {
      return false;
    }
    const q = discoverySearch.trim().toLowerCase();
    if (!q) return true;
    return (
      ent.friendly_name.toLowerCase().includes(q) ||
      ent.entity_id.toLowerCase().includes(q) ||
      (ent.unit_of_measurement ?? '').toLowerCase().includes(q) ||
      (ent.device_class ?? '').toLowerCase().includes(q)
    );
  });

  const metersByResident = powerMeters.reduce<
    Array<{ resident_id: string; resident_name: string; meters: ResidentPowerMeter[] }>
  >((groups, meter) => {
    const existing = groups.find((g) => g.resident_id === meter.resident_id);
    if (existing) {
      existing.meters.push(meter);
    } else {
      groups.push({
        resident_id: meter.resident_id,
        resident_name:
          meter.resident_name ||
          residents.find((r) => r.id === meter.resident_id)?.display_name ||
          meter.resident_id,
        meters: [meter],
      });
    }
    return groups;
  }, []);

  const newMeterParsedBps = parsePercentToBps(newMeterSharePct);

  const downloadArchive = async () => {
    setError(null);
    try {
      const { blob } = await apiFetchBlob('/api/v1/system/export-archive');
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = 'sharehouse-archive.sharc';
      a.click();
      URL.revokeObjectURL(url);
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Archive export failed.');
    }
  };

  return (
    <div className="space-y-5">
      <ErrorBanner message={error} />
      {notice && (
        <div className="sh-card p-3 text-xs" style={{ backgroundColor: 'var(--sh-success-soft)', color: 'var(--sh-success)' }}>
          {notice}
        </div>
      )}

      <div>
        <h1 className="text-2xl font-bold">Settings, Vault & Invites</h1>
        <p className="text-xs" style={{ color: 'var(--sh-text-muted)' }}>
          {sysInfo ? `v${sysInfo.version} · Backup: ${sysInfo.backup_mode} · Portal :8098 ${sysInfo.external_portal_enabled ? 'Enabled' : 'Disabled'}` : 'Admin configuration'}
        </p>
      </div>

      {/* Theme Selector (Jupiter Design System Light / Dark) */}
      <div className="sh-card p-4 space-y-3">
        <div>
          <h2 className="text-sm font-semibold flex items-center gap-2">
            <Palette className="h-4 w-4" />
            Interface Theme (Per-Device Preference)
          </h2>
          <p className="text-xs" style={{ color: 'var(--sh-text-muted)' }}>
            Switch between Jupiter Light and Dark themes without resetting forms.
          </p>
        </div>
        <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
          {(
            [
              ['light', 'Light (Default)', 'Clean paper surfaces & Jupiter purple accent'],
              ['dark', 'Dark', 'Low-glare dark surfaces & accessible contrast'],
            ] as Array<[ShareHouseTheme, string, string]>
          ).map(([id, title, desc]) => (
            <button
              key={id}
              type="button"
              onClick={() => setTheme(id)}
              className={`p-3 rounded text-left border ${theme === id ? 'font-semibold' : ''}`}
              style={{
                borderColor: theme === id ? 'var(--sh-accent)' : 'var(--sh-border)',
                backgroundColor: theme === id ? 'var(--sh-accent-soft)' : 'var(--sh-surface-muted)',
              }}
            >
              <div className="text-sm">{title}</div>
              <div className="text-xs" style={{ color: 'var(--sh-text-muted)' }}>{desc}</div>
            </button>
          ))}
        </div>
      </div>

      {/* House Settings */}
      <form onSubmit={saveHouse} className="sh-card p-4 space-y-3">
        <h2 className="text-sm font-semibold">Household Policies</h2>
        <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
          <div>
            <label className="text-xs font-medium block mb-1">House Name</label>
            <input className="sh-input text-xs" value={houseName} onChange={(e) => setHouseName(e.target.value)} />
          </div>
          <div>
            <label className="text-xs font-medium block mb-1">House PayID</label>
            <input className="sh-input text-xs" value={payidVal} onChange={(e) => setPayidVal(e.target.value)} />
          </div>
          <div>
            <label className="text-xs font-medium block mb-1">Raw Attachment TTL</label>
            <select className="sh-input text-xs" value={retention} onChange={(e) => setRetention(e.target.value as '0d' | '90d' | '1y' | '7y')}>
              <option value="0d">0d (Parse & Delete)</option>
              <option value="90d">90d (Quarterly Default)</option>
              <option value="1y">1y (Annual)</option>
              <option value="7y">7y (Tax Archive)</option>
            </select>
          </div>
        </div>
        <button type="submit" disabled={busy} className="sh-btn-primary px-4 py-1.5 text-xs">
          Save Household Settings
        </button>
      </form>

      {/* Power-Metered Devices -> Residents */}
      <div className="sh-card p-4 space-y-4">
        <div className="flex flex-wrap items-start justify-between gap-2">
          <div>
            <h2 className="text-sm font-semibold flex items-center gap-2">
              <Zap className="h-4 w-4" style={{ color: 'var(--sh-accent)' }} />
              Power-Metered Devices → Residents ({powerMeters.length})
            </h2>
            <p className="text-xs" style={{ color: 'var(--sh-text-muted)' }}>
              Attribute any Home Assistant energy (kWh/Wh) or power (W/kW) sensor directly to a resident. People can hold multiple devices, and shared appliances can be split by percentage.
            </p>
          </div>
          <button
            type="button"
            disabled={discoveringMeters}
            onClick={discoverHaPowerMeters}
            className="sh-btn-secondary px-3 py-1.5 text-xs inline-flex items-center gap-1.5"
          >
            <Search className="h-3.5 w-3.5" />
            {discoveringMeters ? 'Discovering...' : 'Discover HA Power/Energy Sensors'}
          </button>
        </div>

        {/* Discovery Picker */}
        {haDiscovery && (
          <div
            className="rounded border p-3 space-y-2.5"
            style={{ borderColor: 'var(--sh-border)', backgroundColor: 'var(--sh-surface-muted)' }}
          >
            {!haDiscovery.available ? (
              <div
                className="p-2.5 rounded text-xs"
                style={{ backgroundColor: 'var(--sh-warn-soft)', color: 'var(--sh-warn)' }}
              >
                <span className="font-semibold">Home Assistant sensor discovery unavailable.</span>{' '}
                {haDiscovery.reason || 'You can still enter any sensor.* entity ID manually below.'}
              </div>
            ) : (
              <>
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="text-xs font-semibold">
                    Discovered HA Power & Energy Sensors ({filteredDiscoveredEntities.length} of{' '}
                    {haDiscovery.entities.length})
                  </div>
                  <div className="flex flex-wrap items-center gap-1.5">
                    {(
                      [
                        ['all', 'All'],
                        ['energy_kwh', 'Energy (kWh/Wh)'],
                        ['power_w', 'Power (W/kW)'],
                      ] as Array<['all' | MeterKind, string]>
                    ).map(([kind, label]) => (
                      <button
                        key={kind}
                        type="button"
                        onClick={() => setDiscoveryKindFilter(kind)}
                        className={
                          discoveryKindFilter === kind
                            ? 'sh-btn-primary px-2 py-1 text-xs'
                            : 'sh-btn-secondary px-2 py-1 text-xs'
                        }
                      >
                        {label}
                      </button>
                    ))}
                  </div>
                </div>
                <input
                  className="sh-input text-xs"
                  aria-label="Filter discovered HA power sensors"
                  placeholder="Search by friendly name, entity ID, or unit..."
                  value={discoverySearch}
                  onChange={(e) => setDiscoverySearch(e.target.value)}
                />
                {filteredDiscoveredEntities.length === 0 ? (
                  <p className="text-xs" style={{ color: 'var(--sh-text-muted)' }}>
                    No matching Home Assistant power or energy sensors found.
                  </p>
                ) : (
                  <div className="space-y-1.5 max-h-64 overflow-y-auto">
                    {filteredDiscoveredEntities.map((ent) => {
                      const totalAllocatedBps = ent.already_attributed_to.reduce(
                        (sum, item) => sum + item.attribution_pct_bps,
                        0
                      );
                      return (
                        <div
                          key={ent.entity_id}
                          className="p-2.5 rounded border text-xs flex flex-wrap items-center justify-between gap-2"
                          style={{
                            borderColor: 'var(--sh-border)',
                            backgroundColor: 'var(--sh-surface)',
                          }}
                        >
                          <div className="space-y-1">
                            <div className="flex flex-wrap items-center gap-1.5">
                              <span className="font-semibold">{ent.friendly_name}</span>
                              <span className="font-mono" style={{ color: 'var(--sh-text-muted)' }}>
                                {ent.entity_id}
                              </span>
                            </div>
                            <div className="flex flex-wrap items-center gap-1.5 font-mono">
                              <span
                                className="px-1.5 py-0.5 rounded"
                                style={{
                                  backgroundColor: 'var(--sh-info-soft)',
                                  color: 'var(--sh-info)',
                                }}
                              >
                                {METER_KIND_LABELS[ent.suggested_meter_kind]}
                              </span>
                              {ent.current_state !== null && (
                                <span style={{ color: 'var(--sh-text-muted)' }}>
                                  Reading: {ent.current_state}
                                  {ent.unit_of_measurement ? ` ${ent.unit_of_measurement}` : ''}
                                </span>
                              )}
                              {ent.already_attributed_to.map((attr) => (
                                <span
                                  key={attr.meter_id}
                                  className="px-1.5 py-0.5 rounded"
                                  style={
                                    totalAllocatedBps >= 10000
                                      ? {
                                          backgroundColor: 'var(--sh-warn-soft)',
                                          color: 'var(--sh-warn)',
                                        }
                                      : {
                                          backgroundColor: 'var(--sh-success-soft)',
                                          color: 'var(--sh-success)',
                                        }
                                  }
                                >
                                  {attr.resident_name} {formatBpsPercent(attr.attribution_pct_bps)}
                                </span>
                              ))}
                            </div>
                          </div>
                          <button
                            type="button"
                            onClick={() => selectDiscoveredMeter(ent)}
                            className="sh-btn-secondary px-2.5 py-1 text-xs"
                            aria-label={`Select sensor ${ent.entity_id}`}
                          >
                            Select
                          </button>
                        </div>
                      );
                    })}
                  </div>
                )}
              </>
            )}
          </div>
        )}

        {/* Attribute Device Form */}
        <form
          onSubmit={createPowerMeter}
          className="rounded border p-3 space-y-2.5"
          style={{ borderColor: 'var(--sh-border)', backgroundColor: 'var(--sh-surface-muted)' }}
        >
          <div className="text-xs font-semibold">Attribute a Power or Energy Sensor</div>
          <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-2">
            <div>
              <label className="text-xs font-medium block mb-1">Resident</label>
              <select
                className="sh-input text-xs"
                aria-label="Attribute meter to resident"
                value={newMeterResidentId}
                onChange={(e) => setNewMeterResidentId(e.target.value)}
                required
              >
                {selectableMeterResidents.length === 0 ? (
                  <option value="">No residents available</option>
                ) : (
                  selectableMeterResidents.map((r) => (
                    <option key={r.id} value={r.id}>
                      {r.display_name} ({r.role})
                    </option>
                  ))
                )}
              </select>
            </div>
            <div>
              <label className="text-xs font-medium block mb-1">HA Entity ID</label>
              <input
                className="sh-input text-xs font-mono"
                aria-label="Power meter HA entity ID"
                placeholder="sensor.office_desk_energy"
                value={newMeterEntityId}
                onChange={(e) => setNewMeterEntityId(e.target.value)}
                required
              />
            </div>
            <div>
              <label className="text-xs font-medium block mb-1">Device Label</label>
              <input
                className="sh-input text-xs"
                aria-label="Power meter device label"
                placeholder="e.g. Gaming PC, Desk Heater"
                value={newMeterLabel}
                onChange={(e) => setNewMeterLabel(e.target.value)}
                required
              />
            </div>
            <div>
              <label className="text-xs font-medium block mb-1">Meter Type</label>
              <select
                className="sh-input text-xs"
                aria-label="Power meter type"
                value={newMeterKind}
                onChange={(e) => setNewMeterKind(e.target.value as MeterKind)}
              >
                <option value="energy_kwh">Energy (kWh/Wh)</option>
                <option value="power_w">Power (W/kW)</option>
              </select>
            </div>
            <div>
              <label className="text-xs font-medium block mb-1">Unit (optional)</label>
              <input
                className="sh-input text-xs font-mono"
                aria-label="Power meter unit"
                placeholder="kWh, Wh, W, kW"
                value={newMeterUnit}
                onChange={(e) => setNewMeterUnit(e.target.value)}
              />
            </div>
            <div>
              <label className="text-xs font-medium block mb-1">
                Attribution Share (% · 1–100)
              </label>
              <input
                className="sh-input text-xs font-mono"
                type="number"
                min={1}
                max={100}
                step="0.01"
                aria-label="Power meter attribution share percent"
                value={newMeterSharePct}
                onChange={(e) => setNewMeterSharePct(e.target.value)}
                required
              />
            </div>
          </div>
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span className="text-xs font-mono" style={{ color: 'var(--sh-text-muted)' }}>
              {newMeterParsedBps !== null
                ? `Share: ${formatBpsPercent(newMeterParsedBps)} (${newMeterParsedBps} bps)`
                : 'Enter a percentage from 1 to 100.'}
            </span>
            <button
              type="submit"
              disabled={busy || selectableMeterResidents.length === 0}
              className="sh-btn-primary px-3 py-1.5 text-xs inline-flex items-center gap-1"
            >
              <Plus className="h-3.5 w-3.5" /> Attribute Device
            </button>
          </div>
        </form>

        {/* Attributed Devices Grouped by Resident */}
        {metersByResident.length === 0 ? (
          <p className="text-xs" style={{ color: 'var(--sh-text-muted)' }}>
            No power-metered devices attributed to residents yet. Discover Home Assistant sensors or enter a sensor.* entity ID above.
          </p>
        ) : (
          <div className="space-y-3">
            {metersByResident.map((group) => {
              const activeCount = group.meters.filter((m) => m.is_active).length;
              return (
                <div
                  key={group.resident_id}
                  className="rounded border p-3 space-y-2"
                  style={{ borderColor: 'var(--sh-border)' }}
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="text-xs font-semibold">
                      {group.resident_name}{' '}
                      <span className="font-mono font-normal" style={{ color: 'var(--sh-text-muted)' }}>
                        ({group.meters.length} {group.meters.length === 1 ? 'device' : 'devices'}
                        {activeCount !== group.meters.length ? ` · ${activeCount} active` : ''})
                      </span>
                    </div>
                  </div>
                  <div className="space-y-2">
                    {group.meters.map((meter) => {
                      const editResidentOptions = selectableMeterResidents.some(
                        (r) => r.id === editMeterResidentId
                      )
                        ? selectableMeterResidents
                        : [
                            ...selectableMeterResidents,
                            {
                              id: meter.resident_id,
                              display_name: meter.resident_name,
                              role: 'former_tenant' as const,
                            },
                          ];
                      return (
                        <div
                          key={meter.id}
                          className="p-2.5 rounded text-xs space-y-2"
                          style={{ backgroundColor: 'var(--sh-surface-muted)' }}
                        >
                          {editingMeterId === meter.id ? (
                            <form onSubmit={(e) => savePowerMeter(e, meter)} className="space-y-2">
                              <div className="font-mono" style={{ color: 'var(--sh-text-muted)' }}>
                                {meter.ha_entity_id}
                              </div>
                              <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-5 gap-2">
                                <div>
                                  <label className="text-xs font-medium block mb-1">Resident</label>
                                  <select
                                    className="sh-input text-xs"
                                    aria-label="Edit meter resident"
                                    value={editMeterResidentId}
                                    onChange={(e) => setEditMeterResidentId(e.target.value)}
                                  >
                                    {editResidentOptions.map((r) => (
                                      <option key={r.id} value={r.id}>
                                        {r.display_name}
                                      </option>
                                    ))}
                                  </select>
                                </div>
                                <div>
                                  <label className="text-xs font-medium block mb-1">Device Label</label>
                                  <input
                                    className="sh-input text-xs"
                                    aria-label="Edit meter device label"
                                    value={editMeterLabel}
                                    onChange={(e) => setEditMeterLabel(e.target.value)}
                                    required
                                  />
                                </div>
                                <div>
                                  <label className="text-xs font-medium block mb-1">Meter Type</label>
                                  <select
                                    className="sh-input text-xs"
                                    aria-label="Edit meter type"
                                    value={editMeterKind}
                                    onChange={(e) => setEditMeterKind(e.target.value as MeterKind)}
                                  >
                                    <option value="energy_kwh">Energy (kWh/Wh)</option>
                                    <option value="power_w">Power (W/kW)</option>
                                  </select>
                                </div>
                                <div>
                                  <label className="text-xs font-medium block mb-1">Unit</label>
                                  <input
                                    className="sh-input text-xs font-mono"
                                    aria-label="Edit meter unit"
                                    value={editMeterUnit}
                                    onChange={(e) => setEditMeterUnit(e.target.value)}
                                  />
                                </div>
                                <div>
                                  <label className="text-xs font-medium block mb-1">Share (%)</label>
                                  <input
                                    className="sh-input text-xs font-mono"
                                    type="number"
                                    min={1}
                                    max={100}
                                    step="0.01"
                                    aria-label="Edit meter share percent"
                                    value={editMeterSharePct}
                                    onChange={(e) => setEditMeterSharePct(e.target.value)}
                                    required
                                  />
                                </div>
                              </div>
                              <div className="flex flex-wrap items-center justify-between gap-2">
                                <label className="text-xs inline-flex items-center gap-1.5">
                                  <input
                                    type="checkbox"
                                    aria-label="Edit meter active"
                                    checked={editMeterActive}
                                    onChange={(e) => setEditMeterActive(e.target.checked)}
                                  />
                                  Active attribution
                                </label>
                                <div className="flex gap-1.5">
                                  <button
                                    type="button"
                                    onClick={() => setEditingMeterId(null)}
                                    className="sh-btn-secondary px-2.5 py-1 text-xs"
                                  >
                                    Cancel
                                  </button>
                                  <button
                                    type="submit"
                                    disabled={busy}
                                    className="sh-btn-primary px-3 py-1 text-xs"
                                  >
                                    Save Device
                                  </button>
                                </div>
                              </div>
                            </form>
                          ) : (
                            <div className="flex flex-wrap items-center justify-between gap-2">
                              <div className="space-y-0.5">
                                <div className="flex flex-wrap items-center gap-1.5">
                                  <span className="font-semibold">{meter.device_label}</span>
                                  <span className="font-mono" style={{ color: 'var(--sh-text-muted)' }}>
                                    {meter.ha_entity_id}
                                  </span>
                                </div>
                                <div className="flex flex-wrap items-center gap-1.5 font-mono">
                                  <span
                                    className="px-1.5 py-0.5 rounded"
                                    style={{
                                      backgroundColor: 'var(--sh-info-soft)',
                                      color: 'var(--sh-info)',
                                    }}
                                  >
                                    {METER_KIND_LABELS[meter.meter_kind]}
                                    {meter.unit_of_measurement ? ` · ${meter.unit_of_measurement}` : ''}
                                  </span>
                                  <span
                                    className="px-1.5 py-0.5 rounded"
                                    style={{
                                      backgroundColor: 'var(--sh-accent-soft)',
                                      color: 'var(--sh-text)',
                                    }}
                                  >
                                    {formatBpsPercent(meter.attribution_pct_bps)}
                                    {meter.attribution_pct_bps < 10000 ? ' shared' : ''}
                                  </span>
                                  <span
                                    className="px-1.5 py-0.5 rounded"
                                    style={
                                      meter.is_active
                                        ? {
                                            backgroundColor: 'var(--sh-success-soft)',
                                            color: 'var(--sh-success)',
                                          }
                                        : {
                                            backgroundColor: 'var(--sh-warn-soft)',
                                            color: 'var(--sh-warn)',
                                          }
                                    }
                                  >
                                    {meter.is_active ? 'Active' : 'Paused'}
                                  </span>
                                </div>
                              </div>
                              <div className="flex flex-wrap items-center gap-1.5">
                                <button
                                  type="button"
                                  disabled={busy}
                                  onClick={() => startEditMeter(meter)}
                                  className="sh-btn-secondary px-2 py-1 text-xs inline-flex items-center gap-1"
                                  aria-label={`Edit meter ${meter.device_label}`}
                                >
                                  <Pencil className="h-3 w-3" /> Edit
                                </button>
                                <button
                                  type="button"
                                  disabled={busy}
                                  onClick={() => togglePowerMeterActive(meter)}
                                  className="sh-btn-secondary px-2 py-1 text-xs inline-flex items-center gap-1"
                                  aria-label={`${meter.is_active ? 'Pause' : 'Resume'} meter ${meter.device_label}`}
                                >
                                  {meter.is_active ? (
                                    <>
                                      <Pause className="h-3 w-3" /> Pause
                                    </>
                                  ) : (
                                    <>
                                      <Play className="h-3 w-3" /> Resume
                                    </>
                                  )}
                                </button>
                                <button
                                  type="button"
                                  disabled={busy}
                                  onClick={() => deletePowerMeter(meter)}
                                  className="sh-btn-secondary px-2 py-1 text-xs inline-flex items-center gap-1"
                                  style={{ color: 'var(--sh-danger)' }}
                                  aria-label={`Delete meter ${meter.device_label}`}
                                >
                                  <Trash2 className="h-3 w-3" /> Delete
                                </button>
                              </div>
                            </div>
                          )}
                        </div>
                      );
                    })}
                  </div>
                </div>
              );
            })}
          </div>
        )}
      </div>

      {/* Rooms & Sub-Meter Weights */}
      <div className="sh-card p-4 space-y-3">
        <div>
          <h2 className="text-sm font-semibold flex items-center gap-2">
            <Building2 className="h-4 w-4" />
            Rooms & Sub-Meter Weights ({rooms.length})
          </h2>
          <p className="text-xs" style={{ color: 'var(--sh-text-muted)' }}>
            Adjust room milli-weights (1000 = 1.00×), base rent, active status, or Home Assistant sub-meter entity IDs inline.
          </p>
          <p className="text-xs mt-1" style={{ color: 'var(--sh-text-muted)' }}>
            Room sub-meters are optional room-level fallbacks. Attribute individual appliances, smart plugs, or circuits directly to people in the Power-Metered Devices section above.
          </p>
        </div>
        {rooms.length === 0 ? (
          <p className="text-xs" style={{ color: 'var(--sh-text-muted)' }}>
            No rooms configured yet.
          </p>
        ) : (
          <div className="space-y-2">
            {rooms.map((room) => (
              <div
                key={room.id}
                className="p-2.5 rounded text-xs space-y-2"
                style={{ backgroundColor: 'var(--sh-surface-muted)' }}
              >
                {editingRoomId === room.id ? (
                  <form onSubmit={(e) => saveRoom(e, room.id)} className="space-y-2">
                    <div className="grid grid-cols-1 sm:grid-cols-4 gap-2">
                      <div>
                        <label className="text-xs font-medium block mb-1">Room Name</label>
                        <input
                          className="sh-input text-xs"
                          aria-label="Edit room name"
                          value={editRoomName}
                          onChange={(e) => setEditRoomName(e.target.value)}
                          required
                        />
                      </div>
                      <div>
                        <label className="text-xs font-medium block mb-1">Milli-Weight</label>
                        <input
                          className="sh-input text-xs font-mono"
                          type="number"
                          min={1}
                          aria-label="Edit room milli-weight"
                          value={editRoomWeight}
                          onChange={(e) => setEditRoomWeight(e.target.value)}
                          required
                        />
                      </div>
                      <div>
                        <label className="text-xs font-medium block mb-1">Base Rent ({defaultCurrency})</label>
                        <input
                          className="sh-input text-xs font-mono"
                          aria-label="Edit room base rent"
                          placeholder="e.g. 280.00"
                          value={editRoomBaseRent}
                          onChange={(e) => setEditRoomBaseRent(e.target.value)}
                        />
                      </div>
                      <div>
                        <label className="text-xs font-medium block mb-1">Sub-meter Entity ID</label>
                        <input
                          className="sh-input text-xs font-mono"
                          aria-label="Edit room sub-meter entity"
                          placeholder="sensor.room_kwh"
                          value={editRoomSubmeter}
                          onChange={(e) => setEditRoomSubmeter(e.target.value)}
                        />
                      </div>
                    </div>
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <label className="text-xs inline-flex items-center gap-1.5">
                        <input
                          type="checkbox"
                          checked={editRoomActive}
                          onChange={(e) => setEditRoomActive(e.target.checked)}
                        />
                        Active room
                      </label>
                      <div className="flex gap-1.5">
                        <button
                          type="button"
                          onClick={() => setEditingRoomId(null)}
                          className="sh-btn-secondary px-2.5 py-1 text-xs"
                        >
                          Cancel
                        </button>
                        <button
                          type="submit"
                          disabled={busy}
                          className="sh-btn-primary px-3 py-1 text-xs"
                        >
                          Save Room
                        </button>
                      </div>
                    </div>
                  </form>
                ) : (
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div>
                      <span className="font-semibold">{room.name}</span>
                      <span className="ml-2 font-mono" style={{ color: 'var(--sh-text-muted)' }}>
                        Weight {room.weight_milli}
                        {room.base_rent_cents !== null && room.base_rent_cents !== undefined
                          ? ` · Rent ${formatMinorUnits(room.base_rent_cents, defaultCurrency)}`
                          : ''}
                        {room.ha_submeter_entity_id ? ` · ${room.ha_submeter_entity_id}` : ''}
                      </span>
                    </div>
                    <div className="flex items-center gap-2">
                      <span
                        className="font-mono text-xs px-2 py-0.5 rounded"
                        style={
                          room.is_active
                            ? { backgroundColor: 'var(--sh-success-soft)', color: 'var(--sh-success)' }
                            : { backgroundColor: 'var(--sh-warn-soft)', color: 'var(--sh-warn)' }
                        }
                      >
                        {room.is_active ? 'Active' : 'Inactive'}
                      </span>
                      <button
                        type="button"
                        onClick={() => startEditRoom(room)}
                        className="sh-btn-secondary px-2 py-1 text-xs inline-flex items-center gap-1"
                        aria-label={`Edit room ${room.name}`}
                      >
                        <Pencil className="h-3 w-3" /> Edit Room
                      </button>
                    </div>
                  </div>
                )}
              </div>
            ))}
          </div>
        )}
      </div>

      {/* Encrypted Secret Vault */}
      <div className="sh-card p-4 space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h2 className="text-sm font-semibold flex items-center gap-2">
            <Lock className="h-4 w-4" />
            Encrypted Secret Vault (/data/vault.db · Write-Only Masked)
          </h2>
          {sysInfo?.vault_locked && me.auth_channel === 'ingress' && (
            <form onSubmit={unlockVault} className="flex gap-2">
              <input
                type="password"
                className="sh-input text-xs w-44"
                placeholder="Key Mode 2 Passphrase"
                value={unlockPass}
                onChange={(e) => setUnlockPass(e.target.value)}
              />
              <button type="submit" className="sh-btn-primary px-3 py-1 text-xs inline-flex items-center gap-1">
                <Unlock className="h-3.5 w-3.5" /> Unlock
              </button>
            </form>
          )}
        </div>

        <form onSubmit={addSecret} className="grid grid-cols-1 sm:grid-cols-4 gap-2">
          <select className="sh-input text-xs" value={secCategory} onChange={(e) => setSecCategory(e.target.value)}>
            <option value="email_imap">email_imap</option>
            <option value="email_oauth">email_oauth</option>
            <option value="bank_up">bank_up</option>
            <option value="bank_cdr">bank_cdr</option>
            <option value="webhook_hmac">webhook_hmac</option>
            <option value="llm_api">llm_api</option>
            <option value="pdf_password">pdf_password</option>
          </select>
          <input className="sh-input text-xs" placeholder="Label" value={secLabel} onChange={(e) => setSecLabel(e.target.value)} required />
          <input className="sh-input text-xs" type="password" placeholder="Secret Value (write-only)" value={secPlain} onChange={(e) => setSecPlain(e.target.value)} required />
          <button type="submit" disabled={busy} className="sh-btn-secondary px-3 py-1.5 text-xs inline-flex items-center justify-center gap-1">
            <Plus className="h-3.5 w-3.5" /> Store Secret
          </button>
        </form>

        <div className="space-y-1.5">
          {vaultSecrets.map((s) => (
            <div key={s.id} className="flex items-center justify-between p-2 rounded text-xs font-mono" style={{ backgroundColor: 'var(--sh-surface-muted)' }}>
              <div>
                <span className="font-semibold">{s.label}</span> ({s.category}) · {s.masked_hint} · v{s.key_version}
              </div>
              <button
                type="button"
                onClick={async () => {
                  setError(null);
                  try {
                    await apiFetch(`/api/v1/vault/${encodeURIComponent(s.id)}`, { method: 'DELETE' });
                    await loadSettings();
                  } catch (err: unknown) {
                    setError(err instanceof Error ? err.message : 'Failed to delete secret.');
                  }
                }}
                className="text-red-500 p-1"
                title="Delete secret"
              >
                <Trash2 className="h-3.5 w-3.5" />
              </button>
            </div>
          ))}
        </div>
      </div>

      {/* Resident Invites & Offboarding */}
      <div className="sh-card p-4 space-y-3">
        <h2 className="text-sm font-semibold flex items-center gap-2">
          <UserPlus className="h-4 w-4" />
          Residents & Single-Use Onboarding Invites ({residents.length})
        </h2>
        <div className="grid grid-cols-1 sm:grid-cols-3 gap-2">
          <select className="sh-input text-xs" value={inviteResId} onChange={(e) => setInviteResId(e.target.value)}>
            {residents.map((r) => (
              <option key={r.id} value={r.id}>{r.display_name} ({r.role})</option>
            ))}
          </select>
          <select className="sh-input text-xs" value={inviteRole} onChange={(e) => setInviteRole(e.target.value as 'member' | 'guest' | 'former_tenant')}>
            <option value="member">member</option>
            <option value="guest">guest (time-bounded)</option>
            <option value="former_tenant">former_tenant</option>
          </select>
          <button type="button" onClick={generateInvite} className="sh-btn-primary px-3 py-1.5 text-xs inline-flex items-center justify-center gap-1">
            <KeyRound className="h-3.5 w-3.5" /> Generate Invite Link
          </button>
        </div>
        {createdInvite && (
          <div className="p-2.5 rounded text-xs font-mono break-all" style={{ backgroundColor: 'var(--sh-surface-muted)' }}>
            Claim Path: {createdInvite.claim_url}
          </div>
        )}
        {residents.length > 0 && (
          <div className="space-y-1.5 pt-2 border-t" style={{ borderColor: 'var(--sh-border)' }}>
            {residents.map((r) => (
              <div key={r.id} className="flex flex-wrap items-center justify-between gap-2 p-2 rounded text-xs" style={{ backgroundColor: 'var(--sh-surface-muted)' }}>
                <div>
                  <span className="font-semibold">{r.display_name}</span>
                  <span className="ml-2 font-mono text-[11px]" style={{ color: 'var(--sh-text-muted)' }}>
                    {r.role} · {r.is_active ? 'active' : 'inactive'}
                  </span>
                </div>
                <div className="flex flex-wrap items-center gap-1.5">
                  <button
                    type="button"
                    onClick={async () => {
                      setError(null);
                      try {
                        const { blob } = await apiFetchBlob(`/api/v1/residents/${encodeURIComponent(r.id)}/onboarding-pack`);
                        const url = URL.createObjectURL(blob);
                        const a = document.createElement('a');
                        a.href = url;
                        a.download = `${r.display_name.toLowerCase().replace(/\s+/g, '-')}-onboarding-pack.pdf`;
                        a.click();
                        URL.revokeObjectURL(url);
                      } catch (err: unknown) {
                        setError(err instanceof Error ? err.message : 'Failed to download onboarding pack.');
                      }
                    }}
                    className="sh-btn-secondary px-2 py-1 text-[11px]"
                  >
                    Onboarding Pack
                  </button>
                  <button
                    type="button"
                    onClick={async () => {
                      setError(null);
                      try {
                        await apiFetch(`/api/v1/auth/sessions/${encodeURIComponent(r.id)}`, { method: 'DELETE' });
                        setNotice(`Revoked portal sessions for ${r.display_name}.`);
                      } catch (err: unknown) {
                        setError(err instanceof Error ? err.message : 'Failed to revoke sessions.');
                      }
                    }}
                    className="sh-btn-secondary px-2 py-1 text-[11px]"
                  >
                    Revoke Sessions
                  </button>
                  {r.is_active && r.id !== me.resident_id && (
                    <button
                      type="button"
                      onClick={async () => {
                        setError(null);
                        try {
                          await apiFetch(`/api/v1/residents/${encodeURIComponent(r.id)}/offboard`, {
                            method: 'POST',
                            body: { move_out_date: new Date().toISOString().slice(0, 10) },
                          });
                          setNotice(`Offboarded ${r.display_name} to former_tenant.`);
                          await loadSettings();
                        } catch (err: unknown) {
                          setError(err instanceof Error ? err.message : 'Failed to offboard resident.');
                        }
                      }}
                      className="sh-btn-secondary px-2 py-1 text-[11px]"
                    >
                      Offboard
                    </button>
                  )}
                </div>
              </div>
            ))}
          </div>
        )}
      </div>

      {/* Email & Vendors + Portable Archive */}
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
        <div className="sh-card p-4 space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h2 className="text-sm font-semibold flex items-center gap-2">
              <Mail className="h-4 w-4" /> Email Ingestion Accounts ({emailAccounts.length})
            </h2>
            <button
              type="button"
              onClick={() => setShowAddEmail((prev) => !prev)}
              className="sh-btn-secondary px-2.5 py-1 text-xs inline-flex items-center gap-1"
            >
              <Plus className="h-3.5 w-3.5" /> {showAddEmail ? 'Close' : 'Add Email Account'}
            </button>
          </div>

          {showAddEmail && (
            <div className="space-y-3 rounded border p-3" style={{ borderColor: 'var(--sh-border)', backgroundColor: 'var(--sh-surface-muted)' }}>
              <div className="flex flex-wrap gap-2">
                <button
                  type="button"
                  onClick={() => setNewEmailMode('gmail_oauth')}
                  className={newEmailMode === 'gmail_oauth' ? 'sh-btn-primary px-3 py-1 text-xs' : 'sh-btn-secondary px-3 py-1 text-xs'}
                >
                  Gmail (OAuth 2.0)
                </button>
                <button
                  type="button"
                  onClick={() => setNewEmailMode('imap')}
                  className={newEmailMode === 'imap' ? 'sh-btn-primary px-3 py-1 text-xs' : 'sh-btn-secondary px-3 py-1 text-xs'}
                >
                  Other IMAP (App Password)
                </button>
              </div>
              {newEmailMode === 'gmail_oauth' ? (
                <GmailOAuthConnectPanel
                  onConnected={async () => {
                    setNotice('Gmail OAuth 2.0 connected and encrypted in vault.');
                    setShowAddEmail(false);
                    await loadSettings();
                  }}
                  onAccountCreated={async () => {
                    await loadSettings();
                  }}
                  onError={(msg) => setError(msg)}
                />
              ) : (
                <form
                  onSubmit={async (e) => {
                    e.preventDefault();
                    if (!newImapAddr.trim() || !newImapPass) return;
                    setBusy(true);
                    setError(null);
                    try {
                      const sec = await apiFetch<{ id: string }>('/api/v1/vault', {
                        method: 'POST',
                        body: {
                          category: 'email_imap',
                          label: `IMAP ${newImapAddr.trim()}`,
                          plaintext_value: newImapPass,
                        },
                      });
                      await apiFetch('/api/v1/email/accounts', {
                        method: 'POST',
                        body: {
                          label: `IMAP ${newImapAddr.trim()}`,
                          channel_type: 'imap_app_password',
                          email_address: newImapAddr.trim(),
                          imap_host: newImapHost.trim() || 'imap.fastmail.com',
                          imap_port: 993,
                          vault_secret_id: sec.id,
                        },
                      });
                      setNewImapAddr('');
                      setNewImapPass('');
                      setShowAddEmail(false);
                      setNotice('IMAP email account added.');
                      await loadSettings();
                    } catch (err: unknown) {
                      setError(err instanceof Error ? err.message : 'Failed to add IMAP account.');
                    } finally {
                      setBusy(false);
                    }
                  }}
                  className="grid grid-cols-1 sm:grid-cols-3 gap-2"
                >
                  <input
                    className="sh-input text-xs font-mono"
                    value={newImapHost}
                    onChange={(e) => setNewImapHost(e.target.value)}
                    placeholder="imap.fastmail.com"
                    required
                  />
                  <input
                    className="sh-input text-xs"
                    type="email"
                    value={newImapAddr}
                    onChange={(e) => setNewImapAddr(e.target.value)}
                    placeholder="bills@house.tld"
                    required
                  />
                  <div className="flex gap-2">
                    <input
                      className="sh-input text-xs flex-1"
                      type="password"
                      value={newImapPass}
                      onChange={(e) => setNewImapPass(e.target.value)}
                      placeholder="App Password"
                      required
                    />
                    <button type="submit" disabled={busy} className="sh-btn-primary px-3 py-1 text-xs">
                      Add
                    </button>
                  </div>
                </form>
              )}
            </div>
          )}

          {emailAccounts.map((acc) => (
            <div key={acc.id} className="space-y-2 p-2.5 rounded text-xs" style={{ backgroundColor: 'var(--sh-surface-muted)' }}>
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div>
                  <div className="font-semibold">{acc.label} ({acc.email_address})</div>
                  <div style={{ color: 'var(--sh-text-muted)' }}>
                    {acc.channel_type} · {acc.status}
                    {acc.oauth_refresh_expires_at ? ` · OAuth expires ${acc.oauth_refresh_expires_at}` : ''}
                  </div>
                </div>
                <div className="flex flex-wrap items-center gap-1.5">
                  {acc.channel_type === 'byo_gcp_gmail' && (
                    <button
                      type="button"
                      onClick={() => setReauthAccountId((prev) => (prev === acc.id ? null : acc.id))}
                      className="sh-btn-secondary px-2 py-1 text-xs inline-flex items-center gap-1"
                    >
                      <KeyRound className="h-3 w-3" /> {reauthAccountId === acc.id ? 'Hide OAuth' : 'Connect / Re-auth OAuth'}
                    </button>
                  )}
                  {acc.channel_type === 'ms_graph_device_code' && (
                    <button
                      type="button"
                      onClick={async () => {
                        setError(null);
                        try {
                          const dc = await apiFetch<{ user_code: string; verification_uri: string }>(
                            `/api/v1/email/accounts/${encodeURIComponent(acc.id)}/device-code/start`,
                            { method: 'POST', body: {} }
                          );
                          setDeviceCodeInfo({ accountId: acc.id, ...dc });
                        } catch (err: unknown) {
                          setError(err instanceof Error ? err.message : 'Device code start failed.');
                        }
                      }}
                      className="sh-btn-secondary px-2 py-1 text-xs inline-flex items-center gap-1"
                    >
                      <KeyRound className="h-3 w-3" /> Device Code
                    </button>
                  )}
                  <button
                    type="button"
                    onClick={async () => {
                      setError(null);
                      try {
                        await apiFetch(`/api/v1/email/accounts/${encodeURIComponent(acc.id)}/sync`, { method: 'POST' });
                        setNotice(`Triggered sync for ${acc.label}.`);
                        await loadSettings();
                      } catch (err: unknown) {
                        setError(err instanceof Error ? err.message : 'Email sync failed.');
                      }
                    }}
                    className="sh-btn-secondary px-2 py-1 text-xs inline-flex items-center gap-1"
                  >
                    <RefreshCw className="h-3 w-3" /> Sync
                  </button>
                  {acc.channel_type === 'ms_graph_device_code' && (
                    <button
                      type="button"
                      onClick={async () => {
                        setError(null);
                        try {
                          const dc = await apiFetch<{ user_code: string; verification_uri: string }>(
                            `/api/v1/email/accounts/${encodeURIComponent(acc.id)}/device-code/start`,
                            { method: 'POST', body: {} }
                          );
                          setDeviceCodeInfo({ accountId: acc.id, ...dc });
                        } catch (err: unknown) {
                          setError(err instanceof Error ? err.message : 'Device code start failed.');
                        }
                      }}
                      className="sh-btn-secondary px-2 py-1 text-xs inline-flex items-center gap-1"
                    >
                      <KeyRound className="h-3 w-3" /> Device Code
                    </button>
                  )}
                  <button
                    type="button"
                    onClick={async () => {
                      setError(null);
                      try {
                        await apiFetch(`/api/v1/email/accounts/${encodeURIComponent(acc.id)}`, { method: 'DELETE' });
                        if (reauthAccountId === acc.id) setReauthAccountId(null);
                        await loadSettings();
                      } catch (err: unknown) {
                        setError(err instanceof Error ? err.message : 'Failed to delete email account.');
                      }
                    }}
                    className="text-red-500 p-1"
                    title="Delete email account"
                  >
                    <Trash2 className="h-3.5 w-3.5" />
                  </button>
                </div>
              </div>
              {deviceCodeInfo && deviceCodeInfo.accountId === acc.id && (
                <div className="p-2 rounded border space-y-1.5" style={{ borderColor: 'var(--sh-border)' }}>
                  <div>
                    Enter code <strong className="font-mono">{deviceCodeInfo.user_code}</strong> at{' '}
                    <a href={deviceCodeInfo.verification_uri} target="_blank" rel="noreferrer" className="underline">
                      {deviceCodeInfo.verification_uri}
                    </a>
                  </div>
                  <button
                    type="button"
                    onClick={async () => {
                      setError(null);
                      try {
                        await apiFetch(
                          `/api/v1/email/accounts/${encodeURIComponent(acc.id)}/device-code/poll`,
                          { method: 'POST', body: {} }
                        );
                        setDeviceCodeInfo(null);
                        setNotice(`Microsoft Graph connected for ${acc.email_address}.`);
                        await loadSettings();
                      } catch (err: unknown) {
                        setError(err instanceof Error ? err.message : 'Device code poll failed.');
                      }
                    }}
                    className="sh-btn-primary px-2.5 py-1 text-xs"
                  >
                    Complete Sign-In
                  </button>
                </div>
              )}
              {acc.channel_type === 'byo_gcp_gmail' && reauthAccountId === acc.id && (
                <GmailOAuthConnectPanel
                  existingAccountId={acc.id}
                  initialEmail={acc.email_address}
                  requireClientCredentials={false}
                  onConnected={async () => {
                    setNotice(`Gmail OAuth updated for ${acc.email_address}.`);
                    setReauthAccountId(null);
                    await loadSettings();
                  }}
                  onError={(msg) => setError(msg)}
                />
              )}
            </div>
          ))}
        </div>

        <div className="sh-card p-4 space-y-3">
          <h2 className="text-sm font-semibold">Vendors ({vendors.length}) & Portable Archive</h2>
          {vendors.length === 0 ? (
            <p className="text-xs" style={{ color: 'var(--sh-text-muted)' }}>
              No vendor profiles registered yet.
            </p>
          ) : (
            <div className="space-y-2">
              {vendors.map((vendor) => (
                <div
                  key={vendor.id}
                  className="p-2.5 rounded text-xs space-y-2"
                  style={{ backgroundColor: 'var(--sh-surface-muted)' }}
                >
                  {editingVendorId === vendor.id ? (
                    <form onSubmit={(e) => saveVendor(e, vendor)} className="space-y-2">
                      <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
                        <div>
                          <label className="text-xs font-medium block mb-1">Vendor Name</label>
                          <input
                            className="sh-input text-xs"
                            aria-label="Edit vendor name"
                            value={editVendorName}
                            onChange={(e) => setEditVendorName(e.target.value)}
                            required
                          />
                        </div>
                        <div>
                          <label className="text-xs font-medium block mb-1">Category</label>
                          <select
                            className="sh-input text-xs"
                            aria-label="Edit vendor category"
                            value={editVendorCategory}
                            onChange={(e) => setEditVendorCategory(e.target.value as BillCategory)}
                          >
                            {BILL_CATEGORIES.map((cat) => (
                              <option key={cat} value={cat}>
                                {cat}
                              </option>
                            ))}
                          </select>
                        </div>
                        <div>
                          <label className="text-xs font-medium block mb-1">Payment Method</label>
                          <select
                            className="sh-input text-xs"
                            aria-label="Edit vendor payment method"
                            value={editVendorPaymentMethod}
                            onChange={(e) => setEditVendorPaymentMethod(e.target.value as PaymentMethod)}
                          >
                            {PAYMENT_METHODS.map((pm) => (
                              <option key={pm} value={pm}>
                                {pm}
                              </option>
                            ))}
                          </select>
                        </div>
                        <div>
                          <label className="text-xs font-medium block mb-1">BPAY Biller Code</label>
                          <input
                            className="sh-input text-xs font-mono"
                            aria-label="Edit vendor BPAY biller code"
                            placeholder="e.g. 12345"
                            value={editVendorBpay}
                            onChange={(e) => setEditVendorBpay(e.target.value)}
                          />
                        </div>
                      </div>
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <div className="flex flex-wrap items-center gap-3">
                          <label className="text-xs inline-flex items-center gap-1.5">
                            <input
                              type="checkbox"
                              checked={editVendorAutoApprove}
                              onChange={(e) => setEditVendorAutoApprove(e.target.checked)}
                            />
                            Auto-approve bills
                          </label>
                          <label className="text-xs inline-flex items-center gap-1.5">
                            <span>Threshold</span>
                            <input
                              className="sh-input text-xs font-mono w-20"
                              type="number"
                              min={0}
                              max={1}
                              step={0.05}
                              aria-label="Edit vendor auto-approve threshold"
                              value={editVendorThreshold}
                              onChange={(e) => setEditVendorThreshold(e.target.value)}
                            />
                          </label>
                        </div>
                        <div className="flex gap-1.5">
                          <button
                            type="button"
                            onClick={() => setEditingVendorId(null)}
                            className="sh-btn-secondary px-2.5 py-1 text-xs"
                          >
                            Cancel
                          </button>
                          <button
                            type="submit"
                            disabled={busy}
                            className="sh-btn-primary px-3 py-1 text-xs"
                          >
                            Save Vendor
                          </button>
                        </div>
                      </div>
                    </form>
                  ) : (
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div>
                        <div className="font-semibold">{vendor.vendor_name}</div>
                        <div className="font-mono" style={{ color: 'var(--sh-text-muted)' }}>
                          {vendor.category} · {vendor.default_payment_method}
                          {vendor.bpay_biller_code ? ` · BPAY ${vendor.bpay_biller_code}` : ''}
                          {' · '}
                          {vendor.auto_approve_enabled ? 'Auto-approve on' : 'Manual review'}
                        </div>
                      </div>
                      <button
                        type="button"
                        onClick={() => startEditVendor(vendor)}
                        className="sh-btn-secondary px-2 py-1 text-xs inline-flex items-center gap-1"
                        aria-label={`Edit vendor ${vendor.vendor_name}`}
                      >
                        <Pencil className="h-3 w-3" /> Edit Vendor
                      </button>
                    </div>
                  )}
                </div>
              ))}
            </div>
          )}

          <div className="pt-2 border-t space-y-2" style={{ borderColor: 'var(--sh-border)' }}>
            <p className="text-xs" style={{ color: 'var(--sh-text-muted)' }}>
              Export an AES-256-GCM encrypted household archive excluding plaintext secrets.
            </p>
            <div className="flex flex-wrap gap-2">
              <button type="button" onClick={downloadArchive} className="sh-btn-secondary px-3 py-1.5 text-xs inline-flex items-center gap-1.5">
                <Download className="h-3.5 w-3.5" /> Export Encrypted Archive (.sharc)
              </button>
              <label className="sh-btn-secondary px-3 py-1.5 text-xs inline-flex items-center gap-1.5 cursor-pointer">
                <span>Import Archive (.sharc)</span>
                <input
                  type="file"
                  accept=".sharc,.json"
                  className="hidden"
                  onChange={async (e) => {
                    const file = e.target.files?.[0];
                    if (!file) return;
                    setBusy(true);
                    setError(null);
                    try {
                      const fd = new FormData();
                      fd.append('file', file);
                      await apiFetch('/api/v1/system/import-archive', { method: 'POST', body: fd });
                      setNotice('Archive imported.');
                      await loadSettings();
                    } catch (err: unknown) {
                      setError(err instanceof Error ? err.message : 'Archive import failed.');
                    } finally {
                      setBusy(false);
                      e.target.value = '';
                    }
                  }}
                />
              </label>
            </div>
          </div>
        </div>
      </div>
    </div>
  );
}

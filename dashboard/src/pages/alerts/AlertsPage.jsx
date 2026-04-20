import { useEffect, useMemo, useState } from 'react';
import { AlertTriangle, CheckCircle, XCircle, Info, Bell, Trash2, Check } from 'lucide-react';
import Card from '@/components/ui/Card';
import Badge from '@/components/ui/Badge';
import Input, { Select } from '@/components/ui/Input';
import { useTelemetryStore } from '@/stores/telemetryStore';
import { useFleetStore } from '@/stores/fleetStore';
import { alertAPI } from '@/lib/api/endpoints';
import { VEHICLE_TYPES } from '@/config/constants';

const severityConfig = {
  emergency: { icon: XCircle, color: 'text-red-400', bg: 'bg-red-500/10', border: 'border-red-500/20', badge: 'red' },
  critical: { icon: XCircle, color: 'text-red-400', bg: 'bg-red-500/10', border: 'border-red-500/20', badge: 'red' },
  warning: { icon: AlertTriangle, color: 'text-amber-400', bg: 'bg-amber-500/10', border: 'border-amber-500/20', badge: 'amber' },
  info: { icon: Info, color: 'text-blue-400', bg: 'bg-blue-500/10', border: 'border-blue-500/20', badge: 'blue' },
  success: { icon: CheckCircle, color: 'text-emerald-400', bg: 'bg-emerald-500/10', border: 'border-emerald-500/20', badge: 'green' },
};

function getAlertTimestamp(alert) {
  const value = alert?.created_at ?? alert?.timestamp ?? alert?.receivedAt;
  if (!value) return null;
  if (typeof value === 'number') return new Date(value);
  const parsed = new Date(value);
  return Number.isNaN(parsed.getTime()) ? null : parsed;
}

function getEndOfDayDate(dateStr) {
  if (!dateStr) return null;
  // Interpret YYYY-MM-DD as local date.
  const [y, m, d] = dateStr.split('-').map((n) => Number(n));
  if (!y || !m || !d) return null;
  return new Date(y, m - 1, d, 23, 59, 59, 999);
}

function getStartOfDayDate(dateStr) {
  if (!dateStr) return null;
  const [y, m, d] = dateStr.split('-').map((n) => Number(n));
  if (!y || !m || !d) return null;
  return new Date(y, m - 1, d, 0, 0, 0, 0);
}

export default function AlertsPage() {
  const liveAlerts = useTelemetryStore((s) => s.alerts);
  const acknowledgeLiveAlert = useTelemetryStore((s) => s.acknowledgeAlert);
  const dismissLiveAlert = useTelemetryStore((s) => s.dismissAlert);

  const vehicles = useFleetStore((s) => s.vehicles);
  const fetchVehicles = useFleetStore((s) => s.fetchVehicles);

  const [historyAlerts, setHistoryAlerts] = useState([]);
  const [historyState, setHistoryState] = useState({ state: 'idle', error: null });

  const [severityFilter, setSeverityFilter] = useState('all');
  const [fromDate, setFromDate] = useState('');
  const [toDate, setToDate] = useState('');
  const [vehicleIdFilter, setVehicleIdFilter] = useState('all');
  const [vehicleTypeFilter, setVehicleTypeFilter] = useState('all');
  const [onlineFilter, setOnlineFilter] = useState('all');

  useEffect(() => {
    fetchVehicles();
  }, [fetchVehicles]);

  useEffect(() => {
    let active = true;
    const loadHistory = async () => {
      setHistoryState({ state: 'loading', error: null });
      try {
        const { data } = await alertAPI.list({ limit: 500 });
        if (!active) return;
        setHistoryAlerts(Array.isArray(data) ? data : data?.items || []);
        setHistoryState({ state: 'ready', error: null });
      } catch (err) {
        if (!active) return;
        setHistoryState({ state: 'error', error: err?.message || 'Failed to load alerts' });
      }
    };
    loadHistory();
    return () => {
      active = false;
    };
  }, []);

  const mergedAlerts = useMemo(() => {
    const byId = new Map();
    for (const alert of liveAlerts || []) {
      if (!alert?.id) continue;
      byId.set(alert.id, alert);
    }
    for (const alert of historyAlerts || []) {
      if (!alert?.id) continue;
      const existing = byId.get(alert.id);
      byId.set(alert.id, { ...existing, ...alert });
    }
    return Array.from(byId.values()).sort((a, b) => {
      const at = getAlertTimestamp(a)?.getTime() ?? 0;
      const bt = getAlertTimestamp(b)?.getTime() ?? 0;
      return bt - at;
    });
  }, [historyAlerts, liveAlerts]);

  const filteredAlerts = useMemo(() => {
    const start = getStartOfDayDate(fromDate);
    const end = getEndOfDayDate(toDate);

    return mergedAlerts.filter((alert) => {
      if (severityFilter === 'unread' && alert.acknowledged) return false;
      if (severityFilter !== 'all' && severityFilter !== 'unread' && alert.severity !== severityFilter) return false;

      const ts = getAlertTimestamp(alert);
      if (start && (!ts || ts < start)) return false;
      if (end && (!ts || ts > end)) return false;

      if (vehicleIdFilter !== 'all' && alert.vehicle_id !== vehicleIdFilter) return false;

      if (vehicleTypeFilter !== 'all' || onlineFilter !== 'all') {
        const vehicle = vehicles.find((v) => v.id === alert.vehicle_id);
        if (!vehicle) return false;
        if (vehicleTypeFilter !== 'all' && vehicle.type !== vehicleTypeFilter) return false;
        if (onlineFilter === 'online' && vehicle.status === 'offline') return false;
        if (onlineFilter === 'offline' && vehicle.status !== 'offline') return false;
      }

      return true;
    });
  }, [fromDate, mergedAlerts, onlineFilter, severityFilter, toDate, vehicleIdFilter, vehicleTypeFilter, vehicles]);

  const vehicleTypeOptions = useMemo(() => (
    [{ value: 'all', label: 'All' }, ...Object.values(VEHICLE_TYPES).map((type) => ({ value: type, label: type }))]
  ), []);

  const connectionOptions = useMemo(() => (
    [
      { value: 'all', label: 'All' },
      { value: 'online', label: 'Online' },
      { value: 'offline', label: 'Offline' },
    ]
  ), []);

  const vehicleOptions = useMemo(() => (
    [{ value: 'all', label: 'All' }, ...vehicles.map((v) => ({ value: v.id, label: v.name || v.callsign || v.id }))]
  ), [vehicles]);

  const critCount = filteredAlerts.filter((a) => a.severity === 'critical' && !a.acknowledged).length;
  const warnCount = filteredAlerts.filter((a) => a.severity === 'warning' && !a.acknowledged).length;

  return (
    <div className="space-y-6">
      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-4">
        <div>
          <h1 className="text-2xl font-bold text-slate-100">Alert Center</h1>
          <p className="text-sm text-slate-400 mt-1">
            {filteredAlerts.length} alerts • {critCount} critical
            {historyState.state === 'loading' ? ' • loading history…' : ''}
          </p>
        </div>
      </div>

      {/* Summary Cards */}
      <div className="grid grid-cols-2 lg:grid-cols-4 gap-4">
        {[
          { label: 'Critical', count: critCount, color: 'red' },
          { label: 'Warnings', count: warnCount, color: 'amber' },
          { label: 'Total Alerts', count: filteredAlerts.length, color: 'blue' },
          { label: 'Acknowledged', count: filteredAlerts.filter((a) => a.acknowledged).length, color: 'green' },
        ].map(({ label, count, color }) => (
          <Card key={label}>
            <p className="text-sm text-slate-400">{label}</p>
            <p className={`text-2xl font-bold mt-1 text-${color}-400`}>{count}</p>
          </Card>
        ))}
      </div>

      {/* Filter Tabs */}
      <div className="flex gap-2 overflow-x-auto">
        {['all', 'unread', 'critical', 'warning', 'info'].map((f) => (
          <button key={f} onClick={() => setSeverityFilter(f)}
            className={`px-4 py-2 rounded-lg text-sm font-medium whitespace-nowrap transition-all ${
              severityFilter === f ? 'bg-blue-600/20 text-blue-400 border border-blue-500/30' : 'bg-slate-800 text-slate-400 border border-slate-700 hover:bg-slate-700'
            }`}>
            {f.charAt(0).toUpperCase() + f.slice(1)}
          </button>
        ))}
      </div>

      {/* Filters */}
      <Card>
        <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-5 gap-4">
          <Input
            label="From"
            type="date"
            value={fromDate}
            onChange={(e) => setFromDate(e.target.value)}
          />
          <Input
            label="To"
            type="date"
            value={toDate}
            onChange={(e) => setToDate(e.target.value)}
          />

          <Select
            label="Vehicle Type"
            value={vehicleTypeFilter}
            options={vehicleTypeOptions}
            onChange={(e) => setVehicleTypeFilter(e.target.value)}
          />

          <Select
            label="Connection"
            value={onlineFilter}
            options={connectionOptions}
            onChange={(e) => setOnlineFilter(e.target.value)}
          />

          <Select
            label="Vehicle"
            value={vehicleIdFilter}
            options={vehicleOptions}
            onChange={(e) => setVehicleIdFilter(e.target.value)}
          />
        </div>
        {historyState.state === 'error' && (
          <p className="text-sm text-red-300 mt-3">{historyState.error}</p>
        )}
      </Card>

      {/* Alert List */}
      <div className="space-y-2">
        {filteredAlerts.map((alert) => {
          const config = severityConfig[alert.severity] || severityConfig.info;
          const Icon = config.icon;
          const vehicleName = vehicles.find((v) => v.id === alert.vehicle_id)?.name;
          const ts = getAlertTimestamp(alert);

          const handleAcknowledge = async () => {
            try {
              const { data } = await alertAPI.acknowledge(alert.id);
              setHistoryAlerts((prev) => prev.map((a) => (a.id === alert.id ? data : a)));
              acknowledgeLiveAlert(alert.id);
            } catch {
              acknowledgeLiveAlert(alert.id);
            }
          };

          const handleDismiss = async () => {
            try {
              await alertAPI.dismiss(alert.id);
              setHistoryAlerts((prev) => prev.filter((a) => a.id !== alert.id));
              dismissLiveAlert(alert.id);
            } catch {
              dismissLiveAlert(alert.id);
            }
          };

          return (
            <div key={alert.id} className={`flex items-start gap-3 p-4 rounded-xl border ${config.bg} ${config.border} ${alert.acknowledged ? 'opacity-60' : ''}`}>
              <Icon className={`w-5 h-5 mt-0.5 shrink-0 ${config.color}`} />
              <div className="flex-1 min-w-0">
                <div className="flex items-center gap-2 mb-1">
                  <Badge color={config.badge}>{alert.severity}</Badge>
                  {vehicleName && <span className="text-xs text-slate-500">{vehicleName}</span>}
                  {alert.acknowledged && <Badge color="green">ACK</Badge>}
                </div>
                <p className="text-sm text-slate-200">{alert.message}</p>
                <p className="text-xs text-slate-500 mt-1">{ts ? ts.toLocaleString() : ''}</p>
              </div>
              <div className="flex gap-1 shrink-0">
                {!alert.acknowledged && (
                  <button onClick={handleAcknowledge} className="p-1.5 rounded-lg text-slate-500 hover:text-emerald-400 hover:bg-slate-700/50" title="Acknowledge">
                    <Check className="w-4 h-4" />
                  </button>
                )}
                <button onClick={handleDismiss} className="p-1.5 rounded-lg text-slate-500 hover:text-red-400 hover:bg-slate-700/50" title="Dismiss">
                  <Trash2 className="w-4 h-4" />
                </button>
              </div>
            </div>
          );
        })}
        {filteredAlerts.length === 0 && (
          <div className="text-center py-16">
            <Bell className="w-12 h-12 text-slate-600 mx-auto mb-3" />
            <p className="text-slate-400">No alerts to display</p>
          </div>
        )}
      </div>
    </div>
  );
}


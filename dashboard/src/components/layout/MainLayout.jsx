import { Link, Outlet } from 'react-router-dom';
import { Suspense, useEffect, useMemo } from 'react';
import { AlertTriangle, ArrowRight, CheckCircle2, X } from 'lucide-react';
import { clsx } from 'clsx';
import Sidebar from './Sidebar';
import Header from './Header';
import ToastContainer from '@/components/ui/Toast';
import CommandConfirmModal from '@/components/shared/CommandConfirmModal';
import ActionConfirmModal from '@/components/shared/ActionConfirmModal';
import ActionDetailsModal from '@/components/shared/ActionDetailsModal';
import { PageLoader } from '@/components/ui/Spinner';
import { useUIStore } from '@/stores/uiStore';
import { useAuthStore } from '@/stores/authStore';
import { useFleetStore } from '@/stores/fleetStore';
import { useMissionStore } from '@/stores/missionStore';
import { useTelemetryStore } from '@/stores/telemetryStore';
import { useAlertStream, useFleetTelemetryStream } from '@/lib/websocket/useTelemetryStream';

const MOCK_MODE_KEY = 'aero_mock_mode';

const isMockMode = () => {
  if (typeof window === 'undefined') return false;
  const stored = window.localStorage.getItem(MOCK_MODE_KEY);
  if (stored !== null) return stored === 'true';
  return import.meta.env.VITE_MOCK_MODE === 'true';
};

export default function MainLayout() {
  const collapsed = useUIStore((s) => s.sidebarCollapsed);
  const isAuthenticated = useAuthStore((s) => s.isAuthenticated);
  const vehicles = useFleetStore((s) => s.vehicles);
  const fetchVehicles = useFleetStore((s) => s.fetchVehicles);
  const fetchFleets = useFleetStore((s) => s.fetchFleets);
  const fetchMissions = useMissionStore((s) => s.fetchMissions);
  const alerts = useTelemetryStore((s) => s.alerts);
  const acknowledgeAlert = useTelemetryStore((s) => s.acknowledgeAlert);
  const dismissAlert = useTelemetryStore((s) => s.dismissAlert);

  const vehicleIds = useMemo(() => vehicles.map((v) => v.id), [vehicles]);
  const criticalAlert = useMemo(
    () => alerts.find((alert) => alert.severity === 'critical' && !alert.acknowledged) || null,
    [alerts]
  );

  useFleetTelemetryStream(vehicleIds);
  useAlertStream();

  useEffect(() => {
    if (!isAuthenticated) return;
    if (isMockMode()) return;
    fetchVehicles();
    fetchFleets();
    fetchMissions();
  }, [fetchVehicles, fetchFleets, fetchMissions, isAuthenticated]);

  return (
    <div className="min-h-screen bg-slate-950">
      <Sidebar />
      <div className={clsx('transition-all duration-300', collapsed ? 'lg:ml-[72px]' : 'lg:ml-[260px]')}>
        <Header />
        {criticalAlert && (
          <div className="sticky top-16 z-20 px-6 pt-4">
            <div className="flex flex-col gap-3 rounded-2xl border border-red-500/40 bg-red-500/10 px-4 py-3 shadow-lg shadow-red-950/20 backdrop-blur md:flex-row md:items-center md:justify-between">
              <div className="flex items-start gap-3 min-w-0">
                <AlertTriangle className="mt-0.5 h-5 w-5 shrink-0 text-red-300" />
                <div className="min-w-0">
                  <p className="text-sm font-semibold text-red-100">Critical alert active</p>
                  <p className="mt-1 truncate text-sm text-red-200/90">{criticalAlert.message}</p>
                  <p className="mt-1 text-xs text-red-200/70">{new Date(criticalAlert.timestamp).toLocaleString()}</p>
                </div>
              </div>
              <div className="flex flex-wrap items-center gap-2">
                <Link
                  to="/app/alerts"
                  className="inline-flex items-center gap-2 rounded-lg border border-red-400/30 bg-red-500/20 px-3 py-2 text-sm font-medium text-red-100 transition-colors hover:bg-red-500/30"
                >
                  View alerts
                  <ArrowRight className="h-4 w-4" />
                </Link>
                <button
                  type="button"
                  onClick={() => acknowledgeAlert(criticalAlert.id)}
                  className="inline-flex items-center gap-2 rounded-lg border border-slate-700 bg-slate-900/70 px-3 py-2 text-sm font-medium text-slate-100 transition-colors hover:bg-slate-800"
                >
                  <CheckCircle2 className="h-4 w-4 text-emerald-400" />
                  Acknowledge
                </button>
                <button
                  type="button"
                  onClick={() => dismissAlert(criticalAlert.id)}
                  className="inline-flex items-center rounded-lg border border-slate-700 bg-slate-900/70 p-2 text-slate-300 transition-colors hover:bg-slate-800 hover:text-white"
                  aria-label="Dismiss critical alert"
                >
                  <X className="h-4 w-4" />
                </button>
              </div>
            </div>
          </div>
        )}
        <main className="p-6">
          <Suspense fallback={<PageLoader />}>
            <Outlet />
          </Suspense>
        </main>
      </div>
      <ToastContainer />
      <CommandConfirmModal />
      <ActionConfirmModal />
      <ActionDetailsModal />
    </div>
  );
}


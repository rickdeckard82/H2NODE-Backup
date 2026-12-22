import { lazy, Suspense, type ReactNode } from "react";
import { createBrowserRouter, Navigate, Outlet } from "react-router-dom";
import { MfaGate } from "./components/MfaGate";
import { Spinner, ToastProvider } from "./components/ui";
import { AppShell } from "./layouts/AppShell";
import { useAuth, type Role } from "./lib/auth";

const LoginPage = lazy(() => import("./features/auth/LoginPage"));
const DashboardPage = lazy(() => import("./features/dashboard/DashboardPage"));
const ClientsPage = lazy(() => import("./features/clients/ClientsPage"));
const DevicesPage = lazy(() => import("./features/devices/DevicesPage"));
const MikrotikPage = lazy(() => import("./features/mikrotik/MikrotikPage"));
const MikrotikCredentialsPage = lazy(() => import("./features/mikrotik/MikrotikCredentialsPage"));
const MikrotikHelpPage = lazy(() => import("./features/help/MikrotikHelpPage"));
const UbiquitiHelpPage = lazy(() => import("./features/help/UbiquitiHelpPage"));
const FtpAccountsPage = lazy(() => import("./features/settings/FtpAccountsPage"));
const AccountsPage = lazy(() => import("./features/accounts/AccountsPage"));
const DownloadsPage = lazy(() => import("./features/downloads/DownloadsPage"));
const FirmwarePage = lazy(() => import("./features/firmware/FirmwarePage"));
const BackupsPage = lazy(() => import("./features/backups/BackupsPage"));
const ServerPage = lazy(() => import("./features/settings/ServerPage"));
const ZabbixPage = lazy(() => import("./features/settings/ZabbixPage"));
const SystemUsersPage = lazy(() => import("./features/system-users/SystemUsersPage"));
const AuditPage = lazy(() => import("./features/audit/AuditPage"));
const DecryptHelpPage = lazy(() => import("./features/help/DecryptHelpPage"));
const CpanelHelpPage = lazy(() => import("./features/help/CpanelHelpPage"));
const Unm2000HelpPage = lazy(() => import("./features/help/Unm2000HelpPage"));
const FtpFilesHelpPage = lazy(() => import("./features/help/FtpFilesHelpPage"));
const LinuxHelpPage = lazy(() => import("./features/help/LinuxHelpPage"));
const WindowsHelpPage = lazy(() => import("./features/help/WindowsHelpPage"));
const DatacomHelpPage = lazy(() => import("./features/help/DatacomHelpPage"));
const JuniperHelpPage = lazy(() => import("./features/help/JuniperHelpPage"));
const A10HelpPage = lazy(() => import("./features/help/A10HelpPage"));
const HuaweiHelpPage = lazy(() => import("./features/help/HuaweiHelpPage"));

function Loader() {
  return (
    <div className="flex h-screen items-center justify-center text-brand-600">
      <Spinner className="h-8 w-8" />
    </div>
  );
}

function Protected({ roles, children }: { roles?: Role[]; children: ReactNode }) {
  const { user, loading, can } = useAuth();
  if (loading) return <Loader />;
  if (!user) return <Navigate to="/login" replace />;
  if (roles && !can(...roles)) return <Navigate to="/" replace />;
  return <>{children}</>;
}

function Shell() {
  return (
    <ToastProvider>
      <Protected>
        <MfaGate>
          <AppShell>
            <Suspense fallback={<Loader />}>
              <Outlet />
            </Suspense>
          </AppShell>
        </MfaGate>
      </Protected>
    </ToastProvider>
  );
}

export const router = createBrowserRouter([
  {
    path: "/login",
    element: (
      <Suspense fallback={<Loader />}>
        <LoginPage />
      </Suspense>
    ),
  },
  {
    path: "/",
    element: <Shell />,
    children: [
      { index: true, element: <DashboardPage /> },
      { path: "clients", element: <ClientsPage /> },
      { path: "devices", element: <DevicesPage /> },
      { path: "mikrotik", element: <MikrotikPage key="mikrotik" /> },
      { path: "mikrotik/backups", element: <BackupsPage key="mikrotik" vendor="mikrotik" /> },
      {
        path: "mikrotik/credentials",
        element: (
          <Protected roles={["admin", "operator"]}>
            <MikrotikCredentialsPage key="mikrotik" />
          </Protected>
        ),
      },
      { path: "ubiquiti", element: <MikrotikPage key="ubiquiti" vendor="ubiquiti" /> },
      { path: "ubiquiti/backups", element: <BackupsPage key="ubiquiti" vendor="ubiquiti" /> },
      {
        path: "ubiquiti/credentials",
        element: (
          <Protected roles={["admin", "operator"]}>
            <MikrotikCredentialsPage key="ubiquiti" vendor="ubiquiti" />
          </Protected>
        ),
      },
      { path: "backups", element: <BackupsPage /> },
      { path: "accounts", element: <AccountsPage /> },
      { path: "downloads", element: <DownloadsPage /> },
      { path: "firmware", element: <FirmwarePage /> },
      {
        path: "settings/ftp-accounts",
        element: (
          <Protected roles={["admin"]}>
            <FtpAccountsPage />
          </Protected>
        ),
      },
      { path: "settings/server", element: <ServerPage /> },
      {
        path: "settings/zabbix",
        element: (
          <Protected roles={["admin"]}>
            <ZabbixPage />
          </Protected>
        ),
      },
      {
        path: "system-users",
        element: (
          <Protected roles={["admin"]}>
            <SystemUsersPage />
          </Protected>
        ),
      },
      {
        path: "audit",
        element: (
          <Protected roles={["admin"]}>
            <AuditPage />
          </Protected>
        ),
      },
      { path: "help/decrypt", element: <DecryptHelpPage /> },
      { path: "help/linux", element: <LinuxHelpPage /> },
      { path: "help/windows", element: <WindowsHelpPage /> },
      { path: "help/cpanel", element: <CpanelHelpPage /> },
      { path: "help/unm2000", element: <Unm2000HelpPage /> },
      { path: "help/ftp-files", element: <FtpFilesHelpPage /> },
      { path: "help/juniper", element: <JuniperHelpPage /> },
      { path: "help/a10", element: <A10HelpPage /> },
      { path: "help/huawei", element: <HuaweiHelpPage /> },
      { path: "help/datacom", element: <DatacomHelpPage /> },
      { path: "help/mikrotik", element: <MikrotikHelpPage /> },
      { path: "help/ubiquiti", element: <UbiquitiHelpPage /> },
      { path: "*", element: <Navigate to="/" replace /> },
    ],
  },
]);

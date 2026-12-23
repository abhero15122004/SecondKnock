import { useState } from "react";
import { NavLink, Outlet, useLocation } from "react-router-dom";
import {
  LayoutDashboard,
  Menu,
  MessageCircle,
  MessageSquare,
  Package,
  Settings,
  Truck,
  X,
} from "lucide-react";

const NAV_ITEMS = [
  { to: "/ops", label: "Dashboard", icon: LayoutDashboard, end: false },
  { to: "/shipments", label: "Shipments", icon: Package, end: false },
  { to: "/conversations", label: "Conversations", icon: MessageSquare, end: false },
  { to: "/chat", label: "Customer Chat", icon: MessageCircle, end: false },
  { to: "/settings", label: "Settings", icon: Settings, end: false },
];

const PAGE_TITLES: Record<string, { title: string; subtitle: string }> = {
  "/ops": {
    title: "Operations Dashboard",
    subtitle: "Failed deliveries, outcomes and cost",
  },
  "/shipments": {
    title: "Shipments",
    subtitle: "Search and filter failed deliveries",
  },
  "/conversations": {
    title: "Conversations",
    subtitle: "Customer chats and human takeover",
  },
  "/chat": {
    title: "Customer Chat",
    subtitle: "What the customer sees",
  },
  "/settings": {
    title: "Brand Settings",
    subtitle: "Agent tone, actions and languages for each brand",
  },
};

function pageTitle(pathname: string) {
  const [, section, awb] = pathname.split("/");
  if (section === "ops" && awb) {
    return { title: "Shipment", subtitle: "Chat, extracted details, TMS operations and timeline" };
  }
  return PAGE_TITLES[section ? `/${section}` : "/ops"];
}

export function Layout() {
  const [sidebarOpen, setSidebarOpen] = useState(false);
  const location = useLocation();
  const pageMeta = pageTitle(location.pathname) ?? {
    title: "Dellivery NDR Rescue",
    subtitle: "Operations Console",
  };

  return (
    <div className="flex min-h-screen bg-slate-50 text-slate-900">
      {/* Mobile backdrop */}
      {sidebarOpen && (
        <div
          className="fixed inset-0 z-30 bg-slate-900/50 lg:hidden"
          onClick={() => setSidebarOpen(false)}
          aria-hidden="true"
        />
      )}

      {/* Sidebar */}
      <aside
        className={`fixed inset-y-0 left-0 z-40 flex w-64 flex-col bg-slate-900 text-slate-100 transition-transform duration-200 lg:static lg:translate-x-0 ${
          sidebarOpen ? "translate-x-0" : "-translate-x-full"
        }`}
      >
        <div className="flex h-16 items-center justify-between border-b border-slate-800 px-5">
          <div className="flex items-center gap-2.5">
            <div className="flex h-8 w-8 items-center justify-center rounded-lg bg-indigo-500 text-white">
              <Truck className="h-4.5 w-4.5" />
            </div>
            <div>
              <div className="text-sm font-semibold leading-tight tracking-tight">
                Dellivery
              </div>
              <div className="text-[11px] font-medium text-slate-400">
                NDR Rescue
              </div>
            </div>
          </div>
          <button
            type="button"
            onClick={() => setSidebarOpen(false)}
            className="rounded-md p-1 text-slate-400 hover:bg-slate-800 hover:text-white lg:hidden"
            aria-label="Close sidebar"
          >
            <X className="h-5 w-5" />
          </button>
        </div>

        <nav className="flex-1 space-y-1 px-3 py-4">
          {NAV_ITEMS.map(({ to, label, icon: Icon, end }) => (
            <NavLink
              key={to}
              to={to}
              end={end}
              onClick={() => setSidebarOpen(false)}
              className={({ isActive }) =>
                `flex items-center gap-3 rounded-lg px-3 py-2 text-sm font-medium transition-colors ${
                  isActive || (to === "/ops" && location.pathname === "/")
                    ? "bg-indigo-600 text-white shadow-sm"
                    : "text-slate-300 hover:bg-slate-800 hover:text-white"
                }`
              }
            >
              <Icon className="h-4 w-4 shrink-0" />
              <span>{label}</span>
            </NavLink>
          ))}
        </nav>

        <div className="border-t border-slate-800 px-4 py-3 text-xs text-slate-400">
          <div className="font-medium text-slate-300">Operations Console</div>
          <div className="mt-0.5">v0.1.0</div>
        </div>
      </aside>

      {/* Main area */}
      <div className="flex flex-1 flex-col min-w-0">
        <header className="sticky top-0 z-20 flex h-16 items-center justify-between border-b border-slate-200 bg-white px-4 sm:px-6">
          <div className="flex items-center gap-3 min-w-0">
            <button
              type="button"
              onClick={() => setSidebarOpen(true)}
              className="rounded-md p-1.5 text-slate-600 hover:bg-slate-100 lg:hidden"
              aria-label="Open sidebar"
            >
              <Menu className="h-5 w-5" />
            </button>
            <div className="min-w-0">
              <h1 className="truncate text-lg font-semibold text-slate-900">
                {pageMeta.title}
              </h1>
              <p className="hidden truncate text-xs text-slate-500 sm:block">
                {pageMeta.subtitle}
              </p>
            </div>
          </div>
        </header>

        <main className="flex-1 p-4 sm:p-6">
          <Outlet />
        </main>
      </div>
    </div>
  );
}

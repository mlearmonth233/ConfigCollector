import type { NetworkInterface } from "../api/types";

// The interface last picked for firmware transfers (push jobs and the SCP
// server), remembered per browser. Stored by adapter name as well as
// address: a VPN hands out a new address each connection, but the adapter
// name stays the same.
const KEY = "packrat.firmwareInterface";

export function rememberInterface(iface: NetworkInterface | undefined): void {
  if (!iface) return;
  try {
    localStorage.setItem(KEY, JSON.stringify({ name: iface.name, address: iface.address }));
  } catch {
    /* storage unavailable - just don't remember */
  }
}

/** The address to preselect: the remembered adapter, else the first (VPN adapters are listed first). */
export function preferredAddress(ifaces: NetworkInterface[]): string {
  if (ifaces.length === 0) return "";
  try {
    const saved = JSON.parse(localStorage.getItem(KEY) ?? "null") as { name?: string; address?: string } | null;
    if (saved) {
      const match = ifaces.find((i) => i.name === saved.name) ?? ifaces.find((i) => i.address === saved.address);
      if (match) return match.address;
    }
  } catch {
    /* ignore */
  }
  return ifaces[0].address;
}

export function interfaceLabel(i: NetworkInterface): string {
  return `${i.name} — ${i.address}${i.vpn ? " (VPN)" : ""}`;
}

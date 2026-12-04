import { useCallback, useEffect, useState } from "react";

import { extractErrorMessage } from "../api/client";
import { firmwareApi } from "../api/resources";
import type { FirmwareImage, NetworkInterface, ScpServeStatus } from "../api/types";
import { interfaceLabel, preferredAddress, rememberInterface } from "../utils/preferredInterface";

interface Props {
  images: FirmwareImage[];
  enabled: boolean;
  onChanged?: () => void;
}

const DURATIONS = [
  { minutes: 30, label: "30 minutes" },
  { minutes: 60, label: "1 hour" },
  { minutes: 120, label: "2 hours" },
  { minutes: 240, label: "4 hours" },
  { minutes: 480, label: "8 hours" },
];

function minutesLeft(expiresAt: string | null): string {
  if (!expiresAt) return "";
  const mins = Math.max(0, Math.round((new Date(expiresAt).getTime() - Date.now()) / 60000));
  return mins >= 60 ? `${Math.floor(mins / 60)}h ${mins % 60}m` : `${mins}m`;
}

function CopyButton({ text }: { text: string }) {
  const [copied, setCopied] = useState(false);
  return (
    <button
      className="link-button"
      onClick={async () => {
        try {
          await navigator.clipboard.writeText(text);
          setCopied(true);
          setTimeout(() => setCopied(false), 1500);
        } catch {
          /* clipboard blocked - the text is on screen to select */
        }
      }}
    >
      {copied ? "Copied" : "Copy"}
    </button>
  );
}

/** Standing SCP server for copying images by hand at a device's CLI. */
export function ScpServerPanel({ images, enabled, onChanged }: Props) {
  const [status, setStatus] = useState<ScpServeStatus | null>(null);
  const [interfaces, setInterfaces] = useState<NetworkInterface[]>([]);
  const [host, setHost] = useState("");
  const [port, setPort] = useState("");
  const [duration, setDuration] = useState(60);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [destination, setDestination] = useState("bootflash:");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [, setTick] = useState(0);

  const load = useCallback(async () => {
    try {
      const { data } = await firmwareApi.getServe();
      setStatus(data);
      setPort((prev) => prev || String(data.default_port));
    } catch (err) {
      setError(extractErrorMessage(err));
    }
  }, []);

  const loadInterfaces = useCallback(async () => {
    try {
      const { data } = await firmwareApi.listNetworkInterfaces();
      setInterfaces(data);
      setHost((prev) => (data.some((i) => i.address === prev) ? prev : preferredAddress(data)));
    } catch (err) {
      setError(extractErrorMessage(err));
    }
  }, []);

  useEffect(() => {
    void load();
    void loadInterfaces();
  }, [load, loadInterfaces]);

  // While running: refresh the activity log and countdown.
  useEffect(() => {
    if (!status?.active) return;
    const id = setInterval(() => {
      void load();
      setTick((t) => t + 1);
    }, 5000);
    return () => clearInterval(id);
  }, [status?.active, load]);

  function toggle(id: string) {
    setSelected((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }

  async function start() {
    setError(null);
    if (selected.size === 0) {
      setError("Pick at least one image to serve.");
      return;
    }
    setBusy(true);
    try {
      const { data } = await firmwareApi.startServe({
        image_ids: Array.from(selected),
        host,
        port: port ? Number(port) : undefined,
        duration_minutes: duration,
      });
      setStatus(data);
      onChanged?.();
    } catch (err) {
      setError(extractErrorMessage(err));
    } finally {
      setBusy(false);
    }
  }

  async function stop() {
    setBusy(true);
    try {
      const { data } = await firmwareApi.stopServe();
      setStatus(data);
      onChanged?.();
    } catch (err) {
      setError(extractErrorMessage(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="card-form" style={{ marginTop: 16 }}>
      <h2 style={{ marginTop: 0 }}>SCP server</h2>
      <p className="page-subtitle" style={{ marginTop: 0 }}>
        Serve images from this machine so you can copy them by hand at any device's CLI. Password-protected,
        read-only (download only), bound to the one interface you pick, and it switches itself off when the
        time runs out.
      </p>
      {error && <div className="error-banner">{error}</div>}

      {status?.active ? (
        <>
          <p>
            <strong>Running</strong> on {status.host}:{status.port} · stops in {minutesLeft(status.expires_at)} ·
            started by {status.started_by}
          </p>
          <table className="data-table" style={{ marginBottom: 12 }}>
            <tbody>
              <tr>
                <td style={{ width: 120 }}>Username</td>
                <td>
                  <code>{status.username}</code>
                </td>
              </tr>
              <tr>
                <td>Password</td>
                <td>
                  <code>{status.password}</code> <CopyButton text={status.password ?? ""} />
                </td>
              </tr>
            </tbody>
          </table>

          <label style={{ maxWidth: 260 }}>
            Copy to
            <input value={destination} onChange={(e) => setDestination(e.target.value)} placeholder="bootflash:" />
            <span className="field-hint">flash: on most IOS switches, bootflash: on IOS-XE (9800, 9500) and NX-OS</span>
          </label>
          <h3>Commands to run on the device</h3>
          {status.files.map((f) => {
            const cmd = `copy ${f.url} ${destination}`;
            return (
              <div key={f.image_id} style={{ display: "flex", gap: 8, alignItems: "center", marginBottom: 6 }}>
                <code style={{ flex: 1, wordBreak: "break-all" }}>{cmd}</code>
                <CopyButton text={cmd} />
              </div>
            );
          })}
          <p className="field-hint">
            The device asks for the password. On NX-OS add <code>vrf management</code> to the end. Then check it
            with <code>verify /md5 {destination}&lt;file&gt;</code>.
          </p>

          <h3>Activity</h3>
          <div style={{ maxHeight: 180, overflowY: "auto", fontSize: 13 }}>
            {status.events.map((e, i) => (
              <div key={i}>
                <span className="field-hint">{new Date(e.at).toLocaleTimeString()}</span> {e.message}
              </div>
            ))}
          </div>

          <div style={{ marginTop: 12 }}>
            <button className="danger" onClick={stop} disabled={busy}>
              {busy ? "Stopping…" : "Stop server"}
            </button>
          </div>
        </>
      ) : (
        <>
          <h3 style={{ marginTop: 0 }}>Images to serve</h3>
          {images.length === 0 && <p className="field-hint">Upload an image above first.</p>}
          {images.map((img) => (
            <label key={img.id} style={{ flexDirection: "row", alignItems: "center", gap: 8 }}>
              <input type="checkbox" checked={selected.has(img.id)} onChange={() => toggle(img.id)} />
              {img.original_filename}
              {img.label ? ` (${img.label})` : ""}
            </label>
          ))}

          <div style={{ display: "flex", gap: 12, flexWrap: "wrap", marginTop: 12 }}>
            <label>
              Interface
              <div style={{ display: "flex", gap: 8, alignItems: "center" }}>
                <select
                  value={host}
                  onChange={(e) => {
                    setHost(e.target.value);
                    rememberInterface(interfaces.find((i) => i.address === e.target.value));
                  }}
                >
                  {interfaces.length === 0 && <option value="">No interfaces detected</option>}
                  {interfaces.map((i) => (
                    <option key={`${i.name}-${i.address}`} value={i.address}>
                      {interfaceLabel(i)}
                    </option>
                  ))}
                </select>
                <button type="button" className="link-button" onClick={() => void loadInterfaces()} title="Re-scan, e.g. after connecting the VPN">
                  Refresh
                </button>
              </div>
            </label>
            <label style={{ width: 110 }}>
              Port
              <input value={port} onChange={(e) => setPort(e.target.value.replace(/\D/g, ""))} inputMode="numeric" />
            </label>
            <label>
              Run for
              <select value={duration} onChange={(e) => setDuration(Number(e.target.value))}>
                {DURATIONS.map((d) => (
                  <option key={d.minutes} value={d.minutes}>
                    {d.label}
                  </option>
                ))}
              </select>
            </label>
          </div>
          <p className="field-hint">
            Port 22 keeps the device command simple. If something else is using it (or Packrat isn't running as
            administrator), use 2222. Using your VPN address? Devices reach you through the VPN, so it has to allow
            inbound connections to your VPN IP, and Windows Firewall must allow this port on the VPN adapter.
          </p>
          <button
            onClick={start}
            disabled={busy || !enabled || images.length === 0}
            title={enabled ? undefined : "Firmware push is part of Colony and Warren"}
          >
            {busy ? "Starting…" : "Start SCP server"}
          </button>
        </>
      )}
    </div>
  );
}

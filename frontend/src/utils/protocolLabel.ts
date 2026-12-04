export function protocolLabel(protocol: string): string {
  return protocol === "scp_push" ? "SCP to device" : protocol.toUpperCase();
}

# Bedrock connection check

Fabricator ships a **Connection check** page per server (sidebar → *Connection
check*). It explains why a Bedrock client can see the server in the list but
cannot join. It never logs or displays claim links, tokens or private keys.

The check covers:

- **Crossplay** — Geyser/Floodgate installed and configured.
- **Bedrock chat** — `enforce-secure-profile=false` in `server.properties`.
  Floodgate players have no Mojang-signed chat key; with the vanilla default
  their chat is dropped and joining can fail. The fix writes the setting.
- **Warden status** — `advanced.nxs.connection-checks` must stay enabled so the
  Warden panel shows live reachability. The fix re-applies the Geyser config.
- **Warden address / RakNet tunnel** — explains that Warden publishes the
  NetherNet address shortly after the first start, and that older clients need
  the RakNet fallback.
- **WSL networking** — Warden only *signals*; it does not relay game traffic.
  In NAT mode the advertised candidate is a private `172.x` address a phone on
  the WLAN cannot dial. Mirrored networking (`networkingMode=mirrored`) gives
  the VM the host's LAN IP, but some Windows builds do not forward inbound UDP
  into WSL even then. If a NetherNet join reaches WebRTC and then times out,
  use the RakNet address — that tunnel works from any network.

## WSL mirrored mode and the panel

Mirrored mode needs one administrator change on Windows: inbound connections
to the WSL VM are blocked by the Hyper-V firewall by default. Without it,
`http://127.0.0.1:5000` is unreachable from the browser even though Fabricator
is listening inside WSL.

Run PowerShell **as administrator**:

```powershell
Set-NetFirewallHyperVVMSetting -Name '{40E0AC32-46A5-438A-A0B2-2B479E8F2E90}' -DefaultInboundAction Allow
```

Or run [`scripts/fix-wsl-network.ps1`](scripts/fix-wsl-network.ps1) from an
elevated PowerShell. Then `wsl --shutdown` once and reopen the panel.

The connection check offers the same command as a *Show instructions* fix;
it is deliberately not applied automatically because it needs elevation.

## Which address to use

- Bedrock **26.50+**: NetherNet address (`*.wdn.gg`). Use it on the same WLAN
  after mirrored mode is active.
- Bedrock **26.40 and older**: RakNet address (`*.tun.ply.gg`). This also works
  from mobile networks because playit forwards the UDP port.

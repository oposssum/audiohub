# LAN & Windows Firewall Guide

AudioHub operates strictly over a **trusted local area network (LAN)**. Do not forward AudioHub ports through a router or expose them to the internet.

## Required Ports

| Port | Protocol | Direction | Purpose |
|---:|---|---|---|
| `45800` | TCP | Inbound to Publisher | Control channel (`HELLO`, `JOIN`, `HEARTBEAT`, `LEAVE`, `STREAM_STOP`) |
| `45801` | UDP | Inbound to Publisher | Ping-Pong LAN discovery (`DISCOVER` broadcast → unicast `ANNOUNCE`) |
| Ephemeral (`0.0.0.0:0`) | UDP | Publisher → Listener | Unicast `48 kHz` stereo PCM media packets (`994` bytes) |

## Windows Defender Firewall Configuration

1. **Set Network Profile to Private:**
   - Ensure the active Wi-Fi or Ethernet connection in Windows Settings is marked as **Private** (not Public).
2. **Allow AudioHub / Python on Private Networks:**
   - When Windows Defender Firewall prompts on first launch, check **Private networks** and click **Allow access**.
   - If configuring rules manually, allow inbound **TCP `45800`** and inbound **UDP `45801`** (plus UDP traffic for the Python / AudioHub executable) on the **Private** profile.

## Router & Wi-Fi Troubleshooting

- **Disable AP / Client Isolation:** Many routers isolate wireless clients from each other or from wired Ethernet PCs by default. Disable *AP Isolation* / *Client Isolation* in router settings if devices cannot ping each other.
- **Discovery Blocked by Router Broadcast Filtering:** If `DISCOVER` does not populate the device list on a restrictive router, enter the Publisher's LAN IPv4 address manually (`TCP port 45800`).
- **TCP Connects but No Audio Plays:** Indicates UDP packets from the Publisher to the Listener's ephemeral UDP port are being dropped by a host firewall or strict NAT/isolation policy.
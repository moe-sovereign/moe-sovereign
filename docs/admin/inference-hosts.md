# Inference Hosts & Power Management

Inference servers are managed in two levels under **Configuration → Inference Servers**:

* **Host** – one machine with one OS IP. It carries everything that is host-specific: BMC/IPMI,
  Wake-on-LAN, SSH shutdown and the idle policy.
* **Instance** – one endpoint (port + API type) on exactly one host, for example the Ollama
  process on `:11434`. The instance URL is derived from the host (`http://<os_ip>:<port>/v1`).
  Instance names stay the routing keys (`N04-RTX`, `N02-M60-03`, …); renaming an instance is a new
  endpoint for templates and permissions.

PostgreSQL (`inference_hosts`, `inference_instances`) is the source of truth.
`INFERENCE_SERVERS` in `.env` is generated from it on every save, so the orchestrator and all
existing consumers are unchanged. **Do not edit `INFERENCE_SERVERS` by hand** – the next save overwrites it.

On first start after the upgrade the existing flat list is migrated automatically: entries are grouped
by IP into hosts (named after the common prefix of their instances, e.g. `N04`), external endpoints
(DNS names, cloud APIs) go to the pseudo host `external` with their full URL. Migrated hosts start with
power management **off** and **protected**.

## Host settings

| Field | Purpose |
|---|---|
| OS IP / hostname | Address of the operating system (required). |
| BMC type / IP / MAC / user / password | Optional out-of-band control. Redfish (`/redfish/v1/Systems/Self`) or IPMI-over-LAN (`ipmitool`). The password is stored Fernet-encrypted, is never returned by the API and never appears in `.env`. BMC IPs are often DHCP – reserve them by BMC MAC. |
| SSH hostname (alias) | Optional alias resolved by the container's ssh config (`HOST_POWER_SSH_CONFIG`, default `/app/data/host_power/ssh_config`). HostName, User and Port then come from that file, so SSH user and port can stay empty. Keep only the hosts you need in that file; do not mount your whole `~/.ssh/config`. |
| SSH key (path) | Optional absolute path of a private key **inside the container** (for example `/app/data/host_power/id_ed25519`). Overrides the global key for this host; `IdentitiesOnly` is set. The file must be readable in the container, so place it under `data/host_power/`. |
| Shut down via | `SSH` (key authentication), `BMC Redfish (graceful)` or `BMC IPMI (soft)`. |
| Start via | `Wake-on-LAN`, `BMC Redfish (On)` or `BMC IPMI (power on)`. |
| Host keepalive (s) | Idle time after which the host may shut down. Required for automatic shutdown. |
| Boot timeout / minimum uptime | How long a wake may take before it is marked failed (default 900 s) / how long a freshly started host is left alone (default 600 s). |
| Shut down when idle and start on demand | Master switch. Needs a shutdown method, a start method and a host keepalive. |
| Protected | No automatic shutdown. Manual shutdown needs a second confirmation. |

Per instance, **Keepalive (s)** may extend the host value (it must be *greater*; empty means the host value).

## When does a host shut down?

Only when **all** of the following hold:

1. power management is on, the host is not protected, and it has been up for at least the minimum uptime;
2. for **every enabled** instance the idle time exceeds `max(host keepalive, instance keepalive)`;
3. **no instance has a model loaded** (`/api/ps` is empty). Ollama unloads models by its own `keep_alive`
   (some servers use 24 h on purpose) – the host can only shut down after that;
4. every `/api/ps` probe succeeded – an unreachable instance blocks the shutdown.

The controller then marks the host **draining**, waits 10 s, re-checks everything and only then powers
off. A request arriving in between aborts the shutdown. "Idle" is derived from Ollama's `expires_at`
changing in `/api/ps` (every request refreshes it), so traffic that bypasses the orchestrator counts too.
Deactivated instances do not keep a host awake.

## Wake on demand

* A request that an **awake** node can serve is routed there; nothing is woken.
* A sleeping host is woken only if the requested model is available nowhere else. The request waits at most
  for its remaining deadline (capped by the boot timeout). Otherwise it fails with a typed
  `HostAsleepError`.
* Models of sleeping hosts stay visible: the last known model list is cached per instance
  (`instance_model_cache`) and shown in `/servers` and `/v1/models` marked as cached.
* Host states: `up`, `draining`, `stopping`, `sleeping`, `waking`, `wake_failed`, `unknown`
  (a host that vanished without our shutdown is `unknown`, never `sleeping`).

The manual buttons **Start now**, **Shut down now** and **Test connection** act on a saved host. All power
actions are audited in `host_power_events` (action, method, trigger, result; never secrets).

## Setup per host

**SSH shutdown.** Create a dedicated key and put the private key where the admin container can read it:

```bash
ssh-keygen -t ed25519 -N '' -f data/host_power/id_ed25519     # mounted as /app/data/host_power/
chmod 600 data/host_power/id_ed25519
```

On each target host, restrict the public key to two commands. A plain `command="…poweroff"` is **not**
enough: it would also turn the connection test into a shutdown. Use a small dispatcher
(`/usr/local/bin/moe-host-power`, mode 755):

```sh
#!/bin/sh
case "$SSH_ORIGINAL_COMMAND" in
  "sudo -n systemctl poweroff") exec sudo -n /usr/bin/systemctl poweroff ;;
  "sudo -n -l systemctl poweroff") exec sudo -n -l /usr/bin/systemctl poweroff >/dev/null ;;
  *) echo "denied" >&2; exit 1 ;;
esac
```
```text
# ~/.ssh/authorized_keys
command="/usr/local/bin/moe-host-power",no-pty,no-port-forwarding,no-agent-forwarding ssh-ed25519 AAAA… moe-host-power
# /etc/sudoers.d/moe-host-power
philipp ALL=(root) NOPASSWD: /usr/bin/systemctl poweroff
```

Leave the SSH shutdown command at `sudo -n systemctl poweroff`. **Test connection** runs
`sudo -n -l systemctl poweroff`, which only verifies the rule and never shuts the host down. The host key is
pinned on first use (`data/host_power/known_hosts`).

**Wake-on-LAN.** The NIC must have WoL enabled (`ethtool <nic>` shows `Wake-on: g`, persist it via
systemd-networkd/udev) and the BIOS must allow it. Broadcasts sent *from a container never reach the LAN*,
so use a **WoL relay**: define a running host (for example the Docker host) with an SSH user and no
instances, and select it as *WoL relay* – it sends the magic packet over SSH.

**Redfish / IPMI.** Create a BMC user with the *Operator* role and enter it on the host. For IPMI make sure
IPMI-over-LAN is enabled in the BMC. Redfish uses HTTPS with the BMC's self-signed certificate; keep
*Verify BMC certificate* off unless the BMC has a trusted certificate. Redfish offers no power cycle: a cold
restart is shutdown, wait until off, then start.

## Privacy

IPs, MACs and BMC details are visible only in the authenticated admin UI. The Valkey mirror used by the
orchestrator (`moe:hosts`, `moe:instance_host`) contains host names, instance names and policy flags only –
no IP addresses, MACs, users or secrets.

## Measured timings and timeout guidance

Measured 2026-12-15 on **N07-M10** (G431-MM0, MegaRAC BMC, 4× Tesla M10, idle, Redfish; single run, so
treat it as an order of magnitude, not a guarantee):

| Step | Measured | Configured limit |
|---|---|---|
| `GracefulShutdown` → BMC reports `Off` | ≤ 30 s | stop grace 180 s (`STOP_GRACE_S`) |
| `On` command → BMC reports `On` | ≈ 15 s | – |
| `On` command → SSH reachable (firmware 73 s, loader 12 s, kernel 2 s, userspace 16 s) | ≈ 122 s | boot timeout **420 s** (≈ 3.4×) |
| SSH reachable → Ollama API answering | a few seconds | `model_load_delay` of the instance still applies |

The default boot timeout stays at 900 s for hosts that have not been cycled yet; GPU-dense hosts (N02, N04)
POST for longer. After the first successful wake of a host, set its *Boot timeout* to about three times the
measured value. A BMC can report a stale `Off` for a running host (seen on N07 before the first command). The controller therefore derives
the host state from probes of the instance ports and never from the BMC power state; the BMC state is only shown by
*Test connection*.

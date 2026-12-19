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
3. every `/api/ps` probe succeeded – an unreachable instance blocks the shutdown.

A model that is still loaded does **not** keep a host awake: Ollama keeps a model for its own `keep_alive`
(some servers use 24 h on purpose), which would block the shutdown for a day although nothing is running.
Activity is detected from the instance's `last_used` time and from `expires_at` changing, so only real use
counts. Limit: a single generation that runs longer than the keepalive is not seen as activity.

While a host is up and a rule holds the shutdown back, the host card shows the reason (for example
*Keepalive läuft noch*, *Host ist geschützt*, *Mindest-Uptime nicht erreicht*). The reason is logged only when
it changes.

The controller then marks the host **draining**, waits 10 s, re-checks everything and only then powers
off. A request arriving in between aborts the shutdown. "Idle" is derived from Ollama's `expires_at`
changing in `/api/ps` (every request refreshes it), so traffic that bypasses the orchestrator counts too.
Deactivated instances do not keep a host awake.

## Wake on demand

* A request that an **awake** node can serve is routed there; nothing is woken.
* A sleeping host is woken only if the requested model is available nowhere else. The request waits at most
  for its remaining deadline (capped by the boot timeout). Otherwise it fails with a typed
  `HostAsleepError`.
* Background work wakes its host as well: the judge that rates a stored answer and the graph extraction run on
  a configured endpoint (`JUDGE_ENDPOINT`, `GRAPH_INGEST_ENDPOINT`). If that host went to sleep after the answer
  was sent, it is woken (up to its boot timeout) instead of failing with "All connection attempts failed",
  which previously lost the knowledge that would have been stored. A host that stays down fails the task like
  any other error.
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

## Switched socket (Home Assistant)

For hosts without a BMC whose power supply keeps drawing current after a shutdown (for example an eGPU
power supply on the same socket), a host can be wired to a switched socket in Home Assistant. It is opt-in
per host (*Cut the socket after shutdown*) and uses only the services `switch/turn_on` and
`switch/turn_off` plus reading the state of one `switch.*` entity.

* **Shutdown:** shut down as usual, wait until the host stops answering, then wait the *buffer* (default
  180 s, configurable per host). The buffer starts when the host first stops answering; if it answers again
  the buffer is discarded and the socket stays on. Only then is the socket switched off. If the shutdown
  fails or the host keeps answering, the socket is **not** switched and the reason is written to the audit
  log (`plug_off`: `skipped:host_still_answers`, `aborted:host_answers`, `failed:retry`, `failed:giving_up`).
* **Start:** the socket is switched on first, then, after the *wait after socket ON* (default 30 s), the
  wake command is sent. The boot timeout counts from the moment the socket is on, plus that wait. If the
  host boots on its own, no wake command is sent.
* **Requirement:** the BIOS must power the host on after a power loss ("restore on AC power loss"). This
  is **not verified** by MoE Admin. Without it, only Wake-on-LAN can start the host, which needs a
  running WoL relay host.
* **Token:** enter the Home Assistant URL and a long-lived token in the host card. The token is stored
  Fernet-encrypted like the BMC password, never shown again, and never written to `.env`, Valkey or logs.
  The URL and the entity id are visible only in the authenticated admin UI. The monitoring dashboard keeps
  its own read-only token and is not involved.
* *Test connection* reads the switch state; it never switches. *Protected* hosts and the second
  confirmation for a manual shutdown work as before.

## Privacy

IPs, MACs and BMC details are visible only in the authenticated admin UI. The Valkey mirror used by the
orchestrator (`moe:hosts`, `moe:instance_host`) contains host names, instance names and policy flags only –
no IP addresses, MACs, users or secrets.

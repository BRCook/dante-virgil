# How Virgil Works

This document explains how Virgil works and why it was designed this way. It's written for anyone who wants to understand what's happening inside a Clock Box.

To install and use Virgil, see the [README](../README.md). For the initial experiments that led to this project, see [wireless-dante](https://github.com/BRCook/wireless-dante), particularly its "Required Reading" and "How It Works" sections. This document assumes you've read those, or know enough about the material.

## Contents

- [Terms](#terms)
- [Architecture](#architecture)
- [Timing](#timing)
- [Leader Election](#leader-election)
- [The Group](#the-group)
- [Watching PTP](#watching-ptp)
- [Dante Devices](#dante-devices)
- [Serving PTPv1](#serving-ptpv1)
- [Automatic Trim](#automatic-trim)
- [Alerts](#alerts)
- [The Web UI](#the-web-ui)
- [Graphs and Logging](#graphs-and-logging)
- [Setting the Time](#setting-the-time)
- [Networking](#networking)
- [Configuration](#configuration)
- [APIs](#apis)
- [Installation](#installation)
- [Testing](#testing)
- [Known Limitations](#known-limitations)

## Terms

| Term | Meaning |
|---|---|
| Clock Box | A small computer on one side of a wireless link, plugged into (or near) one or more Dante devices, which serves them their clock. |
| Virgil | The software on each Clock Box. A Clock Box running Virgil is often just called "a Virgil". |
| Group | The Virgils that work together, electing a clock leader.|
| Leader | The one Virgil in the group whose clock the other Virgils sync to.|
| Follower | Every Virgil that isn't the leader. A follower steers its own clock to match the leader's over NTP. |
| PTP interface | The network port facing the Dante device. Virgil serves PTP from this port, so it needs hardware timestamping. |
| Management interface | The network port Virgil uses for everything else: talking to the rest of the group, NTP, the web UI and its API. It *can* be the same port as the PTP interface, though a separate one is better. |
| Local Dante devices | The Dante devices on a Virgil's PTP interface (often just one, such as a console). |

A Virgil doesn't know (nor care) where or how it is deployed on the network. There is no need to always have a specific Virgil tied to a specific Dante device, or switch, or anything else. Ultimately, every Virgil is *exactly the same* by design, and "leader" and "follower" are roles that can move from one Virgil to another at any time.

## Architecture

### Processes and Privileges

Virgil is three programs:

- **`virgild`**, the daemon, which does almost all of the work: it finds the other Virgils, takes part in the leader election, configures the timing services, watches the Dante devices, and serves the web UI.
- **`virgilctl`**, the command-line tool, which can read `virgild`'s status and change its settings.
- **`virgil-root`**, a small helper for the few jobs that need root.

`virgild` runs as an unprivileged system user, `dante-virgil`. It needs exactly two capabilities, both granted by its systemd unit: `CAP_NET_RAW`, to watch PTP traffic and to serve PTPv1 \[see [Watching PTP](#watching-ptp) and [Serving PTPv1](#serving-ptpv1)\], and `CAP_NET_BIND_SERVICE`, to listen on ports below 1024 (80 and 443 for the web UI, 319 and 320 for PTP).

Anything that needs root — writing the timing services' configs, setting the hardware clock, editing network configuration — is done by `virgil-root`, run from one-shot systemd units. `virgild` asks for one of these jobs by writing a small request file and starting the matching unit. It's allowed to start those units (and only those units) by a polkit rule that lets the `dante-virgil` user start and stop units whose names begin with `dante-virgil-`. Before acting on a request, `virgil-root` checks it thoroughly: interface names must match a strict pattern, numbers must be in sensible ranges, and addresses must be plain IPv4, and every file it reads is opened without following symlinks and with a size limit. It also never writes in a directory `virgild` owns: what it generates goes to `/run/dante-virgil-generated/`, and what it has to remember to `/var/lib/dante-virgil-root/`, both writable by root alone (root writing in someone else's directory can be steered elsewhere with a symlink). A compromised `virgild` therefore can't use `virgil-root` to do anything beyond what Virgil normally does.

`virgil-root` runs from a separate copy of Virgil's modules in `/opt/dante-virgil/root`, using Debian's Python with `-IS`. It can import only the standard library and Virgil's modules, and none of Virgil's Python dependencies run as root.

netaudio is a service of its own, `brcook-netaudio`, from its own package, running as user `brcook-netaudio`. `virgild` talks to it over its API, on its socket, as a member of group `brcook-netaudio` \[see [netaudio](#netaudio)\].

The actual timekeeping is done by three standard programs: **chrony** (NTP), **ptp4l** (PTP) and **phc2sys** (which copies the system clock onto the NIC's hardware clock). `virgild` configures them, starts and stops them, and watches them — but it isn't in the timing path itself. If `virgild` stops or crashes, the timing services carry on normally. As Virgil was designed for use in live productions, this "fail-safe" behaviour is essential to prevent possibly catastrophic failure of the Dante system in the event of a Virgil crash. The one exception is PTPv1, which `virgild` serves itself — but only when nothing else on its side of the link can do it instead \[see [Serving PTPv1](#serving-ptpv1)\].

### Systemd Units

| Unit | Runs |
|---|---|
| `dante-virgil` | `virgild` itself. |
| `dante-virgil-prepare` | `virgil-root prepare`, which generates configs for chrony, ptp4l and phc2sys from `virgild`'s request, along with a plan for the steps below. |
| `dante-virgil-sync` | `virgil-root sync`, which (on a follower) steps the system clock to the leader's, then sets the PHC from the system clock, sets the PHC's rate to the trim \[see [Automatic Trim](#automatic-trim)\], and saves the time to the hardware clock. |
| `dante-virgil-chrony`, `dante-virgil-ptp4l`, `dante-virgil-phc2sys` | The timing services, with the generated configs. Debian's own `chrony.service` is masked, since only one chrony can run at a time. |
| `dante-virgil-trim` | `virgil-root trim`, which changes a leader's PHC rate without restarting anything. |
| `dante-virgil-rekey` | `virgil-root rekey`, which has a leader's chrony reread the group's NTP keys without restarting \[see [Authenticated NTP](#authenticated-ntp)\]. |
| `dante-virgil-settime` | `virgil-root settime`, which steps a leader's system clock and PHC together \[see [Setting the Time](#setting-the-time)\]. |
| `dante-virgil-dhcpnames` | `virgil-root dhcpnames`, which tidies the network configuration \[see [Networking](#networking)\]. |
| `dante-virgil-hwstamp` | `virgil-root hwstamp`, which turns hardware timestamping on when ptp4l won't be running to do it \[see [Serving PTPv1 Instead of PTPv2](#serving-ptpv1-instead-of-ptpv2)\]. |
| `dante-virgil-awake` | Holds `/dev/cpu_dma_latency` at 0, keeping the processors out of their sleep states while Virgil runs \[see [Processor Sleep States](#processor-sleep-states)\]. Stops with `virgild`. |

### Files

| Path | Holds |
|---|---|
| `/etc/dante-virgil/virgil.toml` | This Virgil's configuration \[see [Configuration](#configuration)\]. |
| `/etc/dante-virgil/tls/` | This Virgil's identity certificate and key \[see [TLS](#tls)\], plus `web/` for an imported web certificate. |
| `/run/dante-virgil/` | Requests for `virgil-root`, the timing services' current state, and the control socket `virgilctl` uses to reach `virgild`. |
| `/etc/chrony/dante-virgil.d/` | chrony settings of your own, read after Virgil's \[see [chrony Additions](#chrony-additions)\]. Removed by a purge. |
| `/run/dante-virgil-public/` | `network.json`, Virgil's network choices for other programs \[see [For Other Programs](#for-other-programs)\]. |
| `/run/dante-virgil-generated/` | The configs `virgil-root prepare` generates, and `chrony.keys` \[see [Authenticated NTP](#authenticated-ntp)\]. |
| `/var/lib/dante-virgil/` | `events.jsonl` (the history of alerts and the group's events, which survives reboots), `recordings/` (logging sessions), `timestamping.json` (NICs caught losing transmit timestamps; see [Transmit Timestamp Slots](#transmit-timestamp-slots)) and `contacts.json` (where each member last answered; see [Finding Each Other](#finding-each-other)). |
| `/var/lib/dante-virgil-root/` | `timestamping-probe.json` (each NIC's probe results), written by `virgil-root`. Only root can write here. |
| `/opt/dante-virgil/venv` | The Python environment Virgil runs from. |
| `/opt/dante-virgil/root` | The copy of Virgil's modules `virgil-root` runs from \[see [Processes and Privileges](#processes-and-privileges)\]. |

### Ports

| Port | Serves |
|---|---|
| 80 | A redirect to HTTPS on port 443. |
| 443 | The web UI and its API. |
| 8740 | The same web UI and API, but always with the identity certificate. `virgilctl`, invites and joining use this port, since they check the identity certificate. |
| 8741 | The group API, which only accepts connections from other members \[see [TLS](#tls)\]. |
| 8742 | netaudio's web UI, passed through behind Virgil's login (on the same interfaces as the web UI). |
| 319, 320 | PTP. ptp4l and Virgil's PTPv1 grandmaster share these. |

The web UI (ports 80, 443 and 8740) answers on every interface except the PTP one by default. It can be limited to a list of interfaces instead, with `web_interfaces` or under **Web UI** on the Settings page. The management interface and loopback always answer. The PTP interface only answers if it's in the list, which is **not** recommended, since that puts the login page on the Dante network. A request arriving on any other interface is refused.

## Timing

The timing setup is broadly the same as the one described in [wireless-dante](https://github.com/BRCook/wireless-dante). Virgil builds upon this design by adding elections between Clock Boxes (among other things), but the core idea — having a grandmaster on each side of the radio — is unchanged.

### Leader

On the leader:

- The PHC (the clock on the NIC) runs free, at a rate set by the trim (`phc_ctl <phc> -- freq <trim>`). This clock is the reference for the whole deployment.
- chrony uses the PHC as its reference clock (`refclock PHC`). The leader's system clock therefore follows its PHC, and chrony then serves the system time to the followers over NTP, on the management interface.
- ptp4l serves the PHC's time to Dante devices over PTP.
- phc2sys doesn't run at all, since the PHC is already the reference.

### Follower

On a follower:

- chrony follows the leader over NTP, with the following filtering: `minpoll 0 maxpoll 0 xleave maxdelayquant 0.25 minsamples 64 maxsamples 64 filter 8`, with `corrtimeratio 20` and `maxslewrate 10`. In short, chrony asks the leader for the time once a second, keeps only the quicker replies (the ones least delayed by the radio and thus closest to the "true" time), merges every eight measurements into one sample by their median, and estimates the leader's rate from its last 64 samples: roughly eight minutes of data. `wireless-dante` explains each setting in detail, apart from `filter`, which Virgil added. Chrony keeps at most 64 samples, and discards older ones whenever they suggest the leader's rate has changed; each time it does, its estimate of the rate (and so the follower's clock) jumps. Merging measurements makes each sample cleaner, and lets 64 samples span eight times as long, so the estimate jumps less, at the cost of following real changes (such as the leader's crystal drifting) more slowly. How many are merged is the `chrony_filter` setting (8 by default, 1 turns merging off).
- phc2sys copies the system clock onto the PHC. Its servo is deliberately gentle (`-P 0.03 -I 0.0005` by default) so that the PHC follows the system clock's average rate and ignores any short-term wobble. With phc2sys's defaults, every small correction chrony makes would appear on the PHC within a second or two, and a Dante device would see its grandmaster's rate jump around. No matter what, a Dante device behind a *follower* will see its grandmaster's rate wander a little — necessarily, as the follower tries to sync to the leader — but we aim to minimize such wandering. The servo's two values are settings (`phc2sys_kp` and `phc2sys_ki`): gentler values make the PHC's rate steadier, at the cost of a larger offset between the PHC and the system clock. phc2sys never steps the PHC by less than 1 ms (`-S 0.001 -F 0`).
- ptp4l serves the PHC's time to the Dante device over PTP.

Every follower follows the leader directly, no matter how many followers there are.

### ptp4l Configuration

ptp4l's configuration is identical on the leader and the followers:

| Setting | Why |
|---|---|
| `serverOnly 1` | A Clock Box only ever serves PTP. It must never follow anything it hears on the PTP interface. |
| UDPv4 transport | As Dante uses. |
| `logSyncInterval -3` | Eight Sync messages a second, as the AES67 media profile specifies (see below). |
| `logAnnounceInterval 1` | An Announce message every two seconds. |
| `ptp_minor_version 0` | Identify as PTPv2.0, rather than PTPv2.1 (see below). |
| `hybrid_e2e 1` | A device that sends its Delay Requests by unicast gets its Delay Responses by unicast too. Multicast requests are still answered by multicast. |
| `dscp_event 56`, `dscp_general 56` | Mark PTP as CS7, as Dante marks its own PTP, so that switches with QoS treat Virgil's PTP the same way. |

With linuxptp's defaults (one Sync message a second, identifying as PTPv2.1), Dante devices may not lock to ptp4l at all.

Because the configuration doesn't depend on the role, ptp4l never needs restarting when the role changes: it simply keeps serving whatever is in the PHC. The Dante device therefore hears the same grandmaster, with the same identity, before, during and after a change of leader. Updating Virgil doesn't restart ptp4l either. If an update changes ptp4l's configuration, the change takes effect the next time the timing services are set up from scratch (at the next boot, for example).

### Changing Roles

When a follower becomes the leader, Virgil stops phc2sys and restarts chrony as a leader. The PHC keeps the rate phc2sys last gave it — the old leader's rate, as closely as the follower-becoming-leader Virgil could measure it — so the clocks don't jump. The new leader then adopts that rate as its own trim, so that the natural rate + trim of the new leader matches the rate of the old leader. This allows Virgils to swap roles seamlessly, with only minimal disturbance to the clock — certainly within 5 ppm, which is a trivial difference and can be quickly corrected by auto-trim.

When the leader becomes a follower, Virgil restarts chrony as a follower and then starts phc2sys. chrony starts following the new leader, and phc2sys starts steering the PHC towards the system clock, gently. The steering *must* be gentle to not disturb any connected Dante devices, but fortunately it *can* be gentle because ultimately the clock hasn't changed meaningfully. The new leader will have adopted the clock rate of the old leader to within a few ppm, which will not drift significantly in the few seconds it takes to swap roles.

Neither change touches ptp4l (see above).

### Setting Up From Scratch

A *setup from scratch* stops the timing services, sets the clocks again, and starts the services afresh. Virgil does one whenever the timing services aren't already running when it needs them, or when a change means they can't carry on as they are:

- **after any reboot**, since nothing is running yet;
- **when `virgild` starts and finds the timing services stopped** (stopped by hand, or crashed);
- **when timing is started again after "Stop timing"**;
- **when the PTP interface, or its NIC profile, changes**, since a different NIC has a different PHC;
- **on each follower, after "Sync time"** \[see [Setting the Time](#setting-the-time)\].

Restarting `virgild` on its own (after an update, a crash, or saving interfaces in the web UI) is *not* a setup from scratch, as long as the timing services are still running. `virgild` reads how they were set up (from a record in `/run/dante-virgil/`, which only lasts until the next boot) and carries on from there, so the Dante devices notice nothing. Changing roles, the trim and other settings is applied to the running services too.

A setup from scratch stops everything, then (on a follower) steps the system clock to the leader's time with a one-off `chronyd -q`, sets the PHC from the system clock, and starts the services again. A connected Dante device sees one re-lock while this happens, since its grandmaster disappears and comes back. Before the services start again, Virgil may also probe the PTP interface's transmit timestamp slots \[see [Transmit Timestamp Slots](#transmit-timestamp-slots)\]. Every setup ends by saving the system time to the machine's hardware clock (`hwclock --systohc`). Clock Boxes are designed to run without internet access, so on the next boot, that saved time is the best starting point they have.

### Software Timestamping

A Virgil can use a PTP interface without hardware timestamping, but it's not a good idea. Such an interface has no PHC, so ptp4l serves the system clock directly (`-S`), and phc2sys doesn't run. This is only meant for testing. Software timestamps are taken whenever the kernel gets around to handling a packet, so they wobble by far more than a Dante device's clock can tolerate in live use. Will it work? Probably. However, any sort of load on the system that affects when the processor has time to stamp packets will cause significant jitter, which will not be pretty. For as long as a Virgil's PTP interface only has software timestamping, a warning will be displayed and distributed via heartbeat.

### Processor Sleep States

A processor waking from a deep sleep state takes up to hundreds of microseconds, and software timestamps taken meanwhile are late by that much: chrony's on a management interface without hardware timestamps, phc2sys's readings, and the ping round trips across the link. With `keep_processor_awake` on (the default), `virgild` starts `dante-virgil-awake`, which writes a latency limit of 0 to `/dev/cpu_dma_latency` and holds the file open. The kernel then keeps every processor out of its sleep states until the file closes: when the setting is turned off, or `virgild` stops. It costs a few watts. The setting is on the Settings page.

### chrony Additions

chrony's configuration ends with `confdir /etc/chrony/dante-virgil.d`. Every `*.conf` file there is read after the configuration Virgil generates, in name order, and a later directive overrides an earlier one. For example, chrony's logs:

```
logdir /var/log/chrony
log measurements statistics tracking
```

`virgil-root` makes the folder, owned by root, with a `00-about.conf` that holds only comments. Apply a change with `sudo systemctl restart dante-virgil-chrony`. Debian's AppArmor profile for chronyd allows reading `/etc/chrony` and writing `/var/log/chrony`; a directive that reaches anywhere else may be refused.

### Hardware Timestamps for NTP

chrony's NTP measurements across the link would be more precise if the management interface timestamped them in hardware (`hwtimestamp <interface> rxfilter all`). Virgil turns this on when the `ntp_hwtimestamp` setting is on (as it is by default), the management interface can timestamp in hardware, and the management interface is on a different NIC from the PTP interface. Different ports aren't enough, since two ports of one NIC can share one hardware clock, and with it the NIC's transmit timestamp slots \[see [Transmit Timestamp Slots](#transmit-timestamp-slots)\]. Neither is a different VLAN on the same NIC.

On a NIC with one slot, two programs would fight over it, and some timestamps would be lost. A NIC with enough slots can timestamp for several programs at once, which is how Virgil's PTPv1 grandmaster shares the PTP interface with ptp4l. With `ntp_hwtimestamp_share` on (off by default), chrony shares the PTP interface's NIC too, when the probe has measured at least three slots: one each for ptp4l, PTPv1 and chrony. A NIC caught losing timestamps never qualifies. `virgil-root` checks this rule again before writing it into chrony's configuration. Both settings are on the Settings page, which says what chrony uses now, and why.

Ultimately, software timestamping for chrony is *good enough*, since the averaging we apply takes care of any jitter from the processor.

### Authenticated NTP

Once every member runs Virgil 2.0 or later \[see [What the Group Supports](#what-the-group-supports)\], NTP between members is authenticated. Followers sign requests and the leader signs responses with the shared authentication key. A follower's chrony ignores any reply that isn't signed. Without this, anyone able to spoof the leader's could move a follower's clock, and its Dante devices' clock with it. The leader's address is already one the leader has proven \[see [Finding Each Other](#finding-each-other)\]; the key makes its *replies* proven too.

The key is written to `/run/dante-virgil-generated/chrony.keys`, owned by root and readable only by chrony's user (which chronyd runs as, after starting). Debian's AppArmor profile for chronyd only lets it read listed files; the installers therefore add this one to the list.

The key changes whenever a member is removed, since a removed member would then have the key for a group it's no longer in. The new key keeps the old one as its *previous* key, and both go into the key file: the leader goes on accepting a follower still using the old one until the follower switches keys. On the leader, the new key file is read with `chronyc rekey`, without restarting chrony; a follower restarts its chrony, since its `server` line names the key it signs with. A Clock Box that leaves a group forgets the key.

## Leader Election

Exactly one Virgil in the group must be the leader. An election decides which.

### The Coin Toss

Each Virgil draws a random 64-bit number (the "coin toss") when it starts, and draws a new one whenever it becomes leader. It includes this value — its "coin" — in every heartbeat \[see [Heartbeats](#heartbeats)\], so every Virgil knows every other Virgil's coin. When an election is needed, the highest coin wins.

### Triggering an Election

A follower that loses the leader doesn't act immediately. It first announces in its heartbeat that it has lost the leader, and waits a few seconds, so that every other follower that lost the leader has time to announce it too. Only then does the follower with the highest coin take over. A leader that can still be heard but has stopped leading (because it was stopped from the web UI, for example) counts as lost straight away.

### Rules

1. **The incumbent stays leader.** A Virgil that starts up and finds a leader already running follows it. This prevents a reboot or an update from disturbing the rest of the group.
2. **If the leader is lost,** the followers that lost it (and can still see each other) choose a new leader according to the coin toss \[see [The Coin Toss](#the-coin-toss)\].
3. **If two or more leaders see each other,** only one may stay leader. To choose between them, Virgil asks whether each leader was *established* (whether it had been part of the group, hearing other members, before it started leading). An established leader always beats one that isn't. Between two established leaders, the one that wins the coin toss stays leader. Every other leader becomes a follower.
4. **If no Virgil is leading at startup,** the Virgils that can see each other choose a leader by coin toss. 

A Virgil can always be made leader upon request \[see [Become Leader](#become-leader)\].

No Virgil is better suited to lead than any other.

### States

| State | Meaning | Becomes |
|---|---|---|
| `LISTEN` | Looking for the other members of the group. | `SYNC`, if a leader is already running or another listener wins the coin toss; `LEADER`, if this Virgil wins, or hears nobody before the listening timeout. |
| `SYNC` | Setting up as a follower of the leader. | `FOLLOWER`, once set up; `LISTEN`, if the leader disappears. |
| `FOLLOWER` | Following the leader. | `LEADER`, under rule 2, or when made leader \[see [Become Leader](#become-leader)\]. |
| `LEADER` | Leading. | `FOLLOWER`, under rule 3, or when another Virgil is made leader \[see [Become Leader](#become-leader)\]. |
| `STOPPED` | Stopped from the web UI or `virgilctl`, with the timing services off. | `LISTEN`, when started again. |

### Timings

| Timing | Value | Meaning |
|---|---|---|
| Visible | 3 s | A member counts as visible if this Virgil has heard its heartbeat within this time. |
| Listen settle | 3 s | How long a Virgil listens (or announces that it has lost the leader) before initiating an election. |
| Listen timeout | 10 s | How long a Virgil listens for a leader at startup before leading alone. |
| Leader loss | 30 s | How long a follower goes without hearing its leader before treating it as lost.  |
| Network wait | 60 s | How long the election waits for the management interface to get an address.  |

### Become Leader

"Become leader" (in the web UI) and `virgilctl role lead` force the lead to the chosen Virgil. `virgilctl` passes the request to the local `virgild`, which then asks the current leader to step down through the group API.

The chosen Virgil then becomes the leader, the old leader becomes a follower, and every other follower starts following the new leader. Due to the fundamental responsibility of Virgil being to keep the group's clocks in sync, a change in leader doesn't require much clock adjustment amongst followers. Dante devices shouldn't notice.

## The Group

### Finding Each Other

Virgils aren't configured with each other's addresses, as DHCP would wreak havoc, and setting static IPs or reserved leases isn't always practical. Virgil therefore makes such network wizardry unnecessary. Instead, each Virgil advertises itself over mDNS on its management interface. It uses the service type `_dante-virgil._tcp`, an instance name of `Virgil on <name>`, and a host name of `virgil-<Virgil ID>.local`. Using a unique, Virgil-only host name avoids a clash with the machine's own host name, which other software might publish on other interfaces. Each advertisement carries the Virgil's ID, its version, its ports, and its group's ID.

A Virgil only pays attention to other Virgils that advertise the same group ID. That way, several separate groups can share one network and politely ignore each other. A Virgil that isn't in a group yet shows *every* Virgil it can see, and necessarily so — it could not accept a group invitation otherwise.

Anyone on the management network can send an mDNS advertisement, so Virgil does not trust these. Whatever answers there must still present the member's certificate \[see [TLS](#tls)\]. Once a member's heartbeat has arrived, the address it came from — over a connection only that member could have made — is the one Virgil uses first for that member. It's also the only address a follower will give chrony as its leader: NTP isn't authenticated, so a forged advertisement mustn't be able to choose where a follower's time comes from.

A forged advertisement can't impersonate a member, but it could still keep members apart, by replacing the genuine advertisement with an address where nothing answers. To prevent this, Virgil will:
1. Remember where every member last answered over the group's mutual TLS (its address and group port), in `/var/lib/dante-virgil/contacts.json`; and
2. Keep the last three distinct advertisements for each Virgil ID, rather than only the latest, and tries each in turn.

### Joining

Joining a group uses a one-time invite token:

1. On any member, `virgilctl group invite` (or "Make an invite" in the web UI) creates a token. The token contains the member's addresses, its certificate's fingerprint, and a random secret. The secret works once and expires after an hour.
2. On the new Virgil, `virgilctl group join <token>` (or "Join group" in the web UI) connects to the member over TLS. Before sending anything, it checks that the member's certificate matches the fingerprint in the token, so the token can't be used to trick the new Virgil into joining an impostor. Then it sends the secret, along with its own certificate.
3. The member checks the secret, adds the new Virgil to its member list, and replies with the member list and every member's certificate. It then tells every other member about the newcomer \[see [Syncing Group Members](#syncing-group-members)\].

The web UI shows a new invite's token until the invite is used or expires, then closes it. Status lists the group's outstanding invites, and an invitation drops off that list when it's used. A join is refused if a different Virgil with the same Virgil ID is already a member (as would happen if a Clock Box's disk is cloned to make another). The first Virgil of a group creates it with `virgilctl group create`.

A join is also refused if the new Virgil is too old for a feature the group has switched on \[see [What the Group Supports](#what-the-group-supports)\], with a message saying to update it first. The secret is checked before anything else, but the invite is only used up once every check has passed: a join refused for another reason can try again with the same token.

The choice to use tokens rather than a password was deliberate: Virgil, when deployed, is a *critical piece of production infrastructure*. Under no circumstances should any device, Virgil or otherwise, be able to join a clocking group without an explicit invitation generated through human intervention on one of the existing group members.

### Syncing Group Members

Each Virgil keeps its own list of the group's members, and the group API only accepts members on that list. So every member has to agree on who's in the group, including members that were offline when someone joined or left.

Every entry in the list therefore records when it last changed: a member (with its name and certificate), or a removal (with the removed Virgil's certificate fingerprint). Two lists are merged by keeping, for each Virgil, whichever entry changed most recently. A removal therefore beats the joining that came before it, and re-inviting a removed Virgil beats its removal. Clock Boxes all keep the same time (which is rather the point of them), so "most recently" is reliable here, once a Clock Box's clock has settled; the same rules that protect the shared settings keep one that hasn't from changing the list \[see [Shared Settings](#shared-settings)\]. If a member and a removal changed at exactly the same moment, the removal wins.

Changes spread in two ways:

- **Straight away:** the member making a change (accepting a newcomer, or removing someone) sends its list to every member currently online.
- **Catching up:** every heartbeat carries a short digest of the sender's list. A member whose own digest differs will fetch the sender's list and merge it into their own.

Any member can change the list, just as any member can invite a newcomer.

### Removing and Leaving

"Remove from group" in the web UI and `sudo virgilctl group remove <name>` both remove another member. The removed Virgil is told to leave the group (while it still trusts the member removing it), and then every other member is informed of the departure. If the removed Virgil was the leader, the remaining members drop it from their election straight away, and elect a new leader.

A Virgil that has been removed from a group but was not online at the time of its removal will return to find no other Virgils talking to it. After a minute of no group activity, it will reach out to the other Virgils in its (former) group and ask if it has been kicked out. If they reply with yes, the web UI will offer to clear Virgil's group membership and forget its former groupmates.

If the Virgil being removed is the one you are working from, "Remove from group" is replaced with "Leave group" in the web UI or `sudo virgilctl group leave`. Leaving is just like a removal, except instead of being told that it has been removed from the group, Virgil announces its departure.

A removed member's certificate can't be taken out of the group port's running TLS setup until `virgild` restarts, but Virgil will nonetheless ignore requests from former group members.

### Shared Settings

Most settings describe one Clock Box and do not need to be shared, except for these, which are shared by the group:

- **`auto_trim`** only matters on the leader, but leadership moves! If it were on in one Clock Box and off in another, auto-trim would switch on and off whenever the lead changed hands.
- **The web UI's password:** members already trust each other, so it makes sense to set it once for the whole group. Every Clock Box in a Virgil group will thus share the same web UI password. Note that when a Virgil leaves the group, it will keep the group password until changed by another group (or manually by you).
- **The features switched on for the group** \[see [What the Group Supports](#what-the-group-supports)\].
- **The group's NTP key** \[see [Authenticated NTP](#authenticated-ntp)\].

These spread the same way as the member list: each setting records when it was last changed, heartbeats carry the changes, and a member that hears a newer change adopts it. "When" is by the clock of the Clock Box that made the change, which is a problem when a Clock Box first joins a group and hasn't yet aligned its clock. The following two rules prevent such a Clock Box from hijacking the group settings:
1. A Clock Box joining a group will always adopt the group's settings.
2. Only a Clock Box whose clock has settled with its group (i.e. it is a leader or a synchronised follower) can change settings.

A change is always stamped later than the one it replaces. This prevents a group from making a change, setting their clocks back six months, and then being unable to overwrite that change (since it's now six months in the future and will always be the "newest" change). 

Every change to the group settings goes into the event history \[see [The Event History](#the-event-history)\].

### What the Group Supports

Clock Boxes are updated one at a time, and for a while, a group can hold members on different versions. Some features would break a group in that state; such a feature is therefore only switched on once every member supports it:

1. Each feature names the version that introduced it.
2. A member supports a feature if its heartbeats report that version or later. A member that hasn't been heard from in the last minute supports nothing, and no features will be enabled for the group until that device returns and advertises its capabilities.
3. Once every member supports a feature, the leader enables it. It's recorded in the event history and the shared settings.

Until then, `virgilctl status` and the web UI's **This Virgil** section say what each feature is waiting for, for example "Authenticated NTP: waiting for Box B to be updated (it runs 1.1.0)". An older member ignores shared settings it doesn't know; a mixed group therefore keeps working as before in the meantime.

### TLS

Each Virgil generates its own self-signed certificate (EC P-256) when it's installed.

That certificate is the Virgil's identity. When a Virgil joins a group, every member of that group keeps a copy of the new member's certificate, and the group API (port 8741) will only accept connections presenting a group member's certificate, using mutual TLS. This is how members authenticate each other. This secures clocking groups with two layers of security: explicit, one-time invites, and TLS authentication amongst group members. 

Members don't check the validity dates of each other's certificates. The pin is what's trusted, and the dates add nothing to it. A Clock Box that boots with its clock behind can still reach its group, which is where it gets the time. Identities thus never expire.

A certificate from your own CA (or a public one) can be imported for use in the web UI \[see [Web Certificate](#web-certificate)\]. It's a second certificate, used only in the context of the web services, so a custom certificate does not change Virgil's identity within its group.

### Heartbeats

Every Virgil sends a heartbeat to the group once a second, through the group API. Heartbeats, and everything else a Virgil asks of its members, share one connection to each member, which the heartbeats keep open: a TLS handshake only happens when that connection is first made, not for every request. A heartbeat carries:

- `id`: the Virgil's ID.
- `name`: its display name.
- `version`: the version of Virgil it's running.
- `state`: its election state \[see [States](#states)\].
- `coin`: its coin value \[see [The Coin Toss](#the-coin-toss)\].
- `leader`: the ID of the Virgil it's following (or nothing, if it's the leader).
- `lost_leader`: whether it has lost its leader, and is waiting for the coin to decide who takes over.
- `handover_to`: the ID of the Virgil it's handing the lead to, while a handover is in progress \[see [Become Leader](#become-leader)\].
- `observing`: whether it's only observing the election, rather than taking part \[see [Configuration](#configuration)\].
- `established`: whether it had been part of the group before it started leading \[see [Rules](#rules)\].
- `ptp_identity`: the identity its ptp4l announces as grandmaster.
- `ptp_warnings`: any warnings from watching PTP \[see [Watching PTP](#watching-ptp)\].
- `dante_devices`: its local Dante devices, each with:
  - `name`, `address`, `mac` and `model`;
  - `ptpv2` and `aes67`: whether each is turned on;
  - `v1` and `v2`: what the Dante device is doing on each PTP version (following, leading, bridging, passive or off);
  - `grandmaster` and `servo`: the Dante device's PTPv2 grandmaster, and the state of its clock servo;
  - `follows_this_virgil`: whether it's following this Virgil \[see [What Each Device Sees](#what-each-device-sees)\];
  - `clock_offset_ppb`: its frequency offset, in parts per billion \[see [Automatic Trim](#automatic-trim)\];
  - `latency_ns` and `latency_average_ns`: its worst and average receive latency across its flows;
  - `latency_setting_ns`: its receive latency setting;
  - `late_packets`: its late packets, counted across all its flows;
  - `warnings`: any warnings about it.
- `clock`: what chrony and phc2sys are doing:
  - `source`: what chrony is following (the leader's address on a follower, or the PHC on the leader);
  - `system_offset_ns`, `last_offset_ns` and `rms_offset_ns`: the system clock's offset from that source, as chrony measures it;
  - `frequency_ppm` and `skew_ppm`: chrony's estimate of the system clock's frequency error, and how uncertain that estimate is;
  - `synchronised`: whether chrony considers itself synchronised;
  - `phc_offset_ns`, `phc_adjustment_ppm`, `phc_locked` and `phc_read_delay_ns`: phc2sys's figures for the PHC, on a follower (`phc_adjustment_ppm` is the frequency adjustment phc2sys applies, positive for faster);
  - `phc_trim_ppm`: the trim, on the leader.
- `alerts`: its open alerts \[see [Alerts](#alerts)\], each with an `id`, `kind`, `severity`, `label`, `device`, `title`, `summary`, and the time it opened (`since`).
- `recording`: whether it's logging (`active`), and how much it has written so far (`size`), or nothing if it isn't logging.
- `serving`: what it's serving:
  - `v1` and `v2`: whether it's serving each PTP version;
  - `v1_reason`: why it is or isn't serving PTPv1 \[see [Serving PTPv1](#serving-ptpv1)\].
- `members_digest`: a short digest of its member list \[see [Syncing Group Members](#syncing-group-members)\].
- `shared_settings`: the settings every member shares, as well as when it was changed \[see [Shared Settings](#shared-settings)\].
- `ptp_address`: its PTP interface's address.
- `device_settings`: its local Dante devices' enforce settings.

## Watching PTP

Each Virgil listens to all the PTP traffic on its PTP interface. A filter in the kernel passes only PTP (UDP ports 319 and 320) up to Virgil, so it ignores audio streams (which are necessarily on the same interface). From what it hears, Virgil learns:

- **Its own grandmaster identity**, from the Announce messages its own ptp4l sends. When those Announces stop, Virgil knows ptp4l has stopped serving (and gets rightfully upset).
- **Its local Dante devices.** Anything sending PTP on the PTP interface must be local, since PTP isn't (*shouldn't be*, but that's up to you to sort out) allowed to cross the wireless link. For each device, Virgil notes whether it's sending PTPv1 Sync messages (leading PTPv1), whether those Syncs come from a boundary clock naming this Virgil as their grandmaster \[bridging this Virgil's PTPv2 into PTPv1; see [Serving PTPv1](#serving-ptpv1)\], whether it's sending PTPv1 Delay Requests (following this Virgil over PTPv1), and whether it's sending PTPv2 Delay Requests (following this Virgil over PTPv2).
- **Leaks and impostors.** An Announce from another member of the group means PTP is crossing the link, which defeats the whole design, and as such Virgil will complain. An Announce from any other grandmaster gets a warning too \[unless it's a local Dante device that has already been reported for making itself the grandmaster; see [Dante Devices](#dante-devices)\].
- **Silence.** If nothing but this Virgil has sent PTP on its PTP interface for 60 seconds, while the interface has a link, Virgil will alert you. This may be a problem with your networking equipment \[see [Switches and PTP](#switches-and-ptp)\].

## Dante Devices

Virgil was built and tested with mixing consoles, but nothing in it is specific to mixers. Any Dante device can follow a Virgil's PTP, in theory. This section explains how Virgil finds, watches, and controls the Dante devices on its PTP interface.

### netaudio

Virgil talks to Dante devices through [netaudio](https://github.com/BRCook/netaudio), a Dante control tool by Christopher Ritsen. Virgil uses my fork of it, which adds PTPv2 control (among many other things), installed as `brcook-netaudio`: one netaudio service per machine, which Virgil, Headhunter and other programs share. Virgil's package depends on it (`netaudio-api-2`), and `install.sh` connects to it when it's installed.

- **The socket:** Virgil reads netaudio's HTTP API on `/run/brcook-netaudio/api.sock`, as a member of group `brcook-netaudio`, and sends `NetAudio-API-Version: 2` with every request. A netaudio that doesn't offer version 2 answers 406, and Virgil warns of that in particular.
- **The interface:** every few seconds, Virgil asks netaudio which interface it watches (`GET /dante-interface`). If it isn't the PTP interface, Virgil sets it (`PUT /dante-interface`), and netaudio restarts its services on that interface. netaudio keeps the choice in its own preferences, and waits for an address by itself. If its interface is fixed by its `--interface` option, Virgil leaves it, and warns.
- **Readiness:** `dante-virgil.service` is ordered after `brcook-netaudio.service`, and Virgil keeps trying until the socket answers.
- **Upgrading from 2.1:** the installers stop the netaudio Virgil ran before 2.2 and move its history into brcook-netaudio's. brcook-netaudio starts a history of its own as soon as it's installed: the old history replaces one under an hour old, and the files it replaces go to a `before-virgil` folder in `/var/lib/brcook-netaudio`. An older history stays, and so does the old one, in `/var/lib/dante-virgil-netaudio` until a purge.

netaudio sees every Dante device it can reach, which includes devices on the far side of the link. Every five seconds, Virgil reads netaudio's list of devices and keeps only the ones [Watching PTP](#watching-ptp) has heard on the PTP interface — this Virgil's local Dante devices. For each of those, it also reads netaudio's diagnostics: every receive flow's latency history, and its late-packet count.

If netaudio can't be reached, Virgil drops its readings for the Dante devices, rather than keep showing ones that are out of date.

### What Each Device Sees

netaudio reports what each Dante device itself says about its clock: the state of each of its PTP ports (following, leading, passive or off, for each PTP version), its PTPv2 grandmaster, the state of its clock servo, and its PTPv1 grandmaster. Virgil takes each device at its word wherever it can, since the device (ostensibly) knows best:

- A Dante device is "following this Virgil" if its PTPv2 grandmaster is this Virgil, or (when its PTPv2 port has gone passive) if its PTPv1 grandmaster is this Virgil.
- A Dante device leading PTPv1 with this Virgil as its grandmaster is bridging this Virgil's PTPv2 into PTPv1 \[see [Serving PTPv1](#serving-ptpv1)\].

Only when those figures are missing does Virgil fall back on the Delay Requests it hears itself.

Virgil warns when a Dante device:

- has PTPv2 turned off, so it can't follow this Virgil directly (it may still follow over PTPv1);
- has PTPv2 on, but isn't following this Virgil;
- is following another grandmaster (which Virgil names, if it's another member of the group);
- has made itself the grandmaster, which almost always means it can't hear this Virgil's PTP \[see [Switches and PTP](#switches-and-ptp)\];
- has had PTPv2 on for 20 seconds, but its servo still isn't synchronised;
- has AES67 mode set, but is waiting for a restart before it takes effect.

### Enforcing PTPv2 and AES67

A Dante device has to speak PTPv2 to follow Virgil directly. There are two ways to turn PTPv2 on:

- **Native PTPv2** turns on PTPv2 alone. My netaudio fork can do this, but it's only been tested on the Behringer Wing. Native PTPv2 allows AES67 mode to remain off.
- **AES67 mode** turns on PTPv2 too, but changes more than just the clock, and requires a 48 kHz sample rate.

Each Dante device has two settings, "Enforce native PTPv2" and "Enforce AES67", both off by default. While one is on, Virgil checks that setting on the device, and turns it back on whenever it finds it off (at most once every 30 seconds). This matters because some devices forget these settings: the Wing, for one, forgets native PTPv2 every time it reboots. Virgil only ever turns these settings *on*, never off. If you've asked Virgil to enforce something, turning it off on the device itself won't stick — Virgil will just [turn it on again](https://youtu.be/FCagg5Ax7EU), like you asked.

A Dante device's settings belong to the Virgil it's plugged into, which includes them in its heartbeats. Changing a device's setting from another Virgil's web UI sends the change to that device's Virgil through the group API, which applies and saves it exactly as if it had been changed locally. If that Virgil can't be heard, its devices' settings can't be changed. This prevents different Virgils fighting over whose device settings should win.

## Serving PTPv1

Dante's native clock runs on PTPv1, but some (all?) Dante devices can use PTPv2. A Dante device with PTPv2 turned on acts as a bridge: it follows its Virgil over PTPv2, and leads PTPv1 for everything else on its side as a *boundary clock*, naming Virgil as the grandmaster. A Dante device with PTPv2 on thus acts as a sort of translator, ingesting Virgil's PTPv2 and spitting out PTPv1 for any devices that don't speak PTPv2.

That said, it's possible that *no* available Dante devices speak PTPv2, so Virgil can serve PTPv1 when necessary.

### How It Serves PTPv1

Serving PTPv1 meant writing a PTPv1 grandmaster, because there isn't a maintained one for Linux. ptp4l only speaks PTPv2, and PTPd 1.x (the last PTPv1 implementation I could find) hasn't been maintained since around 2010, and only ever used software timestamps. That's not surprising: PTPv2 replaced PTPv1 in 2008, and almost nothing but Dante still uses PTPv1. Dante does, though, and turning PTPv2 on isn't always possible. Dante Controller only offers it as part of AES67 mode. Dante Domain Manager can turn native PTPv2 on by itself, but only while the device is enrolled in a domain: take it out, and it drops back to PTPv1 (and Audinate, for reasons that can only be explained by money, doesn't offer the switch anywhere else). My netaudio fork can now flip that switch directly, but not every device will accept it. Some Dante devices will therefore only ever speak PTPv1, and with nothing suitable already packaged for Linux, Virgil handles them on its own.

Virgil's PTPv1 grandmaster uses the subdomain `_DFLT` (as Dante does) and announces the flags `PTP_EXT_SYNC` (synchronised to an external reference), preferred, and stratum 1. Together, those make Dante devices choose Virgil as their PTPv1 leader (rather than the typical Dante behaviour of electing a leader amongst themselves).

The PTPv1 grandmaster runs inside `virgild` (the only instance where `virgild` is in the timing path) and shares ports 319 and 320 with ptp4l. It uses the NIC's hardware timestamps, which are in PHC time — the same clock ptp4l serves over PTPv2 — so Virgil's PTPv1 and PTPv2 agree exactly. ptp4l has already set the NIC up to timestamp every packet, so the grandmaster only has to ask to be given those timestamps, and never changes the NIC's settings. If a NIC gives no hardware timestamps, the grandmaster falls back on the kernel's software timestamps, and Virgil will display an alert.

Sharing the NIC's timestamps isn't entirely free, though. When a program asks for an outgoing packet to be timestamped, the NIC keeps that timestamp in a *transmit timestamp slot* until the program collects it. The Intel i226 (with a recent kernel) has four slots, so ptp4l and the PTPv1 grandmaster can each have a packet waiting without getting in each other's way. Some NICs have only one. On those (such as the Realtek RTL8126), a request made while the slot is full is simply ignored. If the ignored request is ptp4l's, ptp4l gives up with "timed out while polling for tx timestamp" and resets its port, which Dante devices see as their grandmaster disappearing. So, on a NIC with one slot, the PTPv1 grandmaster takes its transmit timestamps from the kernel instead. Timestamps for packets the NIC *receives* don't use the slots, however.

### Transmit Timestamp Slots

Virgil plans around what it has *measured* about each NIC's transmit timestamp slots, since the NIC itself doesn't report how many it has. Until a NIC has been measured, Virgil treats it as having one slot: the PTPv1 grandmaster leaves the NIC's transmit timestamps to PTPv2, and takes its own from the kernel. Virgil is built around PTPv2, so this prevents PTPv1 from overruling PTPv2.

Virgil measures a NIC by probing it, during a setup from scratch \[see [Setting Up From Scratch](#setting-up-from-scratch)\]. At that point ptp4l is stopped and the Dante devices are re-locking anyway, so nothing depends on the NIC for the few seconds the probe takes. The probe sends small test frames, each asking the NIC for a hardware transmit timestamp, and counts how many timestamps come back:

1. **Hardware timestamp capability:** one frame. If no timestamp comes back, the NIC doesn't support hardware timestamping.
2. **Slots:** several sender processes, one per CPU core (up to ten), all send one frame at the same time. The number that come back is thus the number of timestamp slots (up to the number of CPU cores). Twenty such rounds are run, and the median is taken as the "true" number of slots. Since this test is limited by the number of CPU cores, if every sender gets its timestamp, all the probe can say is that the NIC has *at least* that many slots.
3. **Contention:** two of the above sender processes (standing in for ptp4l and the PTPv1 grandmaster) each send a frame at the same instant, 50 times. A NIC that can't effectively share its transmit timestamp slots would lose a timestamp from nearly every pair; one that can share will lose none. This test decides whether sharing is possible at all.
4. **Load,** only if the contention test passed: two senders at 100 times their real rates (PTPv2's 8 Syncs a second, and PTPv1's 4) independently hammer the NIC for one second. If any timestamps go missing, the test runs again at 50 times the real rates for two seconds, then at 10 times for five, stopping at the first that passes (no lost timestamps). A fail at 100x but a pass at 50x is likely the NIC (or the CPU) falling behind on sheer volume, rather than running out of slots. The test that passes is the NIC's margin. If a NIC fails the 10x test, it's not suitable for sharing its transmit timestamps, and may not even be suitable for serving PTP reliably.

Since all of these tests rely on putting processes on separate CPU cores, they **are not reliable** on single-core machines. 

A timestamp that doesn't reach the probe isn't necessarily one the NIC dropped: on a busy machine (especially at boot, with few cores), a sender can give up waiting before its timestamp arrives. Each sender therefore waits up to 200 ms for its timestamp, and reads the NIC driver's lost timestamp counters. Drivers that don't keep track of lost timestamps are judged on the losses measured by Virgil, which is more likely to yield a false negative.

The test frames are plain Ethernet frames with the EtherType reserved for local experiments (`0x88B5`), sent to an unused, locally administered address. They aren't IP or PTP, so Dante devices ignore them, and switches discard them. In the worst case, the probe takes about ten seconds.

The result is saved in `/var/lib/dante-virgil-root/timestamping-probe.json`, a directory only root can write. (Up to Virgil 1.1.0 it was kept in `/var/lib/dante-virgil/`; `virgild` still reads a result from there until the NIC is next probed.) Once saved, a NIC is only probed again after a driver or kernel update. The probe can be turned off with the `probe_timestamps` setting (or "Probe timestamp slots at boot" in the web UI); a NIC that has never been probed stays unmeasured, and is treated as having one slot. If the probe can't run for any reason, the NIC stays unmeasured until the next setup from scratch. The probe never stops the timing services from starting.

Once a NIC is known to have more than one slot, ptp4l and the PTPv1 grandmaster both use its transmit timestamps. Every 30 seconds, Virgil checks the driver's statistics (`ethtool -S`) for a rising count of skipped or timed-out transmit timestamps, and ptp4l's log for "timed out while polling for tx timestamp". Either one means the NIC couldn't keep up with both PTPv2 and PTPv1, so the PTPv1 grandmaster moves to software timestamps, and Virgil records the NIC in `/var/lib/dante-virgil/timestamping.json` as having one slot.

### When It Serves

The `ptpv1` setting chooses when Virgil serves PTPv1:

- **`fallback`** (the default) serves PTPv1 only when nothing local can bridge this Virgil's PTPv2 into PTPv1. Dante devices should be used to bridge PTPv2 into PTPv1 where possible. Virgil stands by while any of the following are true:
  - a local Dante device is bridging (seen within the last 15 seconds);
  - netaudio shows a local Dante device with PTPv2 or AES67 on; or
  - no local Dante device uses PTPv1 at all (unless Virgil is already serving PTPv1, since its PTPv1 devices then follow it).

  After `virgild` starts, it watches the network for 20 seconds before deciding how to use PTPv1.
- **`always`** serves PTPv1 regardless.
- **`off`** never serves PTPv1.
- **`only`** serves PTPv1 *instead of* PTPv2: ptp4l doesn't run at all \[see [Serving PTPv1 Instead of PTPv2](#serving-ptpv1-instead-of-ptpv2)\].

Every time Virgil starts or stops serving PTPv1, every PTPv1 device on its side has to choose a new PTPv1 leader. Virgil's PTPv1 and PTPv2 serve the same clock, so the time doesn't jump, but every Dante device still has to change leaders and settle again. Virgil therefore avoids switching on a whim: under `fallback`, it re-checks every five seconds whether it should be serving PTPv1, but only switches once the answer has been "yes" or "no" for 15 seconds without a break. Virgil re-classifies a device as non-bridging after 15 seconds of silence, and then only decides to change PTPv1 modes once that state holds for another 15 seconds, so Virgil steps in after about half a minute. If the Dante device comes back before then, the pending switch is simply dropped. A change made from the web UI applies straight away, since we assume you know what you're doing.

### Serving PTPv1 Instead of PTPv2

Some deployments have no Dante devices that can speak PTPv2 at all. Serving PTPv2 here would be a waste of resources for Virgil — especially the precious hardware timestamp slot. The `only` setting ("Instead of PTPv2" in the web UI) turns ptp4l (and thus PTPv2) **off**, and leaves PTPv1 to serve on its own.

Nothing else changes. ptp4l normally turns the NIC's hardware timestamping on when it starts, so without it, `virgil-root hwstamp` does that instead (run by `dante-virgil-hwstamp`, after a setup from scratch, and whenever ptp4l stops). With the NIC's transmit timestamp slots to itself, PTPv1 uses hardware timestamps. PTPv1 also serves straight away (without the usual 20 seconds of watching).

Switching into or out of `only` mode is *make before break*. PTPv1 and PTPv2 both serve the same clock — so they already agree on the time — and thus the switch doesn't need a setup from scratch:

- **Into `only` mode:** PTPv1 starts first, alongside PTPv2, and Virgil waits until the Dante devices switch to PTPv1. Only then does ptp4l stop, and PTPv1 takes over the NIC's transmit timestamps.
- **Out of `only` mode:** ptp4l starts first and serves PTPv2, and Virgil waits until the first PTPv2 Announce goes out. PTPv1 then defaults to sharing mode (if the NIC supports it), and the usual rules decide whether it carries on serving or reverts to standby.

Starting or stopping ptp4l does not affect chrony or phc2sys.

## Automatic Trim

### What Dante Devices Report

Each Dante device reports its *frequency offset*: how far it's adjusting its own clock's rate to follow PTP, in parts per billion (netaudio's `clock_frequency_offset_parts_per_billion`). A positive frequency offset means the device is speeding its clock up to keep pace, so the grandmaster is running faster than the device's oscillator would like.

A Dante device with a large frequency offset all the time has less margin for error, and is more likely to lose lock when something disturbs it. The leader can relieve them by moving its own rate (its *trim*) towards what the devices prefer. Virgil's auto-trim handles this automatically, so that the stress of an unusually fast or slow crystal falls on the Clock Box rather than the Dante devices.

### The Rule

While it leads, a Virgil records the frequency offset of every Dante device in the group every five seconds, ignoring any frequency offset beyond ±100 ppm (which is unsalvageable). Once a minute, it considers a trim step:

1. It averages the frequency offset of all Dante devices over the last five minutes.
2. If the average is within ±0.2 ppm (of zero), it does nothing.
3. Otherwise, it moves the trim 30% of the way towards cancelling the average, but by no more than 0.1 ppm in one step (or 0.3 ppm while the average is more than 1 ppm out), and never beyond ±100 ppm in total. It applies the new trim through `virgil-root trim` without restarting anything, and saves it to Virgil's configuration file to persist across reboots.

Two Dante devices can't always both be satisfied. Each has its own crystal, and two crystals can differ by a few ppm, so a shared clock would never be able to accommodate both. The solution is to take the average of the whole group and try to match that; this brings the group's average frequency offset to zero, even if it means individual devices have larger frequency offsets than if they were individually targeted.

### Why It's Slow

These trim changes are deliberately small and slow. Each trim step on the leader necessarily changes the rate that every follower is measuring. chrony on the followers averages its measurements over several minutes, to filter out the jitter from the link (which is ultimately why any of this works in the first place). That means a change of rate on the leader takes tens of seconds, or longer, to show up on the followers. Large or frequent steps leave the followers unsure of the rate they're following.

So, auto-trim is slow: it considers a step at most once a minute, and only when chrony on every follower reports an RMS offset under 20 µs (which shows the followers have caught up with the previous step). It also waits a full minute after the trimming Virgil takes the lead, to let things settle after a leadership change. From a cold start, auto-trim can take up to half an hour to settle to the lowest group offset, but the system should typically be ready to pass audio within only a few minutes. Half an hour is a good warm-up target to be production-ready.

### When Dante Devices Don't Respond

If the trim has moved by 1 ppm or more over its last 16 steps, but the Dante devices' average has moved by less than a fifth of that, then the devices aren't responding to the trim at all. This makes auto-trim effectively blind, and if left unchecked, auto-trim would keep pushing the trim further and further with no change in the devices' frequency offsets. In this case, auto-trim pauses, and Virgil will display an alert. The pause ends after 10 minutes, or as soon as Virgil detects the Dante devices are responding to trim again, whichever comes first.

(A small but important detail: `phc_ctl` reads a negative number as a command-line option, so every `phc_ctl` command Virgil runs puts `--` before its arguments. Without it, any negative trim would fail.)

## Alerts

netaudio's daemon already detects audio problems on Dante devices — lost clock locks, muted audio, late packets and failed subscriptions — and reports them as *issues* (from netaudio 2.0 onwards). Every three seconds, Virgil reads the open issues for its local Dante devices.

When a new issue opens, Virgil logs it as an error, shows it on every Virgil's web UI in a red banner, and includes it in its heartbeats. When the issue closes, Virgil logs how long it lasted. Every opening and closing is also written to the event history \[see [The Event History](#the-event-history)\]. To keep the banner readable, alerts are grouped into one bar per device, with at most three bars visible at a time.

### Out-of-Date Issues

netaudio keeps an issue open until it sees the problem clear. If the device or flow goes away entirely, it never sees a resolution, and the issue stays open indefinitely. Virgil therefore ignores any issue netaudio hasn't seen for two minutes, whatever its state says, and records it as having "gone quiet".

### Recoveries netaudio Is Still Confirming

When a Dante device's clock comes back after a lost lock, netaudio keeps the issue open — summarised as "Recovering; waiting for five seconds of continuous healthy clock status" — until it has seen five healthy seconds in a row. The cause is in netaudio: its five-second count starts again whenever two healthy observations are further apart than its freshness window, so a device it observes less often than that can never complete the count.

Virgil therefore shows a "Recovering" issue quietly (as a note in Events, rather than a red banner), but only while the device itself reports that it's synchronised and following its Virgil. If the device stops reporting as synchronised, the issue becomes a full alert again immediately.

### The Event History

Alerts share one history with the things the group does, so the order of events is clear: a lock lost just after a new leader took over, for example, will make it abundantly clear if there is a causal relationship. Each Virgil records what it sees:

- Virgils joining, leaving, or being removed (and by whom) \[see [Syncing Group Members](#syncing-group-members)\];
- a new leader, whoever it is;
- the group's time being set (on the leader) and each follower resynchronising to it;
- PTPv1 starting or stopping, and switching into or out of PTPv1-only mode;
- timing being stopped or started on that Virgil.

Everything goes into `/var/lib/dante-virgil/events.jsonl` with one event per line. The log is rotated at 1 MB. The latest are read back when `virgild` starts, so the web UI's Events section and `virgilctl events` show what happened before a restart, too, which may be relevant! The Events menu shows the latest ten, with the rest on request.

## The Web UI

### Reading and Changing

Anyone who can reach a Virgil can read its web UI. Changing anything requires the password, which is set with `sudo virgilctl password` \[on any member: it's shared by the whole group; see [Shared Settings](#shared-settings)\] and stored as a scrypt hash. Until a password is set, the web UI is read-only. New passwords need at least 12 characters.

Once every member supports it \[see [What the Group Supports](#what-the-group-supports)\], passwords are hashed with stronger settings: scrypt with N=2^15, r=8 and p=3. A password hashed with Virgil 1.x's weaker settings is re-hashed with the stronger ones the next time someone logs in to the leader with it; that spreads like a change of password.

Logging in gives a session cookie that lasts 12 hours. The cookie is marked `Secure`, `HttpOnly` and `SameSite=Strict`. After five wrong passwords in a minute from one address, further attempts from that address are refused (even with the right password) until the minute is up. Every change also needs an `X-Virgil-Request` header, so no other page can make changes on a logged-in user's behalf. Changing the password logs everyone out.

The web UI has two pages. The main page holds what you watch and change during a show. Settings holds what you set once: network management, where the web UI answers, the web certificate, and software updates. The page is light or dark as your device is set, unless you choose one under **Theme** in the header. Each browser keeps its own choice.

The page is plain HTML, CSS and JavaScript. A strict content security policy only lets it load its own files. It builds every part of the page with `textContent` rather than HTML strings for added security.

Plain `http://` on port 80 redirects to HTTPS on port 443. netaudio's own web UI is passed through on port 8742, behind Virgil's login. Since the login cookie alone lets a request through there, requests made by any other origin's page are refused, going by what the browser says of where each came from (`Sec-Fetch-Site`, and `Origin`); another page can only open netaudio's, as the link on Virgil's page does. It answers on the same interfaces as Virgil's web UI. 

### Web Certificate

Browsers will complain about Virgil's self-signed identity certificate. To avoid that, `sudo virgilctl tls import-web --cert fullchain.pem --key privkey.pem` installs a certificate from your own CA (or a public one) for ports 443 and 8742. Before installing it, `virgilctl` checks that the key belongs to the certificate, that the certificate is valid now, and which of the Virgil's names and addresses it covers: its mDNS name (`virgil-<first 12 characters of ID>.local`), its management lease name (`<hostname>-mgmt`, with or without your network's domain), its hostname, and its IP addresses. It warns if the certificate covers none of them, or expires within 30 days. It then installs the certificate with its key readable only by `virgild`, and restarts `virgild` to use it. The `--yes` option skips the questions, which suits automatic renewal (certbot's `--deploy-hook`, for example).

A browser only accepts a certificate for the name or address it was used to reach. To browse to a Virgil by IP address or a local name, that address or name has to be in the certificate's subject alternative names. A private CA can issue such certificates, but public CAs won't.

Port 8740 and the group port keep using the identity certificate, since `virgilctl` and the other members check that certificate specifically.

## Graphs and Logging

### Graphs

Each Virgil keeps the last ten minutes of its own measurements in memory:

- its clock offsets;
- its local Dante devices' frequency offsets, receive latency (the worst flow, and the average across flows, against the device's latency setting) and late packets;
- the trim, while it leads; and
- the link's round trip, jitter and packet loss, from four small pings a second between each pair of members. 

Note: A round trip *should be* the same from either end, so only one member of each pair pings: the one whose Virgil ID sorts first. When a Virgil's PTP interface is separate from its management interface, it also pings each member's PTP interface. These can be told apart by the "(Dante)" and "(Mgmt)" labels. These pings do not use the NIC's transmit timestamp slots.

When a web UI asks for graphs, its Virgil fetches every other member's measurements through the group API, and merges them with its own. That way, a Dante device on the far side of the link is graphed in as much detail as a local one. When there are more points than fit on a chart, latency, round trip, jitter and late packets keep each stretch's worst value (so a spike is never averaged away), while the others keep the average.

Each line in a chart's legend shows its current value, and a summary that describes it over the window shown. What the summary describes depends on what the chart measures:

| Chart | Summary |
|---|---|
| Clock offset, PHC offset | Peak |
| Receive latency (worst flow) | Max |
| Receive latency (average) | Median and spread |
| Late packets | Total in the window |
| Frequency offset, trim | Range, lowest to highest |
| Ping round trip, jitter | Max |
| Ping packet loss | Mean |

The page draws the charts itself, on canvases, with windows from 30 seconds to 10 minutes. They're arranged in three labelled rows of related charts: **Clocks** (offset from the leader, PHC offset, and the trim), **Dante devices** (receive latency across the full width, then late packets and each device's frequency offset), and **Link** (round trip, jitter and packet loss). A chart that measures time has its own unit, chosen by clicking the unit beside its title. Clock offsets start in the page's unit (nanoseconds, by default), receive latency and round trip in milliseconds, and jitter in microseconds.

### Logging

"Start logging" logs this Virgil and, if asked, every other group member it can hear. No audio is recorded. Each Virgil writes the following under `/var/lib/dante-virgil/recordings/`:

- its status, every two seconds, without the event history;
- its graphs, every 30 seconds (each covering 40 seconds, so no data is lost);
- each local Dante device's netaudio diagnostics, every five minutes, excluding data covered by the graphs;
- the event history during the session;
- its timing services' logs;
- any notes added from the web UI.

A member that restarts during a session starts logging again as soon as the Virgil that began the session can hear it. It continues with the same log, leaving a note marking the gap. A member that couldn't be heard when the session began joins it the same way. Both are recorded in the event history.

"Stop logging and download" stops logging on every Virgil it started, fetches their logs through the group API, bundles them all into one `.tar` file, and downloads it through the browser. Logging stops by itself after 24 hours, or when the disk has 500 MB left; a group's session that stops this way is stopped on every Virgil and bundled, just as if someone had pressed the button. Internally (and in the API), a logging session is called a "recording".

Additionally, Virgil will compile the results into a summary. For every measurement type (latency, jitter, trim, etc.), the summary gives the count, minimum, maximum, mean, median, standard deviation, and the 1st, 5th, 95th and 99th percentiles, plus the total for late packets. It also gives the share of the session each Dante device spent following and synchronised; each alert with how often it opened and for how long; the group's events; and any notes. It goes into the log as `summary.html` (to read) and `summary.json` (for tools). The **Summary** button beside the log entry in the web UI will open the summary. Times in `summary.json` are all in ns. Units can be cycled in the web UI, similar to the graphs, by clicking on the unit for each row.

The **Replay** button beside a saved log shows the page as it was at any moment of the session, as if it were live. A timeline across the top of the page shows the whole session at a glance (each Dante device's worst-flow latency, with late packets in red, and notes, alerts and the group's events marked along the bottom); clicking or dragging along it moves through the session. The status sections move in two-second steps, as status was logged, while the graphs are at full resolution.

The [web replayer](https://brcook.github.io/dante-virgil/) replays a saved log on any device, without a Clock Box. It's the same page, built from `replayer/` and published on GitHub Pages, with `offline.js` answering the page's requests in the browser: it reads the log you open, keeps each Virgil's status, graphs, events, notes and summary, and draws each moment's graphs exactly as virgild does. The page's Content Security Policy refuses every connection (`connect-src 'none'`): the log stays on the device that opened it. With a group's log, **View from** chooses which Virgil's page to show.

## Setting the Time

A Virgil's system clock and the clock it serves to Dante devices are, in effect, the same clock. On the leader, the system clock follows the PHC, which is the PTP time every Dante device follows; setting the time of day therefore moves the Dante devices' clock with it. Every device then has to re-lock, which interrupts audio for a few seconds.

Every 30 seconds, the web UI compares its Virgil's clock with the clock of the device it's open on (your laptop, for example), allowing for the time the request takes to travel there and back. "Sync time" arms on its first press, showing a warning, and acts only on a second press within 15 seconds. It then measures the difference again, and sends the correction:

1. On a follower, the request is passed to the leader.
2. On the leader, `virgil-root settime` steps the system clock by the correction, sets the PHC to match, and saves the new time to the hardware clock.
3. The leader then tells each follower to set up its timing services from scratch \[see [Setting Up From Scratch](#setting-up-from-scratch)\], so the follower steps its clock straight to the leader's new time. Without this, chrony on the follower would slew towards the new time instead, which could take hours.

It is **extremely important** that you understand what happens if you press the big red button. By forcibly stepping Virgil's clock this way, you will force every device following that clock to step to the new time. This **will** interrupt Dante audio.

## Networking

### Choosing Interfaces

Any interface can be the management interface. For the PTP interface, Virgil sorts the interfaces by what the kernel reports about their timestamping: hardware timestamping or software only \[which is bad; see [Software Timestamping](#software-timestamping)\].

Each interface is shown with its NIC's real name, such as "Intel I226-V", rather than its interface name. Virgil finds the NIC's PCI IDs in `/sys/class/net/<interface>/device/`, and looks them up in the PCI ID database (Debian's `pci.ids`, which the installer adds if it can). A NIC the database doesn't know yet is shown with its driver's name instead.

Some NICs need different settings. When the chosen PTP interface's driver has a *profile*, Virgil explains the difference and offers to apply it:

| Driver | NIC | Status | Differences |
|---|---|---|---|
| `igc` | Intel i225 and i226 | Tested (i226) | None. |
| `r8126` | Realtek RTL8126 | Tested | `hwstamp_ctl` must run before the PHC runs. Only one pending transmit timestamp. |
| `igb` | Intel i210 | Expected to work | Untested. |
| `r8169` | Realtek (in-kernel driver) | Tested | No PHC, so software timestamping only. |

### VLANs

The PTP and management interfaces can be VLANs on one NIC: for example, `enp1s0.20` for Dante and `enp1s0.30` for management, with the NIC on a trunk port. A VLAN counts as its NIC for everything about the hardware: the driver, the NIC's name and profile, timestamping and the PHC (the kernel passes timestamping requests on to the NIC). The web UI shows it as "enp1s0.20 (VLAN 20 on enp1s0, Intel I226-V, igc)". Virgil finds the NIC through the VLAN's `lower_<interface>` link in `/sys/class/net`, and the VLAN ID with `ip -d link`.

On one NIC, ptp4l has the hardware timestamps, for the Dante VLAN. chrony uses software timestamps on the management VLAN, unless it's allowed to share the NIC \[see [Hardware Timestamps for NTP](#hardware-timestamps-for-ntp)\].

Management can also stay untagged. On a hybrid switch port, with management as the port's PVID and VLAN 20 tagged, management goes on `enp1s0` and Dante on `enp1s0.20`:

```
allow-hotplug enp1s0
iface enp1s0 inet dhcp

auto enp1s0.20
iface enp1s0.20 inet dhcp
```

The Dante devices sit on untagged access ports in VLAN 20. Tagged PTP is no problem for the i226, which timestamps every packet it receives. A NIC that only timestamps the packets its PTP filter recognises may not look past a VLAN tag.

Changing interfaces from the web UI restarts `virgild` by itself; if using `virgilctl config set`, you must restart it yourself. Changing the PTP interface also sets the timing services up from scratch, so Dante devices will need to re-lock.

### Addresses

On the management interface, a self-assigned address (in `169.254.0.0/16`) only counts once it has been the interface's only address for 30 seconds. That gives DHCP time to provide a real address first, while still letting Virgil work on Dante networks without a DHCP server. On the PTP interface, any address counts immediately.

### ifupdown

Virgil is designed for Debian's default network setup, ifupdown with dhcpcd. At startup, and whenever the chosen interfaces change, `virgil-root dhcpnames` does three things:

- **It names each DHCP lease.** It adds `hostname <hostname>-ptp` (or `-mgmt`) to each chosen interface's stanza in `/etc/network/interfaces`, marked `# Set by Virgil`, which makes a router's list of leases show which address belongs to which interface. The new names take effect the next time each interface comes up.
- **It adds missing stanzas, when asked.** The Debian installer only configures the interface it installed through, so a Clock Box's other interface may never come up at boot. The web UI flags such an interface as "Interface not set up in OS", and choosing it offers to add a standard DHCP stanza (marked `# Added by Virgil`) and bring the interface up. A VLAN's stanza uses `auto`, since no hotplug event comes for a VLAN. ifupdown makes a VLAN named `<NIC>.<VLAN ID>` by itself; a VLAN with any other name also gets `vlan-raw-device`, which needs Debian's `vlan` package.
- **It keeps the PTP interface from becoming the default route.** It adds a marked block to `/etc/dhcpcd.conf` with `nogateway` for the PTP interface, and removes any existing default route through it straight away (as long as the management interface has a default route of its own, to prevent breaking single-interface deployments \[which are a bad idea but whatever\]).

The uninstaller removes Virgil's `hostname` lines and its `dhcpcd.conf` block. It leaves any stanzas Virgil added, since removing them could make a Clock Box unreachable.

### Turning Network Management Off

Each of the three can be turned off on its own, on the Settings page or with `virgilctl config set`. Both ask before turning one off.

| Setting | When off |
|---|---|
| `manage_lease_names` | Virgil removes its `hostname` lines. Each interface asks for its usual name from the next time it comes up. |
| `manage_gateway` | Virgil removes its `dhcpcd.conf` block, and leaves default routes through the PTP interface in place. |
| `offer_interface_setup` | Virgil stops offering to add stanzas. The stanzas it already added stay. |

While any of them is off, the Settings page and `virgilctl status` say so. Whatever the settings, both warn when the PTP interface has a default route.

### For Other Programs

Virgil publishes its network choices in `/run/dante-virgil-public/network.json`, readable by every program on the box. Another program that manages the network can read it and leave Virgil's interfaces, lease names and gateway to Virgil.

```json
{
  "version": 1,
  "ptp_interface": "eth0.10",
  "mgmt_interface": "eth0.20",
  "web_interfaces": "all",
  "manages_lease_names": true,
  "manages_gateway": true,
  "offers_interface_setup": true
}
```

`virgild` rewrites the file whenever one of these changes, and removes it when it stops (other than to restart). After a crash or a power cut an old copy can remain: trust the file only while `dante-virgil.service` is active. A new `version` means a change that older readers can't handle; new keys alone don't change it.

### Headhunter

When [Headhunter](https://github.com/BRCook/wing-headhunter) runs on the same box (`headhunter.service` is active), the main page has an **Open Headhunter** button. Each Virgil's card shows **HH** beside its name while Headhunter runs on that Virgil's box; it opens that Headhunter's page at the Virgil's management address. Each Virgil checks every 10 seconds and tells the others in its heartbeats.

Headhunter can publish where its page is in `/run/headhunter-public/web.json`, readable by every program on the box:

```json
{
  "version": 1,
  "port": 8048,
  "https": true
}
```

Virgil reads the file only while `headhunter.service` is active. Without the file, Virgil uses Headhunter's defaults: HTTPS on port 8048.

### Switches and PTP

Your network must prevent PTP from crossing the wireless bridge, but everything else should go through. That means blocking `224.0.1.129` (and `224.0.0.107`, if anything uses PTP's peer-delay mechanism).

You could always plug the PTP interface of a Clock Box directly into a Dante device. So long as the Dante device has multiple ports, you could use one for the Clock Box and the other for audio. However, if you need to serve *multiple* Dante devices with a single Clock Box, this may not work depending on whether the Dante device ports are switched or redundant. You are welcome — no, *encouraged* — to experiment.

## Configuration

Each Virgil has one configuration file, `/etc/dante-virgil/virgil.toml`. The web UI and `virgilctl` both edit it. Every setting applies only to that Virgil, except `auto_trim` and `web_password`, which are shared by the whole group \[see [Shared Settings](#shared-settings)\].

| Setting | Default | Meaning |
|---|---|---|
| `id` | generated at install | The Virgil ID, which identifies this Virgil within its group. |
| `name` | the host name | The name shown in the web UI and in other Virgils' status. A new name also replaces the old one in the group's member list. |
| `ptp_interface`, `mgmt_interface` | none | The chosen interfaces \[see [Choosing Interfaces](#choosing-interfaces)\]. |
| `nic_profile` | none | The NIC profile in use, if any. |
| `trim_ppb` | 0 | The PHC's rate while this Virgil leads, in parts per billion.|
| `auto_trim` | true | Whether to steer the trim towards the Dante devices' preferred rate while leading \[see [Automatic Trim](#automatic-trim)\]. Shared by the group. |
| `ntp_hwtimestamp` | true | Whether chrony may use hardware timestamps on the management interface, where it's safe \[see [Hardware Timestamps for NTP](#hardware-timestamps-for-ntp)\]. |
| `keep_processor_awake` | true | Keep the processors out of their sleep states while Virgil runs \[see [Processor Sleep States](#processor-sleep-states)\]. |
| `ntp_hwtimestamp_share` | false | Whether chrony may share the PTP interface's NIC for those timestamps, given three measured slots \[see [Hardware Timestamps for NTP](#hardware-timestamps-for-ntp)\]. |
| `ptpv1` | `fallback` | When to serve PTPv1: `fallback`, `always`, `off`, or `only` (instead of PTPv2) \[see [When It Serves](#when-it-serves)\]. |
| `probe_timestamps` | true | Whether to probe the PTP interface's transmit timestamp slots during a setup from scratch \[see [Transmit Timestamp Slots](#transmit-timestamp-slots)\]. |
| `check_updates` | true | Whether to ask GitHub once a day for a newer Virgil, and say so \[see [Checking for Updates](#checking-for-updates)\]. Nothing is installed. |
| `web_interfaces` | "all" | Where the web UI answers: `"all"` (every interface except the PTP one), or a list of interfaces \[see [Ports](#ports)\]. |
| `manage_lease_names`, `manage_gateway`, `offer_interface_setup` | true | Network management \[see [Turning Network Management Off](#turning-network-management-off)\]. |
| `phc2sys_kp`, `phc2sys_ki` | 0.03, 0.0005 | phc2sys's servo on a follower \[see [Follower](#follower)\]. Gentler values make the PHC's rate steadier, at the cost of a larger offset from the system clock. |
| `chrony_filter` | 8 | How many measurements chrony on a follower merges into each sample, by their median, from 1 (none) to 16 \[see [Follower](#follower)\]. |
| `observe_only` | false | Only take part in the election as an observer; roles are then set by hand with `virgilctl role`. Meant for testing. |
| `web_password` | none | The web UI's password, as a scrypt hash. Shared by the group. |
| `auto_trim_changed`, `web_password_changed` | 0 | When each shared setting was last changed, so the latest change wins across the group. |
| `devices` | none | For each local Dante device, by MAC address: whether to enforce native PTPv2, and whether to enforce AES67. |
| `group` | none | The group's ID, and its members with their certificates. Set by creating or joining a group. |

## APIs

### Web UI and Monitoring

The web UI's API is on ports 443 and 8740. Reading is open to anyone who can reach the Virgil; everything else needs a login.

| Method and path | Does |
|---|---|
| `GET /api/v1/status` | Everything about this Virgil, and about its members (from their heartbeats) and their Dante devices. `virgilctl` and monitoring tools read this. |
| `GET /api/v1/graphs?window=<seconds>` | The graphs, merged across the group. |
| `GET /api/v1/time` | This Virgil's clock. |
| `GET /api/v1/membership?id=<Virgil ID>` | Whether a Virgil is a member of this Virgil's group, or was removed from it. |
| `GET /api/v1/session`, `POST /api/v1/login`, `POST /api/v1/logout` | Logging in and out. |
| `POST /api/v1/lead`, `/stop`, `/start` | Becoming leader, and stopping and starting the timing services. |
| `POST /api/v1/trim`, `/auto-trim`, `/ptpv1`, `/probe-timestamps`, `/check-updates`, `/web-interfaces` | Settings. |
| `POST /api/v1/processor-awake` | `keep_processor_awake`, applied at once. |
| `POST /api/v1/ntp` | chrony's hardware timestamps: `enabled` and `share`. chrony restarts to apply them. |
| `POST /api/v1/network` | The network switches. Turning one off needs `"accept": true`; without it, the reply is a 409 saying what turning it off means. |
| `POST /api/v1/device` | A Dante device's enforce settings. With `virgil` set to another member's ID, the change is passed to that member. |
| `GET`, `POST /api/v1/interfaces` | Listing and choosing interfaces. |
| `POST /api/v1/group/create`, `/invite`, `/join` | Creating a group, inviting a Virgil into it, and joining one. |
| `POST /api/v1/group/remove`, `/leave` | Removing another member, and leaving the group. |
| `POST /api/v1/time/sync` | Setting the group's time \[see [Setting the Time](#setting-the-time)\]. |
| `POST /api/v1/recording/start`, `/stop`, `/note`, `GET /api/v1/recordings[/<name>]`, `GET /api/v1/recordings/<name>/summary`, `POST /api/v1/recordings/delete` | Logging sessions. |
| `POST /api/v1/replay`, `GET /api/v1/replay[/at]` | Replaying a saved log: preparing it, its overview, and any moment of it. |

### Group

The group API is on port 8741, and only accepts connections from other members \[see [TLS](#tls)\]. Its paths are `/group/v1/heartbeat`, `/members`, `/ping`, `/handover`, `/device`, `/graphs`, `/settime`, `/resync`, `/recording`, `/recordings/<name>` and `/recordings/delete`.

### virgilctl

| Command | Does |
|---|---|
| `status`, `events` | Show the group, its Dante devices, clocks and alerts, or the recent history of alerts and the group's events. |
| `interfaces` | List the interfaces, with their NICs, timestamping and profiles. |
| `config show`, `config set <key> <value>` | Show or change a setting. Choosing an interface offers its NIC's profile, and a missing stanza, where needed. |
| `role lead`, `role stop`, `role show` | Make this Virgil the leader, stop it, or show its role. With `observe_only` set, `role leader` and `role follower` set the role by hand. |
| `group create`, `invite`, `join <token>`, `show`, `remove <name>`, `leave` | Manage the group. |
| `device <device> [ptpv2\|aes67] [on\|off]` | Show or change a local Dante device's enforce settings. |
| `trim [ppm]` | Show the trim and each Dante device's frequency offset, or set the trim. |
| `password [--clear]` | Set (or clear) the web UI's password. |
| `upgrade` | Install Virgil's newest release on this Clock Box \[see [Checking for Updates](#checking-for-updates)\]. |
| `tls init`, `show`, `import-web`, `remove-web` | Manage certificates. |

## Installation

```
git clone https://github.com/BRCook/dante-virgil.git
cd dante-virgil
sudo ./install.sh
```

`install.sh` does the following:

1. installs the Debian packages Virgil needs, skipping `apt` entirely when nothing is missing (and adding `pci.ids` if it can);
2. creates the `dante-virgil` user, with permission to read the system journal (where phc2sys's reports appear), and adds it to group `brcook-netaudio` when brcook-netaudio is installed;
3. checks that `requirements.txt` matches `pyproject.toml` and `uv.lock`, refusing to go on if it doesn't, then builds the Python environment from `requirements.txt`, and builds Virgil with the build tools in `build-requirements.txt`;
4. installs the systemd units, a tmpfiles entry, the polkit rule, and an AppArmor addition that lets chrony read Virgil's configuration and the group's NTP keys;
5. masks Debian's own `chrony.service`;
6. generates the Virgil ID and certificate, if they don't exist yet;
7. links `virgilctl` into `/usr/local/bin`;
8. stops the netaudio Virgil ran before 2.2, and moves its history into brcook-netaudio's state folder (once, while brcook-netaudio has none of its own); and
9. starts `virgild`.

Running it again from a newer copy of the repository updates Virgil, keeping its configuration, ID and certificate. It only restarts `virgild` itself and not the timing services; updating Virgil therefore doesn't disturb any Dante devices. `uninstall.sh` reverses the installation, keeping the configuration and the saved logs and history (`/var/lib/dante-virgil`); `--purge` removes those too, as `apt purge` does for the package.

### Packages

Each release comes as a Debian package for each of amd64 and arm64.

Releases are built by GitHub Actions when a version is tagged, and only if the test suite passes on Debian 13 first. Each release includes a `SHA256SUMS` file listing every file's SHA-256, so a download can be checked with `sha256sum -c SHA256SUMS --ignore-missing`. GitHub also signs a statement that each file was built by this repository's release workflow, which you can check with `gh attestation verify dante-virgil_<ver>_amd64.deb --repo BRCook/dante-virgil`.

The package serves the same function as `install.sh`, with three differences:

- Virgil's Python dependencies come with it;
- Debian's packages come from `apt` (chrony, linuxptp, and so on), and brcook-netaudio is a dependency: install both files in one `apt install`; and
- The systemd units, tmpfiles entry and polkit rule go to the correct Debian locations (`/usr/lib` and `/usr/share`, `/usr/bin`).

As with `install.sh`, installing or upgrading the package only restarts `virgild`. Removing it stops Virgil, keeping the configuration; purging it removes everything, including the `dante-virgil` user, and the user and history of the netaudio Virgil ran before 2.2.

Installing the package over a git installation removes `install.sh`'s copies in `/usr/local` (which would otherwise take precedence), and keeps the configuration, ID and certificate.

For Clock Boxes without internet access, each release also has an offline bundle. It includes brcook-netaudio's package, at the version named in `packaging/netaudio-version`, checked against that netaudio release's `SHA256SUMS`.

### Checking for Updates

Once a day, while the `check_updates` setting is on (as it is by default), `virgild` asks GitHub for Virgil's latest release. It also checks a minute after starting, and as soon as the setting is turned back on. If a new release is available, Virgil will alert you. Virgil never installs an update by itself; as a critical piece of production infrastructure, Virgil should only be updated by a person.

`sudo virgilctl upgrade` installs the newest release on the Clock Box it runs on. It only installs this project's latest release (if it's newer than the version running). The download is checked against the release's `SHA256SUMS`. It refuses while a logging session is running, as an update would break the log. Like installing by hand, it restarts `virgild` but not the timing services, and audio isn't interrupted. Each Clock Box in a group must be upgraded separately.

netaudio checks for its own updates, once a day, while its `check_updates` setting is on. Virgil reads the result from netaudio every 10 minutes. While a newer netaudio is available, **Software** on the Settings page and `virgilctl status` show its version, a link to its release notes, and the command that installs it: `sudo brcook-netaudio upgrade`. Upgrading netaudio restarts netaudio, but neither `virgild` nor the timing services.

## Testing

Only consoles have been tested so far. Other Dante devices should be well-behaved (Virgil only relies on standard Dante behaviour, as reported through netaudio), but that's yet to be proven.

## Known Limitations

- **Two radio hops** haven't been tested.
- **Downgrading a member** to a version older than a feature its group has switched on isn't supported: the feature stays on, and the older member can't take part properly. The web UI and `virgilctl status` say which member is too old.
- **Dante devices other than consoles** haven't been tested yet \[see [Testing](#testing)\].
>*Audinate, non ti crucciare.*
>
>In *Inferno*, Dante's journey begins at the river Acheron, where the ferryman Charon refuses to carry him across. Virgil, his guide, politely says "Noted. He's crossing anyway."
>
>It is widely held that Dante cannot be transmitted wirelessly. Virgil politely says "Noted..."

# Virgil

**Dante over a wireless bridge**

Virgil acts as a local clock master for Dante devices. Installed on a small Debian device, multiple Virgils can be synced together across wireless links to create a multi-zone Dante deployment without the issues that arise from trying to sync PTP clocks over a jittery wireless network.

[Install](#install) · [Getting started](#getting-started) · [Using Virgil](#using-virgil) · [How it works](#how-it-works) · [Design](docs/design.md) · [wireless-dante](https://github.com/BRCook/wireless-dante)

![Virgil's web UI, showing the leader, the follower and both Dante devices](docs/images/overview.png)

> [!NOTE]
> This project is AI-assisted.

## What you get

Dante devices agree on the time using PTP, and PTP doesn't fare well over a wireless connection: the radio adds far more jitter than PTP can cope with. In [wireless-dante](https://github.com/BRCook/wireless-dante), we solved this with a **Clock Box** on each side of the wireless bridge, plugged into its side's Dante devices, keeping the two sides in step over NTP (which is far more forgiving) and serving each side's Dante devices their own PTP. It worked, but every Clock Box was configured by hand.

Virgil does all of that for you. Install it on each Clock Box, put them in a group, and watch the magic happen.

## Features

| Area                | What it does                                                                                                                         |
|---------------------|--------------------------------------------------------------------------------------------------------------------------------------|
| **Leadership**      | The Clock Boxes find each other and elect a leader. If the leader disappears for any reason, another Virgil takes over seamlessly. A **Become leader** button in the UI will force a transfer of power. |
| **Clock trim**      | The leader slowly steers its clock rate towards what the Dante devices prefer. The stress of wrangling an unusually fast or slow clock then lies with Virgil rather than the Dante devices. |
| **Device control**  | Turn on native PTPv2 or AES67 mode on supported Dante devices via [netaudio](https://github.com/BRCook/netaudio). |
| **PTPv1**           | Serves PTPv1, the native language of Dante, if necessary.                                                                            |
| **Alerts**          | Lost locks, muted audio and late packets are all reported in Virgil's UI for quick reference.                                        |
| **Data**            | The last 10 minutes of clock offsets, receive latency, late packets, and the link's round trip, jitter and loss are graphed in the web UI. |
| **Logging**         | Records logs and performance data on both Clock Boxes at once, with optional notes. Built for soak testing.                          |
| **Housekeeping**    | Real NIC names, custom DHCP lease names, missing interface setup (each of these can be turned off), sync time from your device, your own TLS certificate, netaudio's UI behind Virgil's login, and a notice when a newer version is released. |

![Graphs of clock offsets, receive latency, late packets and the link](docs/images/graphs.png)

![A logging session's summary: every measurement from a night, at a glance](docs/images/summary.png)

## How it works

```
                 STAGE SIDE                  WIRELESS LINK                    FOH SIDE

 ┌────────────────┐   PTP   ┌─────────────┐       NTP        ┌─────────────┐   PTP   ┌────────────────┐
 │ Dante device B │◄────────│ Clock Box B │◄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄►│ Clock Box A │────────►│ Dante device A │
 └────────┬───────┘         │   follower  │                  │    leader   │         └────────┬───────┘
          │                 └─────────────┘                  └─────────────┘                  │
          │                                                                                   │
          └───────── Dante audio ──────────┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄─────────────────────────────────┘
```

One Clock Box is the **leader**, and its clock runs free. The other is a **follower**, and follows the leader over NTP, which (unlike PTP) copes perfectly well with a jittery connection once it's filtered properly. Each Clock Box serves PTP to its local Dante devices the old fashioned way (with cables). Which Clock Box acts as the "clock leader" doesn't matter, and can change at any time without the Dante devices noticing.

Virgil itself is never in the timing path, except when it serves PTPv1. chrony, ptp4l and phc2sys do the actual timekeeping; Virgil simply sets them up, starts and stops them, and takes logs. If Virgil crashes, the essential timing services are not affected.

The background, and why any of this works, is in [wireless-dante](https://github.com/BRCook/wireless-dante). Everything about how Virgil implements these concepts is in the [design document](docs/design.md).

## Requirements

| Requirement | Check | Notes |
|---|---|---|
| Two Clock Boxes running **Debian 13** (x86_64 or aarch64) | `cat /etc/debian_version` | Any machine will do. Virgil is not heavy. |
| A NIC with **hardware timestamping**, facing the Dante devices | `ethtool -T enp1s0` shows `hardware-transmit` and a PTP hardware clock | A second NIC for management is best rather than mixing Dante and control traffic. |
| A link that passes Dante, but **blocks PTP** | `sudo tcpdump -ni enp1s0 dst 224.0.1.129` shows nothing from the far side | You must block 224.0.1.129 from crossing the bridge. How you do this is not in the scope of this project. |
| Dante devices that can do **PTPv2**, or that do PTPv1 | Shown in Virgil's **Dante devices** section | Virgil can turn native PTPv2 on if the device supports it, but can use PTPv1 if necessary. |
| Internet access while installing (usually) | | Internet access is not required for regular use, **only** for regular installation. For fully airgapped systems, we offer an [offline bundle](#install). |

Virgil's PTP is not immune to the multicast handling issues that regular Dante clocks face. You should be familiar with IGMP snooping and queriers and how your network infrastructure handles multicast traffic before using Virgil. Virgil is not a replacement for Dante, it is an *extension* of it.

## Install

On each Clock Box (running Debian 13) download the package for its architecture (amd64 or arm64) from the [latest release](https://github.com/BRCook/dante-virgil/releases/latest), and brcook-netaudio's from [netaudio's latest release](https://github.com/BRCook/netaudio/releases/latest), then:

```bash
sudo apt install ./brcook-netaudio_*_amd64.deb ./dante-virgil_*_amd64.deb   # Install, or update: keeps your settings
sudo apt remove dante-virgil                       # Uninstall (purge, instead of remove, deletes your settings too)
```

Without internet access, use the `dante-virgil-offline` bundle instead: it holds every Debian package Virgil needs. Copy it to the Clock Box, unpack it, and run `sudo ./install.sh` inside.

To check that a download is legitimate, run `gh attestation verify <file> --repo BRCook/dante-virgil` with GitHub's `gh` tool.

Or, to install from a copy of the source, after installing brcook-netaudio's package:

```bash
git clone https://github.com/BRCook/dante-virgil.git
cd dante-virgil
sudo ./install.sh
```

```bash
git pull && sudo ./install.sh     # Update: keeps your settings
sudo ./uninstall.sh               # Uninstall (add --purge to remove your settings too)
```

Installation methods are fully compatible and can be interchanged.

## Getting started

Choose the interfaces, and set a password for the web UI, on each Clock Box:

```bash
virgilctl interfaces                               # See which NIC is which
sudo virgilctl config set ptp_interface enp1s0     # The NIC that will serve PTP (choose one with hardware timestamping)
sudo virgilctl config set mgmt_interface enp5s0    # The NIC for everything else
sudo systemctl restart dante-virgil
sudo virgilctl password
```

Put the Clock Boxes in a group:

```bash
sudo virgilctl group create        # On the first Clock Box
sudo virgilctl group invite        # Prints a one-time token
sudo virgilctl group join <token>  # On the second Clock Box
```

Then open either Clock Box at `http://<its address>` and enjoy the show.

## Using Virgil

Every Clock Box serves the same web UI, showing the whole group. Without the password, the UI is read-only. Your browser will probably complain about the certificate unless you [use your own](docs/design.md#web-certificate).

| Section          | What's there                                                                                         |
|------------------|------------------------------------------------------------------------------------------------------|
| **Alerts**       | Anything wrong with any Dante device.                                                                  |
| **Timing chain** | Both Clock Boxes, how far apart they are, and each detected Dante device. The **v1** and **v2** badges show which PTP version each Clock Box serves, and which each Dante device follows. Beside them, each Clock Box's management and PTP addresses. |
| **This Virgil**  | Its clock, **Become leader**, the trim, PTPv1, **Sync time**, its interfaces, its certificate, and its version.    |
| **Dante devices** | Every Dante device in the group and its settings.                                                         |
| **Logging**      | Start, add notes, stop, download, see a summary of every measurement, and replay the session.                           |
| **Graphs**       | The last 30 seconds to 10 minutes of everything.                                                     |
| **Events**       | Alerts, and what the group did: joins, leaves, new leaders, the time being set, and PTPv1 switching. |
| **Group**        | Invites, joining, and the other Clock Boxes.                                                         |

You can also replay a saved log on any device, without a Clock Box, in the [web replayer](https://brcook.github.io/dante-virgil/). The log stays on your device: your browser reads it.

Everything is available in the CLI:

```bash
virgilctl status               # Both Clock Boxes, their Dante devices, and any current alerts
virgilctl events               # Recent alerts and events
virgilctl trim                 # The trim, and each Dante device's frequency offset
sudo virgilctl role lead       # Make this Clock Box the leader
sudo virgilctl upgrade         # Install the newest release on this Clock Box
```

## Documentation

| Document | Contents |
|---|---|
| [Design](docs/design.md) | How Virgil works (in more detail than you probably want). |
| [Configuration](docs/design.md#configuration) | Every setting in `/etc/dante-virgil/virgil.toml`. |
| [virgilctl](docs/design.md#virgilctl) | Every command. |
| [API](docs/design.md#apis) | The web UI's API, for monitoring tools. |
| [Radio performance](docs/radio.md) | Tuning Dante's flows for a wireless radio. |
| [wireless-dante](https://github.com/BRCook/wireless-dante) | Where this started, and why any of it works. |

## Tested hardware

| Part | What I used |
|---|---|
| Dante devices | Behringer Wing Rack and Wing Compact consoles, with their internal Dante modules |
| Clock Boxes | Two small x86 machines running Debian 13 |
| PTP NIC | Intel i226 |
| Management NIC | Onboard Realtek RTL8168evl/8111evl (`r8169`) |
| Radio | Cambium cnWave V1000 |

Other NICs with hardware timestamping should work, but I've only tested the i226, so for anything else… good luck!

## Current limitations

- Only one radio hop has been tested. Multiple are *probably* possible with a sufficient latency budget.

## Related work

Do you have a Behringer Wing? Even better — do you have *two* of them? Then check out [Headhunter](https://github.com/BRCook/wing-headhunter), another little tool I made that allows you to remotely control preamp gain without an AES50 cable (such as when using Virgil). 

## Support the project

Virgil is, and always will be, completely free. If it's useful to you, there are two ways to help cover what it cost to make, since it needed testing on a lot of different hardware.

### Sponsorship

You can sponsor Virgil's development through [GitHub Sponsors](https://github.com/sponsors/BRCook), once or monthly. This is the most direct way to support me and my work!

### Ready-made kits

Don't want to build your own? I can supply a ready-to-use kit: two Clock Boxes with Virgil installed and already grouped, and a pair of Cambium cnWave V1000 radios configured as a point-to-point bridge. I can also provide preconfigured switches and access points, for an all-in-one wireless Dante deployment.

Each kit runs exactly the same Virgil as this repository, under the same licence. It comes with a username of your choosing and a temporary password, which you'll be asked to change when you first log in, and you set the web UI's password yourself. Nothing is locked down: change anything, or start afresh, as with any other Clock Box.

While every kit is configured and tested by me, I can't guarantee it will work with *your* Dante devices on *your* network.

[Get in touch](mailto:info@highpass.ca) for pricing and availability. Kits aren't affiliated with or endorsed by any manufacturer, including Audinate and Cambium Networks.

## Contributing and licence

Bug reports and pull requests are welcome; please open an [issue](https://github.com/BRCook/dante-virgil/issues) first for anything big. Virgil is released under the [AGPL-3.0-or-later](LICENSE).

> [!WARNING]
> Virgil is an independent project, and is not affiliated with, endorsed by or supported by Audinate or anyone else. Virgil *changes the clocking of live Dante devices*; use it at your own risk. Test **thoroughly** before taking it anywhere near a real show. I am not responsible if you break anything.

## Credits

Virgil started life as [wireless-dante](https://github.com/BRCook/wireless-dante), a hand-built prototype that proved the idea.

It uses [netaudio](https://github.com/chris-ritsen/network-audio-controller) by Christopher Ritsen, through [my fork](https://github.com/BRCook/netaudio), which adds PTPv2 control (and a lot more). Christopher's original is released under the Unlicense, and my changes under the AGPL-3.0-or-later. The actual timekeeping is done by [chrony](https://chrony-project.org/) and [linuxptp](https://linuxptp.nwtime.org/).

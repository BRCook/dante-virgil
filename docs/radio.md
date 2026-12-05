# Tuning a wireless radio
 
> **DISCLAIMER**
> 
> This guide is general information. It is not advice for your radios or your Dante devices, and nothing in here promises that a particular choice of settings will work for you. Every system behaves differently: test yours before you rely on it, and have a plan for when it fails. Like Virgil, this guide comes with no warranty of any kind, and its authors accept no responsibility for anything that follows from using it. See sections 15 and 16 of the [licence](../LICENSE).
 
Virgil keeps the clocks on each side of a wireless bridge in step. The audio still has to cross the bridge, and how a Dante device stuffs audio into packets decides whether it crosses cleanly. This guide covers the four settings that control the packing.
 
Where to find the settings, and which device decides what, is in netaudio's [flow performance guide](https://github.com/BRCook/netaudio/blob/master/docs/flow-performance.md).
 
## What a radio link struggles with
 
1. **Packets per second.** A radio spends air time and processing on every packet. Relatively little *bandwidth* can saturate a pair of radios if that bandwidth is spread out across too many tiny packets.
2. **Packet size.** It's possible that the MTU (largest packet size) set on your switches might not be the MTU of your wireless radio. The hardware inside that radio is almost certainly not equipped to break the packets up at the rate you need for Dante audio.
 
## The four settings
 
| Setting | Set on | Raising it | Lowering it |
|---|---|---|---|
| **Frames per packet** | Receiver for unicast (sender sets a minimum). Sender for multicast. | Fewer, larger packets. More packing delay. A lost packet takes a longer slice of audio. | More packets per second. Less packing delay. |
| **Channels per unicast flow** | Receiver | Fewer flows and fewer packets per second. Larger packets. A lost packet takes out more channels. | More flows and more packets per second. |
| **Channels per multicast flow** | Sender | Fewer flows and fewer packets per second. Larger packets. A lost packet takes out more channels. | More flows and more packets per second. |
| **Receive latency** | Receiver for unicast (sender sets a minimum). Sender for multicast. | More forgiving of jitter. More latency, possibly unsuitable for IEMs. | Less latency. Less forgiving of jitter. |
 
For a direction carrying `channels` channels at 48 kHz, 24-bit:
 
- Flows = channels ÷ channels per flow, rounded up
- Packets per second = flows × 48,000 ÷ frames per packet
- Audio per packet = channels per flow × 3 bytes × frames per packet
- Packing delay = frames per packet ÷ 48,000
 
On top of the audio, every packet carries 55 bytes of headers: 9 of Dante, 8 of UDP, 20 of IP, and 18 of Ethernet header and checksum.
 
### Stuff each packet
 
64 channels each way at 48 kHz, 24-bit:
 
| Channels per flow (cpf) | Frames per packet (fpp) | Flows | Packets per second (pps) | Audio per packet | Mbit/s | Spent on headers | Packing delay |
|---|---|---|---|---|---|---|---|
| 4 | 4 | 16 | 192,000 | 48 B | 158.2 | 53% | 0.08 ms |
| 4 | 16 | 16 | 48,000 | 192 B | 94.8 | 22% | 0.33 ms |
| 16 | 4 | 4 | 48,000 | 192 B | 94.8 | 22% | 0.08 ms |
| 16 | 8 | 4 | 24,000 | 384 B | 84.3 | 13% | 0.17 ms |
| 16 | 16 | 4 | 12,000 | 768 B | 79.0 | 7% | 0.33 ms |
| 20 | 16 | 4 | 12,000 | 960 B | 97.4 | 5% | 0.33 ms |
| 24 | 16 | 3 | 9,000 | 1,152 B | 86.9 | 5% | 0.33 ms |
| 16 | 32 | 4 | 6,000 | **1,536 B** | **0** | | 0.67 ms |
 
The 64 channels of audio come to 73.7 Mbit/s. Everything else is headers, plus empty channels in the 20- and 24-channel rows.
 
- **Dante's default of 4 channels per flow is a poor fit for a radio.** At 4 frames per packet, 64 channels take 192,000 packets per second, and more than *half* of what the radio transmits is headers.
- **More channels per flow costs no latency.** 16 cpf × 4 fpp sends the same 48,000 packets per second as 4 cpf × 16 fpp, with a quarter of the packing delay.
- **16 × 16 is a comfortable middle:** 12,000 packets per second, with 7% spent on headers.
- **Pick a number of channels per flow that divides evenly.** Every packet carries all of its flow's channels, used or not. 64 channels at 20 per flow fill 80 slots: the same 12,000 packets per second as 16 × 16, plus 18.4 Mbit/s of useless.
- **Senders have limits.** Every device will have a maximum number of channels per flow. Find it early.
 
### Don't overstuff them
 
- **Dante fits 1,463 bytes of audio in a packet** on a standard 1,500-byte MTU. A unicast flow that needs more will fail: 16 cpf × 32 fpp at 24-bit needs 1,536 bytes.
- **Your radio may fit less.** Radios often add headers as frames cross the link, like VLAN tags or a tunnel, and those come out of the MTU. Check your radio's MTU, and leave some room.
- **Big packets hurt more when they're lost.** At 16 × 16, one lost packet is 0.33 ms of audio on 16 channels.
 
We suggest 700 to 1,400 bytes of audio per packet.
 
### Set the latency last
 
The receive latency has to cover:
 
- the packing delay;
- the time a packet takes to cross the network, radio included;
- the worst-case jitter over the radio; and
- a healthy margin.
 
Radios are far more jittery than cables, and need more margin. Set the latency above the highest latency your receivers report over a long test. Lower it only after a long test at the lower value comes back with no late packets.
 
## What our tests found
 
### Setup
 
- **Radios:** a Cambium cnWave V1000 pair (60 GHz), point to point, indoors.
- **Audio:** two Dante devices sending 64 channels to each other at 48 kHz, 24-bit, as unicast flows.
- **Measurements:** each receiving device's highest measured latency and late packets, sampled every 5 to 10 seconds by netaudio.
 
### Packet rate
 
16 channels per flow (four flows each way), receive latency 3 ms, 2 minutes per step:
 
| Frames per packet | Packets per second, each way | Packing delay | Highest measured latency |
|---|---|---|---|
| 16 | 12,000 | 0.33 ms | 1.85 ms |
| 8 | 24,000 | 0.17 ms | 1.35 ms |
| 4 | 48,000 | 0.08 ms | Erratic, average 2.4 ms|
 
At 48,000 packets per second, the link saturated while carrying 95 Mbit/s each way. You can tell the radios are struggling because the average latency increases, in addition to an increase in jitter.
 
### Latency floor
 
16 channels per flow at 16 frames per packet, 3 minutes per step:
 
| Receive latency | Highest measured latency | Late packets | Audio |
|---|---|---|---|
| 3 ms | 1.69 ms | 0 | Clean |
| 2 ms | 1.65 ms | 0 | Clean |
| 1.5 ms | 1.60 ms | 40 | Clean to the ear |
| 1 ms | 1.40 ms | 10,520 | Unusable |

 
### Unicast and multicast
 
The advantage of multicast flows is that a single Dante device can serve multiple receivers at once, without duplicating unicast flows and thus duplicating packets per second. Multicast handling can be a pain, however (which is true of Dante independently of Virgil).
 
For a point-to-point deployment (i.e. each flow only needs to serve a single Dante device), switching to unicast flows gets you the same performance with none of the IGMP headache.
 
## A starting point
 
For 64 channels each way at 48 kHz, in a point-to-point deployment, try this to start:
 
1. Use unicast flows.
2. On each receiver, set channels per unicast flow to 16.
3. Set the receive frames per packet to 16: 12,000 packets per second each way. 8 gives lower latency, at 24,000 pps, but may cause weak radios to struggle.
4. Set the receive latency to 3 ms.
5. Remove the subscriptions and add them again. Unicast flows keep the settings they were created with, and must be recreated if any settings change.
6. Test thoroughly (using Virgil's logging feature) before going lower.
 
Virgil also needs PTP blocked from crossing the radio (see [Requirements](../README.md#requirements)).
 
## Testing with Virgil
 
1. Start logging from the web UI, logging the other Virgils in the group too.
2. Change one setting at a time. Add a note to the log each time, saying what you changed.
3. After each unicast change, remove the subscriptions and add them again.
4. Watch the **Graphs**: each Dante device's **Receive latency** and **Late packets**, and the link's **Ping round trip**, **Ping jitter** and **Ping packet loss**.
5. Leave each setting running long enough to catch periodic spikes: at least 10 minutes, and preferably overnight.
6. Stop logging. The log's summary gives each Dante device's latency percentiles and peak, and its total late packets. Those are the only stats that matter here.
 
To look at a log away from the Clock Boxes, open it in the [web replayer](https://brcook.github.io/dante-virgil/).
 

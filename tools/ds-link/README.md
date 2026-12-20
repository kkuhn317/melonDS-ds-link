# melonDS DS Link (Linux desktop)

Experimental local wireless multiplayer between melonDS and a real Nintendo
DS. The desktop fork is based on melonDS 1.1. The
[Android build](https://github.com/kkuhn317/melonDS-android-ds-link) implements the same project on ARM64 Android.

## Current compatibility

Hosting Mario vs. Luigi and Minigames in New Super Mario Bros. has worked
on openSUSE using the RTL8822BU adapter and optimized driver. The generic
radio setup uses Linux AP and monitor mode with radiotap injection. Other
adapters require community testing. The driver must support concurrent
AP/monitor operation, 2.4 GHz 802.11b transmission, and sufficiently fast
responses to the DS. Joining a game hosted by real hardware is still
experimental and unavailable in the emulator.

## Build and run

Install the desktop dependencies described in [BUILD.md](../../BUILD.md),
and the Linux tools Python 3.9+, iw, iproute2, hostapd, hostapd_cli,
NetworkManager and sudo.

```sh
cmake -S . -B build -DCMAKE_BUILD_TYPE=Release
cmake --build build -j4
python3 tools/ds-link/radio.py --list
```

In melonDS firmware settings, enable overriding firmware settings and set
the MAC to `00:09:bf:11:22:33`. For stock-driver mode, users with another
firmware MAC may instead pass the matching `--host-mac`.

Set the joining console MAC to the address shown by the console's network
information. Specify an idle Wi-Fi adapter from the list (or omit
`--adapter` if exactly one candidate exists). Use a separate network
interface for ordinary Internet access while playing.

```sh
bash tools/ds-link/run.sh ./build/melonDS --adapter wlan1 --client-mac 00:11:22:33:44:55
```

Replace the example interface and MAC address. Open your own ROM in the
emulator, create a multiplayer lobby, then join from the physical DS. The
radio is restored when the emulator closes. The relay prints connection,
packet counts, timing diagnostics, and the previous 36 multiplayer events.
The fast reply toggle in melonDS is
Ctrl+Shift+J once gameplay has started.

## Optional optimized Realtek driver

The original host setup used a patched Linux RTL8822BU driver on openSUSE
kernel `7.3.5-2-default`. The corresponding driver source is under
`rtw88-ds-rate/rtw88`. It must be built against the matching kernel
development packages and has firmware/driver ABI requirements. The Linux
driver source retains its per-file SPDX license notices. The corresponding
license texts are included in [LICENSES](rtw88-ds-rate/LICENSES).

```sh
bash tools/ds-link/rtw88-ds-rate/build-driver
sudo bash tools/ds-link/rtw88-ds-rate/prepare-mok
```

If requested, reboot and enroll the module signing certificate before
running the optimized mode. This mode temporarily loads the custom driver
and restores the stock driver afterward.

```sh
bash tools/ds-link/run.sh --optimized ./build/melonDS wlan1 00:11:22:33:44:55
```

The optimized driver uses the same firmware MAC above and requires every
rtw88 interface to be idle during the module swap. Both TP-Link Archer T4U
v3 and T3U v1 use the relevant chipset. The desktop host was originally
verified with the T4U v3 radio. An independent packet capture adapter is now
optional.

## Keeping Android and desktop aligned

See [multiplayer compatibility and shared development](SYNC.md).

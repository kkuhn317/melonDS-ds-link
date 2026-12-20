# Desktop and Android development

| Component | Desktop | Android |
|---|---|---|
| Upstream melonDS common ancestor | 1.1 (`b86390e4`) | 1.1 (`b86390e4`) |
| Core used | melonDS 1.1 | Android core `240e514e`, 174 downstream commits from 1.1 |
| Frontend | Qt/SDL desktop | Android frontend `909647ba` |
| Radio transport | Linux hostapd and raw packets | USB OTG, LKL and Realtek driver |
| Physical DS joins emulator | Mario vs. Luigi and Minigames tested | Mario vs. Luigi tested, disconnects under investigation |
| Emulator joins physical DS | In development | In development |
| Timing | 15 ms join, 4 ms bootstrap, manual 8 ms gameplay | 15 ms join, 4 ms bootstrap, adaptive gameplay timing |
| Disconnect diagnostics | Recent poll, reply, ACK, and multiplayer end events | Recent radio, USB, and multiplayer end events |

Use the same upstream stable release as the common starting point where
possible. Keep the platform-specific frontends compatible with their upstream
cores. When updating either core, record the exact revision here and review
the other platform for equivalent upstream fixes.

For multiplayer changes that affect both platforms, open matching changes
in both repositories, compare the protocol behavior and timing, and test
each platform. Keep compatibility status current, including features
awaiting device testing. Platform-specific radio and UI changes may ship
independently.

Repositories:

- [Desktop melonDS DS Link](https://github.com/kkuhn317/melonDS-ds-link)
- [Android melonDS DS Link](https://github.com/kkuhn317/melonDS-android-ds-link)

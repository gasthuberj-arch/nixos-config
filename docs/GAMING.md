# Gaming Setup Guide

This document describes the gaming and game streaming configuration shared across `homelab` (full gaming stack, emulators, and Sunshine streaming) and `personal-laptop` (Heroic Games Launcher for Epic Games Store, GOG, and Amazon).

## Overview

The gaming module (`modules/services/gaming.nix`) provides:
- **Sunshine**: Game streaming server (compatible with Moonlight clients) — enabled on `homelab`
- **Steam & Proton**: Native PC gaming with Proton-GE compatibility layer and GameScope — enabled on `homelab`
- **Heroic Games Launcher**: Native support for Epic Games Store, GOG, and Amazon libraries — enabled on `homelab` and `personal-laptop`
- **Emulators**: Full collection of console emulators (Switch, PS3, PS2, Wii U, GameCube/Wii) — enabled on `homelab`
- **Controller Support**: Seamless pairing for Xbox (xpadneo), PlayStation, Switch Pro, and 8BitDo gamepads
- **Performance Tools**: GameMode, MangoHud overlay, and 32-bit graphics acceleration

## Sunshine Game Streaming

Sunshine is a self-hosted game streaming server that works with Moonlight clients.

### Configuration

Located in `modules/services/gaming.nix`:

```nix
homelab.services.gaming.sunshine = {
  enable = true;
  openFirewall = true;
};
```

### Web Interface

After enabling, access the Sunshine web UI at:
- HTTPS: `https://homelab.lan:47984`
- HTTP: `http://homelab.lan:47989`

### First-Time Setup

1. Access the web UI
2. Create an admin account
3. Configure your streaming settings:
   - Resolution and FPS
   - Video codec (H.264, HEVC, AV1)
   - Bitrate
4. Add games/applications to stream

### Client Setup

Install Moonlight on your client device:
- **Windows/Mac/Linux**: [Moonlight PC](https://github.com/moonlight-stream/moonlight-qt)
- **Android**: Moonlight from Google Play Store
- **iOS**: Moonlight from App Store
- **Steam Deck**: Available in Discover

### Firewall Ports

The following ports are opened automatically:
- **47984**: HTTPS Web UI
- **47989**: HTTP Web UI
- **47990**: RTSP
- **48010**: Video stream
- **47998/UDP**: Video
- **47999/UDP**: Control
- **48000/UDP**: Audio
- **48002/UDP**: Control

### Data Persistence

Sunshine configuration is persisted at:
- `/persist/var/lib/sunshine`

This survives reboots thanks to impermanence.

## Emulators

The following emulators are installed and configured:

### RetroArch
- **Systems**: NES, SNES, Genesis, Game Boy, GBA, and many more
- **Config**: `~/.config/retroarch`
- **Saves**: `~/.config/retroarch/saves`
- Launch from GNOME applications menu

### Dolphin
- **Systems**: GameCube, Wii
- **Config**: `~/.config/dolphin-emu`
- **Saves**: `~/.local/share/dolphin-emu`

### PCSX2
- **System**: PlayStation 2
- **Config**: `~/.config/PCSX2`
- **Saves**: `~/.local/share/PCSX2`
- **BIOS Required**: Place PS2 BIOS files in the BIOS directory

### RPCS3
- **System**: PlayStation 3
- **Config**: `~/.config/rpcs3`
- **Saves**: `~/.local/share/rpcs3`
- **Firmware Required**: Install PS3 firmware through the emulator

### DuckStation
- **System**: PlayStation 1
- **Config**: `~/.config/duckstation`
- **Saves**: `~/.local/share/duckstation`
- **BIOS Required**: Place PS1 BIOS files in the BIOS directory
- **⚠️ License Note**: DuckStation has a non-commercial license (CC BY-NC-ND 4.0) and is **disabled by default**
- **Alternatives**: Consider using `mednafen`, `epsxe`, or the RetroArch beetle-psx core for PS1 emulation

### Cemu
- **System**: Wii U
- **Config**: `~/.config/Cemu`
- **Note**: Requires Wii U game dumps and updates

### Ryubing
- **System**: Nintendo Switch
- **Config**: `~/.config/Ryubing`
- **Saves**: `~/.local/share/Ryubing`
- **Keys Required**: Requires prod.keys and title.keys
- **Note**: Formerly known as Ryujinx

### PPSSPP
- **System**: PlayStation Portable (PSP)
- **Config**: `~/.config/ppsspp`

## Customization

### Enable/Disable Individual Emulators

Edit `hosts/homelab/configuration.nix`:

```nix
homelab.services.gaming.emulators = {
  enable = true;
  retroarch = true;     # Set to false to disable
  dolphin = true;
  pcsx2 = true;
  rpcs3 = true;
  duckstation = false;  # Disabled by default - see license note
  cemu = true;
  ryubing = true;
  ppsspp = true;
};
```

### Disable Game Streaming

```nix
homelab.services.gaming.sunshine.enable = false;
```

### Disable All Gaming Features

```nix
homelab.services.gaming.enable = false;
```

## Performance Optimization

### GameMode

GameMode is automatically enabled when emulators are active. It optimizes system performance for gaming by:
- Adjusting CPU governor
- Setting process priorities
- Disabling screen savers

Games will automatically use GameMode when launched.

### Hardware Acceleration

32-bit graphics drivers are enabled for compatibility with older games and emulators:

```nix
hardware.graphics = {
  enable = true;
  enable32Bit = true;
};
```

## Storage Recommendations

### ROM Storage

Consider storing ROMs on the ZFS media pool for:
- Large storage capacity
- Data integrity
- Easy backups

Suggested structure:
```
/media/games/
├── roms/
│   ├── nes/
│   ├── snes/
│   ├── gba/
│   ├── ps1/
│   ├── ps2/
│   ├── gamecube/
│   ├── wii/
│   └── switch/
└── bios/
```

### Save Data

Emulator saves and configuration are automatically persisted to `/persist` via impermanence, so they survive reboots.

## Troubleshooting

### Sunshine Won't Start

1. Check the service status:
   ```bash
   systemctl status sunshine
   ```

2. View logs:
   ```bash
   journalctl -u sunshine -f
   ```

3. Ensure X11 session is running (required for capturing)

### Emulator Performance Issues

1. Enable GameMode manually:
   ```bash
   gamemoderun <emulator-command>
   ```

2. Check GPU drivers:
   ```bash
   glxinfo | grep "OpenGL renderer"
   vulkaninfo | grep "deviceName"
   ```

3. Monitor system resources:
   ```bash
   htop
   ```

### Can't Connect to Sunshine

1. Verify firewall ports are open:
   ```bash
   sudo nix-shell -p nmap --run "nmap -p 47984,47989 localhost"
   ```

2. Check if Sunshine is listening:
   ```bash
   sudo netstat -tlnp | grep sunshine
   ```

3. Try accessing via IP instead of hostname

## Security Considerations

### Sunshine Access

- Sunshine web UI is accessible on your local network
- Consider setting up authentication in Sunshine settings
- For external access, use a VPN or reverse proxy with authentication

### Firewall

- Gaming ports are only opened on the local network
- For internet access, configure port forwarding carefully
- Consider using Tailscale or WireGuard for secure remote gaming

### DuckStation License

DuckStation uses a Creative Commons Attribution-NonCommercial-NoDerivatives 4.0 International license, which:
- Prohibits commercial use
- Prohibits creating derivative works
- Is more restrictive than typical "unfree" software

If you wish to use DuckStation, you must:
1. Understand and accept the license terms
2. Enable it explicitly in your configuration:
   ```nix
   homelab.services.gaming.emulators.duckstation = true;
   ```

**Recommended alternatives for PS1 emulation:**
- **Mednafen**: Accurate, open-source, supports many systems
- **RetroArch with Beetle PSX core**: Part of the RetroArch suite (already enabled)
- **EPSXE**: Popular PS1 emulator (may need manual installation)

## PC Gaming & Compatibility

### Steam & Proton
Steam is pre-configured with:
- **Proton-GE**: Custom Proton compatibility tool (`proton-ge-bin`) pre-installed for video codec support and game patches.
- **GameScope**: Valve's micro-compositor for resolution upscaling (useful on 4K TVs).
- **Remote Play Ports**: Firewall rules for local Steam streaming.

### GOG & Epic Games (Heroic Launcher)
- **Heroic Games Launcher** (`heroic`) is installed on both `homelab` and `personal-laptop` (controlled via `homelab.services.gaming.heroic.enable`).
- **ProtonUp-Qt** (`protonup-qt`) is installed to manage GE-Proton and Wine runners with a simple GUI.
- **Steam Linux Runtime 4** (`steamrt4`) is managed declaratively by `pkgs/steamrt4.nix` and materialized for `umu-launcher` by `umu-steamrt4.service` (`~/.local/share/umu/steamrt4`).

#### Claiming & Playing Epic Games Store Free Games
1. **Sign in to Epic Games**: Open Heroic, go to **Manage Accounts** (or **Stores → Epic Games**), and sign in with your Epic account.
2. **Claim weekly / holiday free games**:
   - Inside Heroic, open **Stores → Epic Store** and claim the featured free game(s), **or**
   - Claim them in Firefox/Chrome at `https://store.epicgames.com/free-games`.
   - Claimed games appear automatically in Heroic's **Library** on both `homelab` and `personal-laptop` after refreshing.
3. **Install a Proton runner**: Open Heroic → **Wine Manager** (or use `protonup-qt`) and download the latest **GE-Proton**. Heroic automatically pairs it with the Nix-managed `steamrt4` runtime via `umu-launcher`.
4. **Game install path**:
   - On **`personal-laptop`**, set **Settings → Default Installation Path** to `/data/Games` (secondary 2TB NVMe, pre-created via `systemd.tmpfiles.rules`).
   - `~/Games`, `~/.local/share/umu`, `~/.config/heroic/tools`, and Heroic's Electron caches are excluded from Restic backups in `modules/services/restic-backup.nix`, while Heroic's lightweight settings and store metadata under `~/.config/heroic/` remain backed up.
5. **Controller handling**:
   - On `homelab` (`sunshine.enable = true`), Heroic's wrapper sets `PROTON_PREFER_SDL=1` and `SDL_JOYSTICK_HIDAPI=0` so Sunshine's virtual Xbox gamepad routes cleanly through evdev.
   - On `personal-laptop` (`sunshine.enable = false`), native HIDAPI remains enabled for directly connected USB/Bluetooth controllers.

### Performance & HUD (MangoHud + GameMode)
- **GameMode**: Automatically optimizes CPU governors and process priority during gameplay.
- **MangoHud**: Launch any game with `mangohud %command%` in Steam or toggle it in Heroic to view live FPS, frametimes, GPU temperature, and VRAM usage on your screen.

## Controllers & Input Devices

The gaming module provides out-of-the-box hardware support for:
- **Xbox Wireless Controllers**: Bluetooth pairing with full rumble and trigger feedback via the `xpadneo` kernel driver.
- **PlayStation DualSense / DualShock**: Native udev rules via `game-devices-udev-rules`.
- **Nintendo Switch Pro & Joy-Cons**: Full motion and button mapping via udev.
- **Bluetooth Stack**: Automatically enabled on boot for wireless gamepads.

## Rebuilding After Changes

After modifying the gaming configuration:

```bash
sudo nixos-rebuild switch --flake .#homelab
```

Or use the deployment script:

```bash
./deploy.sh
```

## Further Reading

- [Sunshine Documentation](https://docs.lizardbyte.dev/projects/sunshine/en/latest/)
- [Moonlight Documentation](https://github.com/moonlight-stream/moonlight-docs/wiki)
- [RetroArch Documentation](https://docs.libretro.com/)
- [Emulation Wiki](https://emulation.gametechwiki.com/)
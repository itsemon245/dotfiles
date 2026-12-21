# Dotfiles Organization Guide

This document provides a comprehensive guide to understanding and working with this dotfiles repository structure, management system, and the unified theming architecture.

## Overview

This dotfiles repository uses **GNU Stow** for symlink-based configuration management. Each top-level directory represents a stow package that gets symlinked into the user's home directory (`~`).

- **Single source of truth** - All configs in one git repository
- **Unified Theming** - Wallust & Wally drive system-wide colors (GTK, Qt, Waybar, Hyprland, etc.)
- **Modular organization** - Each application gets its own package directory
- **Cross-machine setup** - Clone and stow on any machine

## Repository Structure

### Core Files

- **`install.sh`** - Main installation script.
- **`stow.sh`** - Stows all directories not listed in `.installignore`.
- **`colors.sh`** - Defines color variables for scripts.
- **`.stow-local-ignore`** - Patterns to exclude (`.git`, `*.log`, `README.md`).
- **`.installignore`** - Directories to exclude from stowing (`user`, `system`, `.agents`).

### Theming Architecture (New)

The repository implements a **Unified Source of Truth** for theming. Colors are derived from the wallpaper and injected into all applications automatically.

#### 1. The Controller: `wally`
Located in: `tools/.local/bin/wally`
A robust CLI utility that orchestrates the entire visual stack.

*   **Capabilities:**
    *   **Wallpaper Picker:** Rofi-based GUI to select wallpapers from `~/Wallpapers`.
    *   **AI Upscaling:** Uses `realesrgan-ncnn-vulkan` (Anime model) to upscale low-res images.
    *   **Optimization:** Automatically downscales massive AI outputs to monitor resolution (e.g., 2560px) to prevent bloat.
    *   **Smart Caching:** Caches upscaled images in `~/.cache/wally`.
    *   **Theme Generation:** Triggers `wallust` to generate color schemes.
    *   **Live Reload:** Hot-reloads Waybar, Dunst, Hyprland, Kitty, and Qt apps.

*   **Usage:**
    ```bash
    wally               # Open Rofi Menu
    wally -u            # Open Menu + Upscale selected
    wally set img.jpg   # Set specific image
    wally --no-upscale  # Force original image
    ```

#### 2. The Engine: `wallust`
Located in: `wallust/` (Stow package)
Configured in: `~/.config/wallust/wallust.toml` (v3 syntax).

*   **Backend:** `wal` (Dark16 palette)
*   **Templates:**
    *   `hyprland-theme.lua` → `~/.config/hypr/lua/generated/theme.lua`
    *   `waybar-colors.css` → `~/.config/waybar/colors.css`
    *   `dunstrc` → `~/.config/dunst/dunstrc`
    *   `rofi-colors.rasi` → `~/.config/rofi/colors.rasi`
    *   `kitty-colors.conf` → `~/.config/kitty/colors.conf`
    *   `qt-colors.conf` → `~/.config/qt5ct/colors/wally.conf`
    *   `gtk.css` → `~/.config/gtk-4.0/gtk.css` & `gtk-3.0/gtk.css`

### Stow Packages (Top-Level Directories)

Each directory in the root is a stow package that gets symlinked to `~`:

#### Window Management & Desktop
- **`hyprland/`** - Hyprland window manager config.
  - `hyprland.lua` - Main Lua configuration entry point.
  - `lua/modules/` - Focused modules for bindings, rules, monitors, and startup.
    `rules.lua` ignores maximize requests from every app, so remembered states (kitty) cannot cover the tiled layout. Floating apps are data, not rules: add a class to a group in its `floating` table; the validation and rule generation live in `lua/lib/rules.lua` (see `hypr/GUIDE.md`).
  - `xdph.conf` - xdg-desktop-portal-hyprland (hyprlang, not Lua): uses `share-picker` as the picker and pre-ticks "Remember this choice". Apply with `systemctl --user restart xdg-desktop-portal-hyprland`.
  - `lua/settings.lua` - Shared configuration values; every command a binding runs lives in `commands`.
  - `lua/lib/` - Logic modules call: `bindings.lua`, `rules.lua` (floating groups), `manual.lua` (the `Super + /` keybinding manual rows), `theme.lua` (Wallust palette with a built-in fallback).
  - `tests/` - Stub-`hl` tests run with plain `lua`, e.g. `lua tests/rules_test.lua`.
  - `lua/generated/theme.lua` - **Auto-generated** Wallust theme.

- **`waybar/`** - Status bar.
  - `config.jsonc` - Bar layout. The power button opens `power-menu`; `custom/hubstaff` shows the Hubstaff timer (the tray icon itself cannot show text).
  - `style.css` - Stylesheet (Imports `colors.css`).
  - `colors.css` - **Auto-generated** color definitions.

- **`dunst/`** - Notification daemon.
  - `dunstrc` - Notification daemon config (templated via Wallust).

- **`rofi/`** - App launcher.
  - `config.rasi` - Main config.
  - `colors.rasi` - **Auto-generated** colors.

#### Application Configurations
- **`wallust/`** - Theming engine configuration.
  - `.config/wallust/wallust.toml` - Template mappings.
  - `.config/wallust/templates/` - Source templates for all apps.

- **`kitty/`** - Terminal config.
  - `kitty.conf` - Includes `colors.conf`.
  - `colors.conf` - **Auto-generated** colors.

- **`zsh/`** - Zsh shell configuration.
  - `aliases/` - Modular alias files.
  - `zsh_utils/helpers.sh` - Utility functions.
  - `.zprofile` - Login-shell PATH. SDDM starts Hyprland through `zsh --login`, so this is where `~/.local/bin` reaches Hyprland, Waybar and keybindings (and, via `systemctl --user import-environment`, user services). Keep it dependency-free.
  - `ssh-agent.sh` - Starts an agent and loads the GitHub key from `~/.ssh/keys/` (the secrets repo).

- **`nvim/`** - Neovim configuration.
- **`tmux/`** - Tmux configuration.
- **`vim/`** - Vim configuration.

#### Customization & System Configs
- **`customization/`** - General customization files.
  - `.config/gtk-3.0/` & `gtk-4.0/` - GTK settings (receiving Wallust colors).
  - `.config/qt5ct/` - Qt theming configuration.
  - `.config/nwg-look/` - GTK theme switcher.
  - `.config/xsettingsd/` - X settings daemon.
  - Root-level configs: `mimeapps.list`, `user-dirs.dirs`.

- **`others/`** - Miscellaneous configurations.
  - `.config/git/` - Git global config.
  - `.config/containers/` - Container policies.
  - `env/` - Development environment files.

- **`fonts/`** - Font configurations.

#### Development Tools
- **`tools/`** - Maintained user commands and helper libraries.
  - `.local/bin/` - Canonical command entrypoints such as `wally`, `rofi-vpn`, `rofi-cast`, `rofi-monitor`, `hypr-startup`, `php`, and `composer`.
  - `.local/bin/power-menu` - Rofi power menu (lock, suspend, hibernate, log out, reboot, shut down) using the wallust-themed `rofi/powermenu/type-4` theme; confirms the disruptive actions. Log out, reboot and shut down go through `hyprshutdown` when installed so apps close cleanly. `power-menu ACTION` skips the menu; `--dry-run` prints commands. Replaces wlogout.
  - `.local/bin/hypr-logout` - Ends the session: `uwsm stop` under UWSM, else `hyprshutdown`, else Hyprland's exit dispatcher. Bound to `Super + Shift + R`.
  - `.local/bin/barr` - Restarts the active bar (`Super + Shift + B`); `--toggle` hides/shows it. Waybar needs no compile step; ironbar still compiles its SCSS variables.
  - `.local/bin/share-picker` - Screen-share picker for xdg-desktop-portal-hyprland. Chrome and Electron (Meet, Slack) open several portal sessions per share; it runs `hyprland-share-picker` once and answers repeats within `SHARE_PICKER_REUSE_SECONDS` (default 15) with the same choice, while that monitor/window is still offered. Cancels are never reused. Never run `hyprland-share-picker` by hand to inspect it: it opens the real picker.
  - `.local/bin/hubstaff-waybar` - Waybar module for Hubstaff via `~/Hubstaff/HubstaffCLI.bin.x86_64 status`. `watch` (what Waybar runs) prints one JSON line per second while tracking: it re-reads the real time every 30s and counts seconds locally in between, so the CLI is not polled every second; nothing is printed while stopped. `toggle` stops/resumes tracking and `open` shows the main window; both make watchers resync at once via SIGUSR1, sent only to PIDs registered in `$XDG_RUNTIME_DIR/hubstaff-waybar/` (never `pkill -f`, which also matches shells). Green while tracking; hidden when Hubstaff is not running. Every 2 seconds it also adds `bg-light` or `bg-dark` from `dotfiles_tools/bar_tone.py`, which samples the real screen pixels in the bar's top margin above the timer (`TONE_SPAN`, update it if the module moves) with `grim` and checks whether the green/amber text would reach 3:1 contrast there. On light backdrops it shows translucent green/amber glass chips from `hubstaff-chip.css`; commenting out its `@import` at the top of `waybar/style.css` switches to the subtle style (`@foreground` text with a coloured outline).
  - `.local/bin/bt-autoconnect` - Reconnects trusted Bluetooth audio devices (Audio Sink profile) from the PC side every 30s: earbuds choose where to connect and BlueZ only retries after a drop. After a device disconnects it waits 10 min before trying again, so a manual disconnect is not undone. `--once --dry-run` shows what it would do. Started by `hypr-startup`.
  - `.local/bin/hypr-startup` - Login autostart. Starts Waybar, trays, Bluetooth auto-connect, Slack, Discord, LocalSend, OpenWhispr and Hubstaff, and parks Discord, LocalSend and Hubstaff windows on `special:magic` (Hubstaff has no start-minimized flag). `--dry-run` prints actions.
  - `.local/bin/env-replace` - Find or replace one variable across every project's `.env*` files under `~/Work`, plus worktrees of those repos wherever they live. Previews by default; `--apply` writes and backs up to `~/.local/state/dotfiles/backups/env-replace/<timestamp>/`. `--file .env` limits which files are touched. Never touches template files or any file git does not ignore (tracked or unignored files could be committed); skips `.env.testing` and `.env.localtest` unless `--file` names them.
  - `.local/bin/warpgate-ssh` - Generates SSH aliases for Warpgate targets. Reads `~/.ssh/warpgate/hosts.toml` (kept in the private secrets repo, never in dotfiles) and writes `~/.ssh/warpgate/hosts.conf`, which `~/.ssh/config` includes. `--list` previews aliases, `--check` reports drift, `add` reads pasted `ssh 'user:target@gate'` lines. `passwd --user NAME` sets that user's password on servers picked by alias/target globs, `--project`, `--env` or `--all` (none by default; `--except`/`-x` leaves out a project key or server names/globs, e.g. ones already done, and a value that matches nothing is an error; module `warpgate_passwd.py`): it reads passwords from the terminal only and sends them on ssh's stdin, never as arguments. `--user` is required and names the account to change; you always log in as yourself. Before any password prompt or server contact it prints, in yellow, what it is about to do and asks `Go ahead? [y/N]`, so even servers with passwordless sudo need a yes. Your current sudo password is asked once, on the first server that needs it, and reused; you are asked again only where none you gave works (Enter skips that server), and the password that last worked in the same project is tried first. A typed password that fails on its server and never worked anywhere is dropped, so a typo is not tried on other servers. At most `--max-failures` (default 2) wrong ones per server. It refuses root, system (uid < 1000) and locked accounts, checks every server first (`--check` stops there) and asks you to type the user name back before `chpasswd` runs. For your own user it then tries sudo with the new password and puts the old hash back if sudo refuses it. It stops at the first failed change unless `--keep-going`. Without a terminal, sudo keeps its login per parent process, so the remote script never calls sudo inside `$(...)`; the tests' fake sudo enforces this. Tests use made-up names only, since this repo is public.
  - `.local/bin/agecrypt` - Encrypts/decrypts files with `age`. Encrypting needs only the public recipient (`-r`, `-R`, `$AGECRYPT_RECIPIENTS`, or the nearest `.age-recipients` file above the output); decrypting uses `~/.config/age/identity.txt` or asks once per run for a pasted identity, piped to age and never written to disk. Never overwrites outputs without `--force`; `keygen` never replaces an identity.
  - `.local/bin/sshkey` - Generates SSH key pairs (ed25519 by default) in `~/.ssh/keys/`. When a `.age-recipients` file sits above the key (the secrets repo behind `~/.ssh`), it also writes `NAME.age` beside the private key. In the secrets repo, private keys are git-ignored while `*.age` and `*.pub` are committed; `agecrypt decrypt '~/secrets/**/*.age'` restores them all with one paste.
  - `.local/lib/dotfiles/shell/` - Startup-safe shell helpers for `.zshrc`, `exports.sh`, aliases, and sourced files.
  - `.local/lib/dotfiles_py/dotfiles_tools/` - Python modules for maintained tools. The removed `tools/.local/lib/dotfiles/tool/` Bash helper layer should not be reintroduced.
- **`pocman/`** - Custom package manager.
  - `bin/pocman` - Package manager executable.
  - `.config/pocman/` - Package lists.
- **`composer/`** - Composer config.
- **`obsidian/`** - Obsidian vault configs.

#### System Configuration (not stowed)
- **`system/`** - Root-owned settings, listed in `.installignore` so Stow skips it.
  - `install-system-config` - Previews by default; `sudo … --apply` backs up and writes: `PACCACHE_ARGS='-k1'` (`/etc/conf.d/pacman-contrib`), a 1G coredump cap (`etc/systemd/coredump.conf.d/size.conf`), and Docker build-cache GC (3GB) plus 3 x 10M container logs merged into `/etc/docker/daemon.json`. `--root` under `/tmp` is for testing. `sysclean report` shows whether these are applied.

#### Platform-Specific
- **`mac-wm/`** - macOS window manager configs.
- **`mac_setup.sh`** & **`mac_install_packages.sh`** - macOS setup.

## How Stow Works

### Stow Package Structure

A stow package directory mirrors the target filesystem structure. For example:

```
zsh/
├── .zshrc
├── .zshenv
└── .config/
    └── zsh/
        └── custom.conf
```

When stowed, these files are symlinked to:
```
~/.zshrc -> ~/dotfiles/zsh/.zshrc
~/.zshenv -> ~/dotfiles/zsh/.zshenv
~/.config/zsh/custom.conf -> ~/dotfiles/zsh/.config/zsh/custom.conf
```

## Package Management (Pocman)

The repository uses `pocman` (`pocman/bin/pocman`) to manage system packages via TOML lists (`pocman/.config/pocman/arch.toml`).

*   `[cli:pacman]` - Core tools (git, stow, neovim).
*   `[desktop:pacman]` - GUI apps (hyprland, waybar, kitty).
*   `[desktop:yay]` - AUR packages (realesrgan-ncnn-vulkan-bin, wallust, awww).

## Integration Workflows

### The "Unified Theme" Pipeline
When a user changes a wallpaper via `wally`:
1. **Selection:** Image selected via Rofi.
2. **Processing:** Image is upscaled (if needed) -> Resized -> Cached.
3. **Generation:** `wallust run <image>` parses colors and fills templates in `~/.config/wallust/templates/`.
4. **Distribution:** Wallust writes config files to target directories (Hyprland, Waybar, etc.).
5. **Reloading:** `wally` sends signals:
   - `hyprctl reload` (Hyprland colors)
   - `SIGUSR2` (Waybar CSS)
   - `killall dunst` (Notifications)
   - `SIGUSR1` (Kitty colors)
   - `SIGUSR1` (Qt5ct)

### Adding a New Themed App
To add a new application to the unified theme system:
1. Create a template file in `wallust/.config/wallust/templates/` (e.g., `myapp.template`).
2. Use placeholders like `{{background}}`, `{{color4}}`.
3. Register the template in `wallust/.config/wallust/wallust.toml`:
   ```toml
   myapp = { template = "myapp.template", target = "~/.config/myapp/config" }
   ```
4. Configure the app to read that target file.

## Key Workflows

### Initial Setup
```bash
# One-liner installation
sh <(curl -sL https://itsemon245.github.io/dotfiles/install.sh)
```

### Changing Wallpapers & Themes
```bash
# Open the graphical picker
wally

# Force an upscale on a specific image
wally set ~/Wallpapers/anime.jpg -u
```

### Adding New Configurations
1. Create directory: `mkdir -p ~/dotfiles/myapp/.config/myapp`
2. Add config file: `touch ~/dotfiles/myapp/.config/myapp/config.json`
3. Stow it: `stow myapp`

### Updating Configurations
Edit files directly in `~/dotfiles/<package>/`. Changes are reflected immediately due to symlinks.

## Troubleshooting

### Colors not updating?
1. Check `~/.config/wallust/wallust.toml` paths.
2. Run `wallust run <image>` manually to check for template errors.
3. Ensure apps are importing the generated files (e.g., `@import "colors.css"` in Waybar).

### Wally upscaling failed?
1. Ensure `realesrgan-ncnn-vulkan-bin` is installed.
2. Check `~/.cache/wally` permissions.
3. Verify GPU drivers (Vulkan) are active.

### Symlink Conflicts
```bash
# Backup and remove existing file
mv ~/.config/app ~/.config/app.backup
cd ~/dotfiles
stow app
```

# MyWhooshExporter

A Python CLI tool to fetch cycling activities from **MyWhoosh** (or load local `.fit` files), patch the `.fit` device metadata so **Garmin Connect** calculates Training Load / Training Effect, and upload them to your Garmin Connect account.

## Features

- **Both workflows supported:**
  - **Direct sync (`sync` / `list`):** Authenticate with your MyWhoosh account, list recent rides, download `.fit` files, patch, and upload to Garmin Connect.
  - **Local `.fit` import (`import` / `patch`):** Import `.fit` files downloaded manually from [MyWhoosh Activities](https://event.mywhoosh.com/user/activities).
- **Garmin Training Load & Effect support:**
  - Rewrites `FileIdMessage` and `DeviceInfoMessage` (`device_index=0`) to Garmin (`manufacturer=1`) with a selectable Garmin cycling device profile (default: `edge_840`).
  - Strips bogus/constant MyWhoosh `temperature` values from record messages (opt-out with `--keep-temperature`).
  - Backfills missing or zero `Session` / `Lap` average and max power, heart rate, and cadence from record samples (opt-out with `--no-fill-stats`).
  - Pass `--no-patch` if you want to upload the unmodified `.fit` file.
- **Session & duplicate protection:**
  - Uses `garminconnect` (>= 0.3.22, `curl_cffi`-backed) with cached OAuth tokens (`~/.config/mywhoosh-exporter/garmin_tokens`) and MFA prompt support.
  - Tracks uploaded activity IDs and file SHA-256 hashes locally (`~/.config/mywhoosh-exporter/uploaded.json`) to skip accidental duplicates unless `--force` is passed.

## Setup

```bash
python3 -m venv --system-site-packages .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

Optional: copy `.env.example` to `.env` and fill in your credentials (or enter them interactively during `auth`).

## Usage

### 1. Authenticate (one-time token caching)

```bash
mywhoosh-exporter auth garmin
mywhoosh-exporter auth mywhoosh
```

### 2. Import a local `.fit` file

```bash
# Dry run (patches and shows summary without uploading)
mywhoosh-exporter import ~/Downloads/mywhoosh_ride.fit --dry-run

# Patch and upload to Garmin Connect
mywhoosh-exporter import ~/Downloads/mywhoosh_ride.fit

# Upload raw file without device spoofing
mywhoosh-exporter import ~/Downloads/mywhoosh_ride.fit --no-patch

# Patch locally only (writes <name>-garmin.fit)
mywhoosh-exporter patch ~/Downloads/mywhoosh_ride.fit -o ride-fixed.fit --device edge_1040
```

### 3. Sync directly from your MyWhoosh account

```bash
# List recent MyWhoosh activities
mywhoosh-exporter list

# Sync the latest unsynced activity
mywhoosh-exporter sync

# Interactively pick activities from the table
mywhoosh-exporter sync --interactive

# Sync all recent unsynced activities
mywhoosh-exporter sync --all-recent
```

### 4. Auto-sync whenever you close MyWhoosh (macOS)

Install the background `launchd` LaunchAgent so `mywhoosh-exporter` monitors `MyWhoosh Indoor Cycling App` and automatically syncs any ride finished shortly before quitting (default: within 60 minutes):

```bash
# Install and start the background watcher at login
mywhoosh-exporter daemon install

# Check watcher status and log path
mywhoosh-exporter daemon status

# Stop and remove the background watcher
mywhoosh-exporter daemon uninstall

# Or run the watcher in the foreground for testing
mywhoosh-exporter watch
```

### 5. Check status

```bash
mywhoosh-exporter status
```

## Notes

- MyWhoosh does not provide an official public developer API for activity exports; if MyWhoosh changes its private web API endpoints, you can always download the `.fit` file from `https://event.mywhoosh.com/user/activities` and run `mywhoosh-exporter import <file.fit>`.
- Supported `--device` profiles: `edge_840` (default), `edge_540`, `edge_1040`, `edge_1050`, `edge_830`, `edge_530`, `fr965`, `fr955`.

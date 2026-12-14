# Meterleaf

A GTK 4 system monitor for Linux. Watch CPU, memory, storage and network activity, find a busy process, or trace a resource spike in the session log.

![Meterleaf overview with example readings](docs/dashboard.png)

## Explore the monitor

- **Overview** updates once a second. Switch the CPU chart between 60, 300 and 900 samples. The average and peak follow the selected range. Pause freezes the readings, so a range spans more wall time if you pause or sampling stalls.
- **GPU** rows show utilization and temperature for each detected adapter. The status bar shows the primary GPU (boot adapter first) and the menu lists up to two GPUs. NVIDIA readings use `nvidia-smi` from the installed driver. Radeon readings use Linux sysfs. A dash indicates an unavailable reading. The JSON `gpus` array includes `name`, `usage_percent` and `temp_c` for each adapter.
- **Processes** shows visible processes while the tab is open. Search by name or PID and sort by memory, CPU, name or PID. Memory is resident set size, which can include shared pages. CPU is relative to one logical core, so multithreaded processes can exceed 100%. A dash means the first interval is still being measured.
- **Logs → Meterleaf** records a summary every ten complete samples, plus pauses, resumes, sampling failures, resource warnings and recoveries. Search by text, filter by severity and use **Export CSV** to save all matching entries across pages.
- **Logs → System journal** starts a local `journalctl` reader for the current boot. It requests the latest 80 accessible warnings and errors and follows new ones. Availability depends on systemd and your existing permissions. The reader runs until you close Meterleaf. Journal entries are excluded from CSV exports.

[Preview the process monitor](docs/processes.png)

![Searchable activity log with example readings](docs/logs.png)

### Resource alerts

| Resource | Warn at or above | Clear at or below |
| --- | ---: | ---: |
| CPU | 85% | 75% |
| Memory | 85% | 75% |
| Storage | 90% | 80% |
| Swap | 80% | 70% |

Each resource produces one warning until usage falls to the recovery threshold. Meterleaf keeps up to 1,000 entries per log in memory and discards them on exit. Only an explicit CSV export saves session events. Review exports before sharing as sampling errors may include local paths. The app sends no telemetry. All screenshots use sample data.

## Run on Ubuntu or Debian

Use Python 3.9 or newer. Install any missing GTK dependencies with the system package manager.

```sh
sudo apt install python3-gi python3-gi-cairo gir1.2-gtk-4.0
/usr/bin/python3 meterleaf.py
```

To add Meterleaf to your application menu, run `./install.sh` as your regular user. Run it again after pulling updates. The launcher is at `~/.local/bin/meterleaf`. Remove the installed copy with `./uninstall.sh`.

## Status bar

On Ubuntu with AppIndicators enabled, run `meterleaf --tray` to start with the window hidden. The leaf shows RAM usage, CPU temperature and the primary GPU’s load and temperature when available. The dashboard and menu show the temperature to one decimal place. Meterleaf reads Linux CPU sensors, including AMD Tctl and Intel package readings. If no supported sensor is readable, the temperature disappears and the JSON field `cpu_temp_c` is null. Click it for CPU usage, available memory and storage, network speeds, and controls to show or hide the dashboard, pause sampling or quit. Middle-click toggles the dashboard directly.

Closing the dashboard keeps monitoring active when the indicator is registered. Choose **Quit Meterleaf** or press **Ctrl+Q** in the dashboard to exit. If no tray host registers within about 12 seconds, the dashboard opens instead. A custom `--path` other than `/` opens a separate window without a tray icon.

Use `./install.sh --autostart` to start in the status bar at login. To disable automatic startup, remove the Meterleaf entry in Startup Applications. Uninstalling also removes that entry.

## Other filesystems and scripts

```sh
# Inspect the filesystem that holds your home directory
./meterleaf.py --path "$HOME"

# Print one JSON snapshot without GTK or a display
python3 meterleaf.py --json
```

The JSON command samples over half a second. Sizes are in bytes, rates in bytes per second, uptime in seconds and CPU usage in percent.

- **Memory** uses total minus available RAM, including the kernel's estimate of reclaimable memory in the available figure.
- **Storage** defaults to the root filesystem. Reserved blocks can make used and available space add up to less than the total.
- **Network** sums Linux interface counters except loopback. Interfaces can reset or disappear, and virtual adapters can count the same traffic twice. Each graph scales to its own recent peak. These totals cannot determine your remaining ISP data allowance.

## Development

Run `python3 -m unittest discover -s tests -v` on Linux. The JSON command uses only the standard library. Indicator tests skip when PyGObject is unavailable. The desktop UI also requires GTK 4, PyGObject and Cairo.

Released under the [MIT license](LICENSE).

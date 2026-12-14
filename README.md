# Meterleaf

A small GTK 4 system monitor for Linux. Check how much RAM and storage you have left, track current, average and peak CPU usage over the last 60 samples, and follow download and upload speeds on separate graphs. The window refreshes every second. Pause it to read a snapshot.

![Meterleaf dashboard with example readings](docs/dashboard.png)

The screenshot uses sample data. The app reads local kernel counters and keeps the graph in memory. It sends no telemetry and runs no background service.

## Run on Ubuntu or Debian

Use Python 3.9 or newer. Install any missing GTK dependencies with the system package manager.

```sh
sudo apt install python3-gi python3-gi-cairo gir1.2-gtk-4.0
/usr/bin/python3 meterleaf.py
```

To add Meterleaf to your application menu, run `./install.sh` as your regular user. Run it again after pulling updates. The launcher is at `~/.local/bin/meterleaf`. Remove the installed copy with `./uninstall.sh`.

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

Run `python3 -m unittest discover -s tests -v` on Linux. The tests and the JSON command use only the standard library. The desktop UI also requires GTK 4, PyGObject and Cairo.

Released under the [MIT license](LICENSE).

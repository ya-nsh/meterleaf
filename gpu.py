"""Read GPU activity and temperature without requiring Python driver packages."""
import csv
from pathlib import Path
import shutil
import subprocess


def _read(path):
    try:
        return path.read_text().strip()
    except (OSError, UnicodeError):
        return ''


def _number(value, low=0, high=100):
    try:
        number = float(value)
    except ValueError:
        return None
    return number if low <= number <= high else None


def _nvidia():
    tool = shutil.which('nvidia-smi')
    if not tool:
        return {}
    try:
        result = subprocess.run(
            [tool, '--query-gpu=pci.bus_id,name,utilization.gpu,temperature.gpu',
             '--format=csv,noheader,nounits'], capture_output=True, text=True,
            errors='replace', timeout=2, check=True)
    except (OSError, subprocess.SubprocessError):
        return {}
    cards = {}
    for row in csv.reader(result.stdout.splitlines(), skipinitialspace=True):
        if len(row) != 4:
            continue
        address, name, usage, temp = row
        # NVIDIA prints an eight-digit PCI domain, sysfs uses four digits.
        cards[address.lower()[-12:]] = dict(name=name, usage_percent=_number(usage),
                                             temp_c=_number(temp, -50, 150))
    return cards


def gpu_snapshot(root='/sys/class/drm'):
    """Return the boot GPU first, keeping unavailable metrics distinct from zero."""
    nvidia = _nvidia()
    cards = []
    for card in sorted(Path(root).glob('card[0-9]*')):
        if not card.name[4:].isdigit():
            continue
        device = card / 'device'
        vendor = _read(device / 'vendor')
        if vendor == '0x10de':
            data = nvidia.pop(device.resolve().name, None)
            if data is None:
                data = dict(name='NVIDIA GPU', usage_percent=None, temp_c=None)
        else:
            busy = _number(_read(device / 'gpu_busy_percent'))
            temp = None
            for sensor in sorted(device.glob('hwmon/hwmon*/temp1_input')):
                raw = _number(_read(sensor), -50000, 150000)
                if raw is not None:
                    temp = raw / 1000
                    break
            if temp is None and busy is None:
                continue
            name = _read(device / 'product_name') or {
                '0x1002': 'AMD Radeon', '0x8086': 'Intel Graphics'
            }.get(vendor, card.name)
            data = dict(name=name, usage_percent=busy, temp_c=temp)
        cards.append((_read(device / 'boot_vga') == '1', data))
    cards.sort(key=lambda pair: not pair[0])
    return [data for _, data in cards] + list(nvidia.values())


def readings(gpu):
    usage, temp = gpu['usage_percent'], gpu['temp_c']
    return ('—' if usage is None else f'{usage:.0f}%',
            '—' if temp is None else f'{temp:.0f}°C')

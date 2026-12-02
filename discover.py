"""Inventory the current machine. No network requests. Python 3.10+."""
import json
import platform
import shlex
import shutil
import subprocess
from pathlib import Path


def output(program, *arguments):
    executable = shutil.which(program)
    if not executable:
        return ""
    try:
        result = subprocess.run([executable, *arguments], stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, errors="replace", timeout=12)
        return result.stdout.strip() if result.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def nvidia():
    rows = []
    for line in output("nvidia-smi", "--query-gpu=name,memory.total,memory.free",
                       "--format=csv,noheader,nounits").splitlines():
        fields = line.rsplit(",", 2)
        if len(fields) == 3:
            name, total, free = (x.strip() for x in fields)
            rows.append({"name": name, "vram_mib": int(total) if total.isdecimal() else None,
                         "free_mib": int(free) if free.isdecimal() else None})
    return rows


def inventory():
    system = platform.system()
    devices = nvidia()
    known_nvidia = bool(devices)
    memory = None
    names = []
    if system == "Windows":
        def cim(query):
            return output("powershell", "-NoProfile", "-NonInteractive", "-Command", query)
        value = cim("(Get-CimInstance Win32_ComputerSystem).TotalPhysicalMemory")
        memory = int(value) if value.isdecimal() else None
        names = cim("(Get-CimInstance Win32_VideoController).Name").splitlines()
    elif system == "Darwin":
        value = output("sysctl", "-n", "hw.memsize")
        memory = int(value) if value.isdecimal() else None
        report = json.loads(output("system_profiler", "SPDisplaysDataType", "-json") or "{}")
        names = [c.get("sppci_model") or c.get("_name") for c in report.get("SPDisplaysDataType", [])]
    elif system == "Linux":
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemTotal:"):
                memory = int(line.split()[1]) * 1024
        for line in output("lspci", "-mm").splitlines():
            fields = shlex.split(line)
            if len(fields) >= 4 and fields[1] in ("VGA compatible controller", "Display controller", "3D controller"):
                names.append(" ".join(fields[2:4]))
    for name in filter(None, names):
        if not (known_nvidia and "nvidia" in name.lower()):
            devices.append({"name": name, "vram_mib": None, "free_mib": None})
    return {"os": system, "arch": platform.machine(), "ram_bytes": memory, "gpus": devices}


if __name__ == "__main__":
    print(json.dumps(inventory(), indent=2))

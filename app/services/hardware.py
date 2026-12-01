"""Read-only Windows system inventory for first run and Model Advisor."""

import ctypes as ct
import ipaddress
import os
import platform
import shutil
import socket
import subprocess
import sys
import uuid
from pathlib import Path

from app.external_process import external_dll_search, external_environment


GPU_VENDORS = {0x10DE: "NVIDIA", 0x1002: "AMD", 0x8086: "Intel"}
WINDOWS_EDITIONS = {
    "Core": "Home", "CoreSingleLanguage": "Home Single Language", "CoreN": "Home N",
    "Professional": "Pro", "ProfessionalN": "Pro N", "ProfessionalEducation": "Pro Education",
    "ProfessionalWorkstation": "Pro for Workstations", "Enterprise": "Enterprise", "Education": "Education",
}


def powershell(script, *, extra_environment=None, timeout=15):
    executable = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    environment = external_environment()
    environment.update(extra_environment or {})
    with external_dll_search():
        # Hand off the handle before waiting, so the frozen DLL search lock is
        # restored for the rest of the application during longer operations.
        process = subprocess.Popen(
            [str(executable), "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", script],
            env=environment, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    with process:
        try:
            output, _ = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()
            raise
    if process.returncode:
        raise OSError("Windows inventory or verification command failed.")
    return output.decode("utf-8-sig")


class MemoryStatus(ct.Structure):
    _fields_ = [("length", ct.c_uint32), ("load", ct.c_uint32)] + [
        (field, ct.c_uint64) for field in (
            "total", "available", "total_page", "available_page",
            "total_virtual", "available_virtual", "available_extended",
        )
    ]


class AdapterDescription(ct.Structure):
    _fields_ = [
        ("description", ct.c_wchar * 128), ("vendor", ct.c_uint32),
        ("device", ct.c_uint32), ("subsystem", ct.c_uint32), ("revision", ct.c_uint32),
        ("dedicated_video", ct.c_size_t), ("dedicated_system", ct.c_size_t),
        ("shared_system", ct.c_size_t), ("luid", ct.c_uint32 * 2), ("flags", ct.c_uint32),
    ]


class ArchitectureInfo(ct.Structure):
    _fields_ = [(name, ct.c_uint32) for name in ("node", "tile_based", "uma", "coherent_uma")]


class NvidiaMemory(ct.Structure):
    _fields_ = [(name, ct.c_uint64) for name in ("total", "free", "used")]


def nvidia_memory():
    """Read NVIDIA device memory through the installed driver's NVML library."""
    try:
        system = Path(os.environ.get("SystemRoot", r"C:\Windows"))
        nvml = ct.WinDLL(str(system / "System32" / "nvml.dll"))
        if nvml.nvmlInit_v2() != 0:
            return {}
        try:
            count = ct.c_uint()
            if nvml.nvmlDeviceGetCount_v2(ct.byref(count)) != 0:
                return {}
            values = {}
            for index in range(min(count.value, 64)):
                handle = ct.c_void_p()
                if nvml.nvmlDeviceGetHandleByIndex_v2(index, ct.byref(handle)) != 0:
                    continue
                name, memory = ct.create_string_buffer(128), NvidiaMemory()
                if nvml.nvmlDeviceGetName(handle, name, len(name)) == 0 and nvml.nvmlDeviceGetMemoryInfo(handle, ct.byref(memory)) == 0:
                    label = name.value.decode("utf-8", "replace").lower().strip()
                    values[label] = (memory.total, memory.free) if label not in values else None
            return values
        finally:
            nvml.nvmlShutdown()
    except (OSError, AttributeError):
        return {}


def attach_available_vram(adapters, measured):
    for adapter in adapters:
        entry = measured.get(adapter["name"].lower().strip())
        if adapter["vendor"] == "NVIDIA" and adapter["kind"] == "discrete" and entry:
            adapter["vendor_total_vram_bytes"], adapter["available_vram_bytes"] = entry


def com_method(pointer, index, result, *types):
    table = ct.cast(pointer, ct.POINTER(ct.POINTER(ct.c_void_p))).contents
    return ct.WINFUNCTYPE(result, ct.c_void_p, *types)(table[index])


def release(pointer):
    com_method(pointer, 2, ct.c_uint32)(pointer)


def adapter_architecture(adapter):
    """Use D3D12 UMA information to distinguish shared-memory architectures."""
    try:
        create_device = ct.WinDLL("d3d12.dll").D3D12CreateDevice
    except (OSError, AttributeError):
        return None, None
    create_device.argtypes = [ct.c_void_p, ct.c_uint32, ct.c_void_p, ct.POINTER(ct.c_void_p)]
    create_device.restype = ct.c_int32
    iid = ct.create_string_buffer(uuid.UUID("189819f1-1db6-4b57-be54-1821339b85f7").bytes_le)
    device = ct.c_void_p()
    if create_device(adapter, 0xB000, iid, ct.byref(device)) < 0:
        return None, False
    try:
        architecture = ArchitectureInfo()
        check = com_method(device, 13, ct.c_int32, ct.c_uint32, ct.c_void_p, ct.c_uint32)
        if check(device, 1, ct.byref(architecture), ct.sizeof(architecture)) < 0:
            return None, True
        return ("integrated" if architecture.uma else "discrete"), True
    finally:
        release(device)


def windows_adapters():
    create_factory = ct.WinDLL("dxgi.dll").CreateDXGIFactory1
    create_factory.argtypes = [ct.c_void_p, ct.POINTER(ct.c_void_p)]
    create_factory.restype = ct.c_int32
    iid = ct.create_string_buffer(uuid.UUID("770aae78-f26f-4dba-a829-253c83d1b387").bytes_le)
    factory = ct.c_void_p()
    if create_factory(iid, ct.byref(factory)) < 0:
        return None
    adapters = []
    try:
        enumerate_adapter = com_method(factory, 12, ct.c_int32, ct.c_uint32, ct.POINTER(ct.c_void_p))
        for index in range(64):
            adapter = ct.c_void_p()
            result = enumerate_adapter(factory, index, ct.byref(adapter))
            if result == -2005270526:  # DXGI_ERROR_NOT_FOUND
                return adapters
            if result < 0:
                return None
            try:
                description = AdapterDescription()
                describe = com_method(adapter, 10, ct.c_int32, ct.POINTER(AdapterDescription))
                if describe(adapter, ct.byref(description)) < 0 or description.flags & 2:
                    continue
                kind, direct3d12 = adapter_architecture(adapter)
                adapters.append({
                    "name": description.description, "vendor": GPU_VENDORS.get(description.vendor),
                    "kind": kind,
                    # Drivers also report reserved video memory for UMA. Never
                    # treat it as dedicated accelerator capacity.
                    "dedicated_bytes": description.dedicated_video if kind == "discrete" else None,
                    "shared_limit_bytes": description.shared_system or None,
                    "direct3d12": direct3d12,
                    "ollama_acceleration": "unverified",
                })
            finally:
                release(adapter)
    finally:
        release(factory)
    return adapters


def memory_info():
    status = MemoryStatus()
    status.length = ct.sizeof(status)
    if not ct.windll.kernel32.GlobalMemoryStatusEx(ct.byref(status)):
        return {"installed_bytes": None, "available_bytes": None}
    installed_kib = ct.c_uint64()
    get_installed = ct.windll.kernel32.GetPhysicallyInstalledSystemMemory
    installed = installed_kib.value * 1024 if get_installed(ct.byref(installed_kib)) else None
    return {"installed_bytes": installed, "available_bytes": status.available}


def registry_text(location, name):
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, location) as key:
            value, _ = winreg.QueryValueEx(key, name)
            return value.strip() if isinstance(value, str) else None
    except OSError:
        return None


def physical_core_count():
    # SYSTEM_LOGICAL_PROCESSOR_INFORMATION_EX records start with a
    # relationship and record size. Each RelationProcessorCore is one core,
    # including systems with multiple Windows processor groups.
    query = ct.windll.kernel32.GetLogicalProcessorInformationEx
    size = ct.c_uint32()
    query(0, None, ct.byref(size))
    if not size.value or size.value > 1024**2:
        return None
    data = ct.create_string_buffer(size.value)
    if not query(0, data, ct.byref(size)):
        return None
    count, offset = 0, 0
    while offset + 8 <= size.value:
        relationship = ct.c_uint32.from_buffer(data, offset).value
        length = ct.c_uint32.from_buffer(data, offset + 4).value
        if relationship != 0 or length < 8 or offset + length > size.value:
            return None
        count += 1
        offset += length
    return count if offset == size.value else None


def windows_volumes():
    kernel = ct.windll.kernel32
    drives = kernel.GetLogicalDrives()
    volumes = []
    for index in range(26):
        if not drives & (1 << index):
            continue
        root = chr(65 + index) + ":\\"
        drive_type = kernel.GetDriveTypeW(root)
        if drive_type not in {2, 3}:
            continue
        try:
            usage = shutil.disk_usage(root)
            capacity, free = usage.total, usage.free
        except OSError:
            capacity, free = None, None
        volumes.append({"root": root, "capacity_bytes": capacity, "free_bytes": free,
                        "removable": drive_type == 2})
    return volumes


def native_architecture():
    if os.name != "nt":
        return platform.machine()
    kernel = ct.windll.kernel32
    query = kernel.IsWow64Process2
    query.argtypes = [ct.c_void_p, ct.POINTER(ct.c_uint16), ct.POINTER(ct.c_uint16)]
    kernel.GetCurrentProcess.restype = ct.c_void_p
    process, native = ct.c_uint16(), ct.c_uint16()
    if query(kernel.GetCurrentProcess(), ct.byref(process), ct.byref(native)):
        return {0x8664: "AMD64", 0xAA64: "ARM64", 0x014C: "x86"}.get(native.value)
    return None


class TCP4(ct.Structure):
    _fields_ = [(field, ct.c_uint32) for field in ("state", "local", "port", "remote", "remote_port", "pid")]


class TCP6(ct.Structure):
    _fields_ = [("local", ct.c_ubyte * 16), ("scope", ct.c_uint32), ("port", ct.c_uint32),
                ("remote", ct.c_ubyte * 16), ("remote_scope", ct.c_uint32), ("remote_port", ct.c_uint32),
                ("state", ct.c_uint32), ("pid", ct.c_uint32)]


def tcp_listeners():
    if os.name != "nt":
        return None
    api = ct.WinDLL("iphlpapi.dll").GetExtendedTcpTable
    api.argtypes = [ct.c_void_p, ct.POINTER(ct.c_uint32), ct.c_int, ct.c_uint32, ct.c_int, ct.c_uint32]
    api.restype = ct.c_uint32
    listeners = []
    for family, row_type in ((socket.AF_INET, TCP4), (socket.AF_INET6, TCP6)):
        size = ct.c_uint32()
        for _ in range(3):
            if api(None, ct.byref(size), 0, family, 3, 0) != 122 or not 4 <= size.value <= 16 * 1024**2:
                return None
            data = ct.create_string_buffer(size.value)
            result = api(data, ct.byref(size), 0, family, 3, 0)
            if result == 0:
                break
            if result != 122:
                return None
        else:
            return None
        count = ct.c_uint32.from_buffer(data).value
        if 4 + count * ct.sizeof(row_type) > ct.sizeof(data):
            return None
        for row in (row_type * count).from_buffer(data, 4):
            raw_address = row.local.to_bytes(4, sys.byteorder) if family == socket.AF_INET else bytes(row.local)
            listeners.append((ipaddress.ip_address(raw_address), socket.ntohs(row.port & 0xffff), row.pid))
    return listeners


def listener_exposure(rows, host, port):
    if rows is None or not host or not port:
        return None
    target = ipaddress.ip_address(host)
    matching = [(address, pid) for address, number, pid in rows if number == port]
    candidates = {pid for address, pid in matching if address == target}
    if not candidates:
        candidates = {pid for address, pid in matching if address.is_unspecified and address.version == target.version}
    if not candidates and target.version == 4:
        candidates = {pid for address, pid in matching if address.is_unspecified and address.version == 6}
    if len(candidates) != 1:
        return None
    return any(pid in candidates and not (getattr(address, "ipv4_mapped", None) or address).is_loopback
               for address, pid in matching)


def non_loopback_listener(host, port):
    try:
        return listener_exposure(tcp_listeners(), host, port)
    except (OSError, ValueError, AttributeError):
        return None


def inventory():
    data = {
        "schema": 1,
        "windows": {"edition": None, "version": None, "build": None, "architecture": native_architecture()},
        "cpu": {
            "manufacturer": None, "model": None, "physical_cores": None,
            "logical_cores": os.cpu_count(),
        },
        "memory": {"installed_bytes": None, "available_bytes": None},
        "gpus": None,
        "volumes": [],
    }
    if os.name != "nt":
        return data
    reported = sys.getwindowsversion()
    version_key = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion"
    cpu_key = r"HARDWARE\DESCRIPTION\System\CentralProcessor\0"
    current_build = registry_text(version_key, "CurrentBuildNumber")
    edition = registry_text(version_key, "EditionID")
    data["windows"].update(
        edition=edition, edition_name=WINDOWS_EDITIONS.get(edition, edition), version=f"{reported.major}.{reported.minor}",
        build=int(current_build) if current_build and current_build.isascii() and current_build.isdecimal() else reported.build,
        release=registry_text(version_key, "DisplayVersion"),
    )
    data["cpu"].update(
        manufacturer=registry_text(cpu_key, "VendorIdentifier"),
        model=registry_text(cpu_key, "ProcessorNameString"), physical_cores=physical_core_count(),
    )
    data["memory"] = memory_info()
    data["volumes"] = windows_volumes()
    try:
        with external_dll_search():
            data["gpus"] = windows_adapters()
            if any(gpu["vendor"] == "NVIDIA" for gpu in data["gpus"] or []):
                attach_available_vram(data["gpus"], nvidia_memory())
    except (AttributeError, OSError):
        pass
    return data

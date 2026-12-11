#!/usr/bin/env python3
"""
Agent PC Siswa (mode kirim)
---------------------------
Mencari server guru otomatis di jaringan lokal (UDP broadcast), lalu
mengirim data CPU/RAM/disk/jaringan tiap 2 detik. Tidak membuka port masuk,
jadi tidak perlu mengatur firewall di PC siswa.

Instalasi:   pip install psutil
Menjalankan: python agent_siswa.py
Opsional:    python agent_siswa.py 192.168.1.10   (isi IP guru manual)
             atau buat server.txt di folder yang sama berisi IP guru.
"""
import base64, contextlib, getpass, ipaddress, json, math, os, platform, queue, re, shutil, socket, subprocess, sys, threading, time, uuid
import urllib.parse, urllib.request
import psutil

HTTP_PORT = 8000
UDP_PORT = 8766
INTERVAL = 2

_net = {"up": 0.0, "down": 0.0}


def _net_worker():
    last, last_t = psutil.net_io_counters(), time.time()
    while True:
        time.sleep(1)
        now, now_t = psutil.net_io_counters(), time.time()
        dt = max(now_t - last_t, 0.001)
        _net["up"] = (now.bytes_sent - last.bytes_sent) / dt
        _net["down"] = (now.bytes_recv - last.bytes_recv) / dt
        last, last_t = now, now_t


def local_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def is_private(addr):
    try:
        ip = ipaddress.ip_address(addr)
        return ip.is_private or ip.is_loopback
    except ValueError:
        return False


def get_user():
    """Nama akun yang sedang login (nama lengkap jika ada, kalau tidak nama pengguna)."""
    name = None
    if platform.system() == "Windows":
        try:
            import ctypes
            buf = ctypes.create_unicode_buffer(256)
            size = ctypes.c_ulong(256)
            # 3 = NameDisplay (nama yang tampil di layar login)
            if ctypes.windll.secur32.GetUserNameExW(3, buf, ctypes.byref(size)) and buf.value:
                name = buf.value
        except Exception:
            pass
    if not name:
        try:
            name = getpass.getuser()
        except Exception:
            name = None
    return name or socket.gethostname()


def get_cpu_name():
    """Jenis prosesor, mis. 'Intel(R) Core(TM) i5-10400 CPU @ 2.90GHz'."""
    name = None
    try:
        if platform.system() == "Windows":
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                                r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as k:
                name = winreg.QueryValueEx(k, "ProcessorNameString")[0]
        elif platform.system() == "Linux":
            with open("/proc/cpuinfo", encoding="utf-8") as f:
                for line in f:
                    if line.lower().startswith("model name"):
                        name = line.split(":", 1)[1]
                        break
    except Exception:
        pass
    name = " ".join((name or platform.processor() or "").split())
    return name or "Tidak diketahui"


CPU_NAME = get_cpu_name()


_logq = []                      # antrean log di memori (tidak ada file log di PC siswa)
_logq_lock = threading.Lock()


def log(msg):
    """Log TIDAK ditulis ke file di PC siswa. Disimpan sementara di memori lalu dikirim ke server guru,
    dan server yang menulisnya ke file (lihat _log_worker). Saat boot, agent tidak membuat file apa pun."""
    print(msg)
    with _logq_lock:
        _logq.append(time.strftime("%Y-%m-%d %H:%M:%S ") + str(msg))
        if len(_logq) > 500:            # server belum terjangkau: buang yang paling lama
            del _logq[:len(_logq) - 500]


def _log_worker():
    """Kirim antrean log ke server guru (POST /log). Jika gagal, log tetap di antrean dan dicoba lagi."""
    while True:
        time.sleep(2)
        ip = _srv["ip"]
        if not ip:
            continue
        with _logq_lock:
            batch = _logq[:100]
            del _logq[:len(batch)]
        if not batch:
            continue
        try:
            req = urllib.request.Request(
                f"http://{ip}:{HTTP_PORT}/log",
                data=json.dumps({"h": socket.gethostname(), "lines": batch}).encode(),
                headers={"Content-Type": "application/json"}, method="POST")
            urllib.request.urlopen(req, timeout=5).read()
        except Exception:
            with _logq_lock:
                _logq[:0] = batch       # kembalikan ke depan antrean
                if len(_logq) > 500:
                    del _logq[:len(_logq) - 500]
            time.sleep(5)


def get_mac():
    """Alamat MAC kartu jaringan yang dipakai (untuk Wake-on-LAN dari server)."""
    ip = local_ip()
    try:
        for addrs in psutil.net_if_addrs().values():
            if any(a.family == socket.AF_INET and a.address == ip for a in addrs):
                for a in addrs:
                    if a.family == psutil.AF_LINK and a.address:
                        m = a.address.replace("-", ":").lower()
                        if len(m) == 17 and m != "00:00:00:00:00:00":
                            return m
    except Exception:
        pass
    n = uuid.getnode()
    return ":".join(f"{(n >> s) & 0xff:02x}" for s in range(40, -1, -8))


_PS_TEMP = r"""
$o=@()
foreach($ns in 'root/LibreHardwareMonitor','root/OpenHardwareMonitor'){
 try{Get-CimInstance -Namespace $ns -ClassName Sensor -ErrorAction Stop | Where-Object {$_.SensorType -eq 'Temperature' -and ($_.Name -like 'CPU*' -or $_.Name -like 'Core*')} | ForEach-Object {$o+=@{n=$_.Name;v=[double]$_.Value}}}catch{}
 if($o.Count){break}
}
if(-not $o.Count){try{Get-CimInstance -Namespace root/wmi -ClassName MSAcpi_ThermalZoneTemperature -ErrorAction Stop | ForEach-Object {$o+=@{n='Zona termal';v=[math]::Round($_.CurrentTemperature/10-273.15,1)}}}catch{}}
ConvertTo-Json -InputObject @($o) -Compress
"""
_temp = {"paket": None, "inti": []}


def _win_temps():
    enc = base64.b64encode(_PS_TEMP.encode("utf-16-le")).decode()
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                            "-EncodedCommand", enc], stdin=subprocess.DEVNULL, capture_output=True,
                           text=True, errors="replace", timeout=20, creationflags=0x08000000)
        return [(x["n"], x["v"]) for x in json.loads(r.stdout or "[]")]
    except Exception:
        return []


def _nix_temps():
    try:
        t = psutil.sensors_temperatures()
    except (AttributeError, OSError):
        return []
    for k in ("coretemp", "k10temp", "zenpower", "cpu_thermal", "cpu-thermal", "acpitz"):
        if t.get(k):
            return [(e.label or k, e.current) for e in t[k]]
    return []


def _parse_temps(items):
    items = [(str(n or "CPU"), round(float(v), 1)) for n, v in items if v is not None and 0 < float(v) < 150]
    if not items:
        return {"paket": None, "inti": []}
    skip = ("package", "tctl", "tdie", "max", "average")
    pk = next((v for n, v in items if any(k in n.lower() for k in skip[:3])), None)
    return {"paket": pk if pk is not None else max(v for _, v in items),
            "inti": [{"nama": n, "suhu": v} for n, v in items if not any(k in n.lower() for k in skip)]}


def _temp_worker():
    while True:
        _temp.update(_parse_temps(_win_temps() if platform.system() == "Windows" else _nix_temps()))
        time.sleep(5)


_PS_PERI = r"""
$o=@()
try{Get-PnpDevice -Class Keyboard,Mouse -PresentOnly -ErrorAction Stop | Where-Object {$_.Status -eq 'OK'} | ForEach-Object {$o+=@{c=[string]$_.Class;i=[string]$_.InstanceId;n=[string]$_.FriendlyName}}}catch{[Console]::Out.Write('ERR');exit}
ConvertTo-Json -InputObject @($o) -Compress
"""
_peri = {"keyboard": None, "mouse": None}
_PERI_MISS = {"keyboard": 0, "mouse": 0}


def _win_peri():
    """Daftar perangkat keyboard/mouse yang terpasang (None jika gagal dibaca)."""
    enc = base64.b64encode(_PS_PERI.encode("utf-16-le")).decode()
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                            "-EncodedCommand", enc], stdin=subprocess.DEVNULL, capture_output=True,
                           text=True, errors="replace", timeout=20, creationflags=0x08000000)
        out = (r.stdout or "").strip()
        if not out or out == "ERR":
            return None
        return json.loads(out)
    except Exception:
        return None


def _peri_check():
    devs = _win_peri()
    if devs is None:
        return None, None                       # gagal membaca: jangan memberi alarm palsu
    laptop = get_battery() is not None          # laptop: keyboard/touchpad bawaan (ACPI) dihitung
    found = {"keyboard": False, "mouse": False}
    for d in devs:
        cid, iid, name = str(d.get("c", "")).lower(), str(d.get("i", "")).upper(), str(d.get("n", "")).lower()
        if any(v in name for v in ("remote", "virtual", "vmware", "hyper-v", "citrix")):
            continue
        real = iid.startswith(("HID\\", "USB\\", "BTH", "{")) or (laptop and iid.startswith(("ACPI\\", "I2C", "PCI\\")))
        if real and cid in found:
            found[cid] = True
    return found["keyboard"], found["mouse"]


def _peri_worker():
    """Cek tiap 10 detik. Baru dianggap 'tidak ada' jika 2 kali berturut-turut tidak terdeteksi."""
    if platform.system() != "Windows":
        return
    while True:
        kb, ms = _peri_check()
        for key, val in (("keyboard", kb), ("mouse", ms)):
            if val is None:
                continue
            _PERI_MISS[key] = 0 if val else _PERI_MISS[key] + 1
            if val:
                _peri[key] = True
            elif _PERI_MISS[key] >= 2:
                if _peri[key] is not False:
                    log(f"{'Keyboard' if key == 'keyboard' else 'Mouse'} tidak terdeteksi")
                _peri[key] = False
        time.sleep(10)


def downloads_dir():
    """Folder Downloads milik user yang sedang login, tanpa PowerShell (langsung Windows API)."""
    if platform.system() == "Windows":
        try:
            import ctypes
            from ctypes import wintypes

            class GUID(ctypes.Structure):
                _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
                           ("Data3", wintypes.WORD), ("Data4", ctypes.c_ubyte * 8)]

            guid = GUID(0x374DE290, 0x123F, 0x4565, (ctypes.c_ubyte * 8)(0x91, 0x64, 0x39, 0xC4, 0x92, 0x5E, 0x46, 0x7B))
            p = ctypes.c_wchar_p()
            if ctypes.windll.shell32.SHGetKnownFolderPath(ctypes.byref(guid), 0, 0, ctypes.byref(p)) == 0 and p.value:
                path = p.value
                ctypes.windll.ole32.CoTaskMemFree(p)
                return path
        except Exception:
            pass
    return os.path.join(os.path.expanduser("~"), "Downloads")


def lapor(base, batch, status, msg):
    try:
        url = f"{base}/lapor?b={batch}&s={status}&m={urllib.parse.quote(str(msg))}"
        urllib.request.urlopen(url, timeout=5).read()
    except Exception:
        pass


def _unique_path(d, name):
    stem, ext = os.path.splitext(name)
    p, i = os.path.join(d, name), 1
    while os.path.exists(p):
        p, i = os.path.join(d, f"{stem} ({i}){ext}"), i + 1
    return p


def kirim_download(base, batch, files):
    """Unduh file kiriman guru langsung lewat Python (tanpa PowerShell), tidak ada jendela/konfirmasi apa pun."""
    d = downloads_dir()
    try:
        os.makedirs(d, exist_ok=True)
    except OSError:
        pass
    lapor(base, batch, "mulai", d)
    try:
        for name in files:
            url = f"{base}/files/{batch}/{urllib.parse.quote(name, safe='')}"
            dest = _unique_path(d, name)
            tmp = dest + ".part"
            with urllib.request.urlopen(url, timeout=30) as r, open(tmp, "wb") as f:
                while True:
                    chunk = r.read(256 * 1024)
                    if not chunk:
                        break
                    f.write(chunk)
            os.replace(tmp, dest)
        lapor(base, batch, "ok", d)
    except Exception as e:
        lapor(base, batch, "err", str(e))


def get_battery():
    try:
        b = psutil.sensors_battery()
        if b:
            return {"persen": round(b.percent), "dicas": b.power_plugged}
    except (AttributeError, OSError):
        pass
    return None


def top_processes(n=5):
    procs = []
    for p in psutil.process_iter(["name", "cpu_percent", "memory_percent"]):
        try:
            procs.append(p.info)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    procs.sort(key=lambda x: x["cpu_percent"] or 0, reverse=True)
    return [{"nama": (p["name"] or "?")[:28],
             "cpu": round(p["cpu_percent"] or 0, 1),
             "ram": round(p["memory_percent"] or 0, 1)} for p in procs[:n]]


_appnet = {"tot": {}, "rate": {}}


def _appnet_worker():
    win, last, t0 = platform.system() == "Windows", {}, time.time()
    while True:
        time.sleep(3)
        now_t = time.time()
        dt, t0 = max(now_t - t0, 0.001), now_t
        try:
            pids = {c.pid for c in psutil.net_connections("inet")
                    if c.pid and ((c.raddr and c.raddr.ip not in ("127.0.0.1", "::1")) or c.type == socket.SOCK_DGRAM)}
        except Exception:
            pids = set()
        cur, rate = {}, {}
        for pid in pids:
            try:
                p = psutil.Process(pid)
                io = p.io_counters()
                cur[pid] = v = io.other_bytes if win else io.read_chars + io.write_chars
                if pid in last and v >= last[pid]:
                    n, dv = p.name(), v - last[pid]
                    _appnet["tot"][n] = _appnet["tot"].get(n, 0) + dv
                    rate[n] = rate.get(n, 0) + dv / dt
            except (psutil.Error, AttributeError):
                continue
        last = cur
        _appnet["rate"] = rate


def appnet_top(n=5):
    r = _appnet["rate"]
    top = sorted(_appnet["tot"].items(), key=lambda x: -x[1])[:n]
    return [{"nama": k[:28], "total": v, "kec": r.get(k, 0)} for k, v in top if v > 0]


_disks = {"t": 0.0, "v": []}


def get_disks():
    if time.time() - _disks["t"] < 10:
        return _disks["v"]
    win, out, seen = platform.system() == "Windows", [], set()
    try:
        parts = psutil.disk_partitions(all=False)
    except Exception:
        parts = []
    for p in parts:
        opts = p.opts.lower()
        if not p.fstype or "cdrom" in opts or "remote" in opts or p.fstype in ("squashfs", "iso9660"):
            continue
        if not win and (p.mountpoint.startswith(("/snap", "/var/lib/docker", "/run")) or p.device in seen):
            continue
        seen.add(p.device)
        try:
            u = psutil.disk_usage(p.mountpoint)
        except OSError:
            continue
        if u.total > 0:
            out.append({"nama": p.mountpoint.rstrip("\\/") or "/" if not win else p.mountpoint[:2],
                        "persen": u.percent, "terpakai": u.used, "total": u.total})
    _disks.update(t=time.time(), v=out)
    return out


def collect():
    vm = psutil.virtual_memory()
    try:
        disk = psutil.disk_usage("C:\\" if platform.system() == "Windows" else "/")
    except OSError:
        disk = psutil.disk_usage("/")
    return {
        "host": socket.gethostname(),
        "user": get_user(),
        "ip": local_ip(),
        "mac": get_mac(),
        "os": f"{platform.system()} {platform.release()}",
        "waktu": time.strftime("%H:%M:%S"),
        "uptime_detik": int(time.time() - psutil.boot_time()),
        "cpu": {"nama": CPU_NAME,
                "persen": psutil.cpu_percent(interval=None),
                "inti": psutil.cpu_count(logical=True),
                "per_inti": psutil.cpu_percent(interval=None, percpu=True),
                "suhu": _temp["paket"], "suhu_inti": _temp["inti"]},
        "ram": {"persen": vm.percent, "terpakai": vm.used, "total": vm.total},
        "disk": {"persen": disk.percent, "terpakai": disk.used, "total": disk.total},
        "jaringan": {"upload": _net["up"], "download": _net["down"]},
        "disks": get_disks(),
        "suhu": _temp["paket"],
        "baterai": get_battery(),
        "periferal": dict(_peri),
        "internet": {"dipakai": _usage["dipakai"], "terblokir": _usage["blok"],
                     "dl": _usage["dl"], "ul": _usage["ul"], "tgl": _usage["tgl"],
                     "kec": _spd["applied"], "kec_err": _spd["err"]},
        "diagnosa": dict(_doc),
        "proses": top_processes(),
        "app_net": appnet_top(),
    }


def base_dir():
    return os.path.dirname(sys.executable if getattr(sys, "frozen", False)
                           else os.path.abspath(__file__))


def manual_server():
    if len(sys.argv) > 1:
        return sys.argv[1].strip()
    path = os.path.join(base_dir(), "server.txt")
    if os.path.exists(path):
        return open(path, encoding="utf-8").read().strip() or None
    return None


def discover():
    """Cari server guru lewat UDP broadcast."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    s.settimeout(2)
    targets = ["255.255.255.255", ".".join(local_ip().split(".")[:3]) + ".255"]
    try:
        for t in targets:
            try:
                s.sendto(b"MONITOR_DISCOVER", (t, UDP_PORT))
            except OSError:
                pass
        data, addr = s.recvfrom(256)
        if data.startswith(b"MONITOR_SERVER") and is_private(addr[0]):
            return addr[0]
    except (socket.timeout, OSError):
        pass
    finally:
        s.close()
    return None


def send(server, payload):
    req = urllib.request.Request(
        f"http://{server}:{HTTP_PORT}/report",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    resp = urllib.request.urlopen(req, timeout=3).read()
    try:
        j = json.loads(resp)
        return j if isinstance(j, dict) else {}
    except ValueError:
        return {}


# Proses yang tidak pernah dimatikan paksa oleh "Tutup semua aplikasi"
PROTECTED = {"explorer.exe", "dwm.exe", "winlogon.exe", "csrss.exe", "sihost.exe",
             "agent_siswa.exe", "searchhost.exe", "startmenuexperiencehost.exe",
             "shellexperiencehost.exe", "textinputhost.exe", "applicationframehost.exe",
             "systemsettings.exe", "ctfmon.exe"}
_closing = False


def _windows_to_close():
    """Daftar (hwnd, pid) jendela aplikasi yang terlihat di layar (hanya Windows)."""
    import ctypes
    from ctypes import wintypes
    u32, dwm, k32 = ctypes.windll.user32, ctypes.windll.dwmapi, ctypes.windll.kernel32
    u32.IsWindowVisible.argtypes = [wintypes.HWND]
    u32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
    u32.GetWindow.restype = wintypes.HWND
    u32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    u32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    u32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    u32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    dwm.DwmGetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
    k32.GetConsoleWindow.restype = wintypes.HWND

    skip_cls = {"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"}
    own = {os.getpid()}
    try:
        own.add(psutil.Process().ppid())
    except Exception:
        pass
    console = k32.GetConsoleWindow()
    found = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
    def cb(hwnd, _):
        try:
            if hwnd == console or not u32.IsWindowVisible(hwnd) or u32.GetWindow(hwnd, 4):  # 4 = GW_OWNER
                return True
            if u32.GetWindowTextLengthW(hwnd) == 0 or u32.GetWindowLongW(hwnd, -20) & 0x80:  # tool window
                return True
            cloaked = ctypes.c_int(0)
            dwm.DwmGetWindowAttribute(hwnd, 14, ctypes.byref(cloaked), 4)   # 14 = DWMWA_CLOAKED
            if cloaked.value:
                return True
            cls = ctypes.create_unicode_buffer(64)
            u32.GetClassNameW(hwnd, cls, 64)
            if cls.value in skip_cls:
                return True
            pid = wintypes.DWORD()
            u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value in own:
                return True
            try:
                name = psutil.Process(pid.value).name().lower()
            except psutil.Error:
                return True
            if name in PROTECTED and name != "explorer.exe":   # jendela File Explorer boleh ditutup
                return True
            found.append((hwnd, pid.value))
        except Exception:
            pass
        return True

    u32.EnumWindows(cb, 0)
    return found


def _post_close(hwnd):
    """Kirim WM_CLOSE ke satu jendela (dipakai untuk jendela File Explorer)."""
    import ctypes
    from ctypes import wintypes
    post = ctypes.windll.user32.PostMessageW
    post.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    post(hwnd, 0x0010, 0, 0)


def close_apps():
    """Tutup paksa semua aplikasi di PC ini untuk membebaskan RAM (hanya Windows).
    Langsung dimatikan, tanpa pertanyaan 'simpan perubahan?'."""
    global _closing
    if _closing:
        return
    _closing = True
    try:
        if platform.system() != "Windows":
            log("Tutup semua aplikasi hanya didukung di Windows.")
            return
        wins = _windows_to_close()
        log(f"Perintah dari guru: tutup paksa {len(wins)} jendela aplikasi")
        pids = set()
        for hwnd, pid in wins:
            try:
                name = psutil.Process(pid).name().lower()
            except psutil.Error:
                continue
            if name == "explorer.exe":        # Explorer tidak dimatikan; cukup tutup jendelanya
                _post_close(hwnd)
            elif name not in PROTECTED:
                pids.add(pid)
        for pid in pids:
            try:
                p = psutil.Process(pid)
                for c in p.children(recursive=True):
                    try:
                        c.kill()
                    except psutil.Error:
                        pass
                p.kill()
            except psutil.Error:
                pass
    except Exception as e:
        log(f"Gagal menutup aplikasi: {e}")
    finally:
        _closing = False


def power(cmd):
    """Jalankan perintah dari guru: 'shutdown' atau 'restart'."""
    system = platform.system()
    if system == "Windows":
        args = ["shutdown", "/s" if cmd == "shutdown" else "/r", "/t", "0", "/f"]
    elif system == "Darwin":
        args = ["shutdown", "-h" if cmd == "shutdown" else "-r", "now"]
    else:   # Linux: butuh izin (polkit/root) agar bisa mematikan
        args = ["systemctl", "poweroff" if cmd == "shutdown" else "reboot"]
    log(f"Perintah dari guru: {cmd} -> {' '.join(args)}")
    try:
        # stdin/stdout/stderr wajib dialihkan: pada exe --noconsole, Popen biasa gagal "WinError 6"
        r = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                           errors="replace", timeout=20,
                           creationflags=0x08000000 if system == "Windows" else 0)   # CREATE_NO_WINDOW
        if r.returncode != 0:
            log(f"Perintah gagal (kode {r.returncode}): {(r.stderr or r.stdout).strip()}")
    except Exception as e:
        log(f"Gagal menjalankan perintah: {e}")


def run_ps(script):
    if platform.system() != "Windows":
        log("PowerShell hanya didukung di Windows.")
        return
    log(f"Perintah dari guru: PowerShell -> {script[:200]}")
    enc = base64.b64encode(script.encode("utf-16-le")).decode()
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                            "-EncodedCommand", enc], stdin=subprocess.DEVNULL, capture_output=True,
                           text=True, errors="replace", timeout=120, creationflags=0x08000000)
        log(f"PowerShell selesai (kode {r.returncode}): {(r.stdout or r.stderr).strip()[:500]}")
    except Exception as e:
        log(f"PowerShell gagal: {e}")


_PUBLIK = ["0.0.0.0-9.255.255.255", "11.0.0.0-126.255.255.255", "128.0.0.0-169.253.255.255",
           "169.255.0.0-172.15.255.255", "172.32.0.0-192.167.255.255", "192.169.0.0-223.255.255.255", "2000::/3"]
_usage = {"dipakai": 0, "reset": 0, "blok": False, "last": 0, "saved": 0.0, "retry": 0.0,
          "dl": 0, "ul": 0, "lr": 0, "ls": 0, "tgl": ""}
_pol = {"kuota": 0, "blokir": False, "reset": 0}
_lim_lock = threading.Lock()


def usage_file():
    return os.path.join(base_dir(), "kuota.json")


def _today():
    return time.strftime("%Y-%m-%d")


def usage_load():
    c = psutil.net_io_counters()
    _usage.update(last=c.bytes_sent + c.bytes_recv, lr=c.bytes_recv, ls=c.bytes_sent)
    try:
        with open(usage_file(), encoding="utf-8") as f:
            j = json.load(f)
        _usage.update({k: j[k] for k in ("dipakai", "reset", "blok", "dl", "ul", "tgl") if k in j})
    except (OSError, ValueError):
        pass
    if not _usage["tgl"]:
        _usage["tgl"] = _today()


def usage_save():
    try:
        with open(usage_file(), "w", encoding="utf-8") as f:
            json.dump({k: _usage[k] for k in ("dipakai", "reset", "blok", "dl", "ul", "tgl")}, f)
    except OSError:
        pass
    _usage["saved"] = time.time()


def usage_tick():
    c = psutil.net_io_counters()
    tot = c.bytes_sent + c.bytes_recv
    d = tot - _usage["last"]
    _usage["last"] = tot
    if time.strftime("%Y-%m-%d") != _usage["tgl"]:
        # hari baru: pemakaian internet dimulai lagi dari nol (kuota juga dihitung per hari)
        log(f"Hari baru: pemakaian internet direset (kemarin {_usage['tgl']}: "
            f"unduh {_usage['dl']} B, unggah {_usage['ul']} B).")
        _usage.update(dipakai=0, dl=0, ul=0, tgl=_today())
        usage_save()
        d = 0
    else:
        _usage["dipakai"] += d if d >= 0 else tot
    dr, ds = c.bytes_recv - _usage["lr"], c.bytes_sent - _usage["ls"]
    _usage["lr"], _usage["ls"] = c.bytes_recv, c.bytes_sent
    _usage["dl"] += dr if dr >= 0 else c.bytes_recv      # counter turun = PC baru restart
    _usage["ul"] += ds if ds >= 0 else c.bytes_sent
    if time.time() - _usage["saved"] > 10:
        usage_save()


def set_block(on):
    if platform.system() != "Windows":
        log("Blokir internet hanya didukung di Windows.")
        return False
    n = "MonitorLabBlokir"
    script = f"$ErrorActionPreference='Stop'; Get-NetFirewallRule -DisplayName {n} -ErrorAction SilentlyContinue | Remove-NetFirewallRule"
    if on:
        script += f"; New-NetFirewallRule -DisplayName {n} -Direction Outbound -Action Block -Profile Any -RemoteAddress {','.join(_PUBLIK)} | Out-Null"
    enc = base64.b64encode(script.encode("utf-16-le")).decode()
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                            "-EncodedCommand", enc], stdin=subprocess.DEVNULL, capture_output=True,
                           text=True, errors="replace", timeout=30, creationflags=0x08000000)
    except Exception as e:
        log(f"Gagal mengatur blokir internet: {e}")
        return False
    if r.returncode:
        log(f"Gagal mengatur blokir internet (jalankan agent sebagai Administrator): {(r.stderr or r.stdout).strip()[:300]}")
        return False
    return True


def apply_limit():
    if not _lim_lock.acquire(blocking=False):
        return
    try:
        if not _pol.get("ok"):
            return
        if _pol.get("reset", 0) != _usage["reset"]:
            _usage["reset"], _usage["dipakai"] = _pol.get("reset", 0), 0
            usage_save()
        kuota = int(_pol.get("kuota") or 0)
        want = bool(_pol.get("blokir")) or (kuota > 0 and _usage["dipakai"] >= kuota)
        if want != _usage["blok"] and time.time() >= _usage["retry"]:
            if set_block(want):
                _usage["blok"] = want
                usage_save()
                log("Internet " + ("diblokir" if want else "dibuka") + " (kuota atau perintah guru)")
            else:
                _usage["retry"] = time.time() + 60
    finally:
        _lim_lock.release()


_FLT_V4 = ("(ip and not (ip.SrcAddr >= 10.0.0.0 and ip.SrcAddr <= 10.255.255.255)"
           " and not (ip.SrcAddr >= 127.0.0.0 and ip.SrcAddr <= 127.255.255.255)"
           " and not (ip.SrcAddr >= 169.254.0.0 and ip.SrcAddr <= 169.254.255.255)"
           " and not (ip.SrcAddr >= 172.16.0.0 and ip.SrcAddr <= 172.31.255.255)"
           " and not (ip.SrcAddr >= 192.168.0.0 and ip.SrcAddr <= 192.168.255.255))")
_FLT_V6 = "(ipv6 and ipv6.SrcAddr >= 2000:: and ipv6.SrcAddr <= 3fff:ffff:ffff:ffff:ffff:ffff:ffff:ffff)"
_spd = {"applied": 0.0, "w": None, "err": "", "retry": 0.0}
_spd_lock = threading.Lock()


def _qos(mbps):
    if platform.system() != "Windows":
        _spd["err"] = "hanya didukung di Windows"
        return False
    n = "MonitorLabKecepatan"
    script = f"$ErrorActionPreference='Stop'; Get-NetQosPolicy -Name {n} -ErrorAction SilentlyContinue | Remove-NetQosPolicy -Confirm:$false"
    if mbps > 0:
        script += f"; New-NetQosPolicy -Name {n} -Default -ThrottleRateActionBitsPerSecond {int(mbps * 1_000_000)} | Out-Null"
    enc = base64.b64encode(script.encode("utf-16-le")).decode()
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                            "-EncodedCommand", enc], stdin=subprocess.DEVNULL, capture_output=True,
                           text=True, errors="replace", timeout=30, creationflags=0x08000000)
        if r.returncode == 0:
            return True
        log(f"Gagal mengatur QoS unggah: {(r.stderr or r.stdout).strip()[:300]}")
    except Exception as e:
        log(f"Gagal mengatur QoS unggah: {e}")
    _spd["err"] = "gagal, jalankan agent sebagai Administrator"
    return False


def _open_div():
    try:
        import pydivert
    except ImportError:
        _spd["err"] = "pydivert belum terpasang"
        log("Batas kecepatan unduh butuh: pip install pydivert")
        return None
    for flt in (f"inbound and (tcp or udp) and ({_FLT_V4} or {_FLT_V6})", f"inbound and (tcp or udp) and {_FLT_V4}"):
        try:
            w = pydivert.WinDivert(flt)
            w.open()
            return w
        except Exception as e:
            log(f"WinDivert gagal dibuka: {e}")
    _spd["err"] = "gagal, jalankan agent sebagai Administrator"
    return None


def _shape(w, rate):
    tokens, tm, cap = 0.0, time.monotonic(), max(rate * 0.2, 4000.0)
    try:
        while True:
            pkt = w.recv()
            now = time.monotonic()
            tokens = min(cap, tokens + (now - tm) * rate) - len(pkt.raw)
            tm = now
            if tokens < 0:
                time.sleep(-tokens / rate)
                tokens, tm = 0.0, time.monotonic()
            w.send(pkt)
    except Exception:
        pass


def apply_speed():
    if not _pol.get("ok") or not _spd_lock.acquire(blocking=False):
        return
    try:
        want = float(_pol.get("kecepatan") or 0)
        if want == _spd["applied"] or time.time() < _spd["retry"]:
            return
        if _spd["w"]:
            try:
                _spd["w"].close()
            except Exception:
                pass
            _spd["w"] = None
        _spd["err"] = ""
        ok = _qos(want)
        if want > 0:
            w = _open_div()
            if w:
                _spd["w"] = w
                threading.Thread(target=_shape, args=(w, want * 125000), daemon=True).start()
            else:
                ok = False
        if ok:
            _spd["applied"] = want
            log(f"Batas kecepatan: {want} Mbps" if want else "Batas kecepatan dicabut")
        else:
            _spd["retry"] = time.time() + 60
    finally:
        _spd_lock.release()


# ======================================================================
#  Utilitas: semua perintah dijalankan TANPA jendela (di belakang layar)
# ======================================================================
AUTO_FIX_INTERNET = True      # False = matikan perbaikan internet otomatis
_srv = {"ip": None}


def _hidden_run(args, timeout=30):
    """Jalankan program tanpa jendela sama sekali (termasuk uninstaller berjendela)."""
    kw = {}
    if platform.system() == "Windows":
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0                      # SW_HIDE
        kw = {"startupinfo": si, "creationflags": 0x08000000}   # CREATE_NO_WINDOW
    return subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                          errors="replace", timeout=timeout, **kw)


def _ps(script, timeout=60):
    enc = base64.b64encode(script.encode("utf-16-le")).decode()
    return _hidden_run(["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                        "-EncodedCommand", enc], timeout)


def hasil(op, st, msg, name="", pr=None):
    """Laporkan hasil/progres perintah (uninstall) ke server guru. pr = persen 0-100."""
    if not _srv["ip"]:
        return
    try:
        d = {"h": socket.gethostname(), "o": op, "s": st, "m": str(msg)[:300], "n": str(name)[:80]}
        if pr is not None:
            d["p"] = max(0, min(100, int(pr)))
        urllib.request.urlopen(f"http://{_srv['ip']}:{HTTP_PORT}/hasil?{urllib.parse.urlencode(d)}", timeout=5).read()
    except Exception:
        pass


# ======================================================================
#  Uninstall aplikasi (senyap) + bersihkan ikon desktop
# ======================================================================
# KEY_WOW64_64KEY = 0x0100, KEY_WOW64_32KEY = 0x0200: baca kedua "tampilan" registry
# (agent 32-bit di Windows 64-bit tidak akan melihat program 64-bit tanpa ini)
_APP_VIEWS = [("HKLM", 0x0100), ("HKLM", 0x0200), ("HKCU", 0x0100), ("HKCU", 0x0200)]
_APP_PATH = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"
_APP_SKIP = re.compile(r"^(update for|security update|hotfix for)|\(KB\d+\)", re.I)


def _reg_apps():
    """Semua program terpasang dari registry. Kunci: '<nomor tampilan>|<nama subkunci>'. Hanya Windows."""
    if platform.system() != "Windows":
        return {}
    import winreg
    out, seen = {}, set()
    for n, (hive, wow) in enumerate(_APP_VIEWS):
        try:
            root = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE if hive == "HKLM" else winreg.HKEY_CURRENT_USER,
                                  _APP_PATH, 0, winreg.KEY_READ | wow)
        except OSError:
            continue
        with root:
            i = 0
            while True:
                try:
                    sub = winreg.EnumKey(root, i)
                except OSError:
                    break
                i += 1
                try:
                    with winreg.OpenKey(root, sub, 0, winreg.KEY_READ | wow) as k:
                        def v(name):
                            try:
                                return winreg.QueryValueEx(k, name)[0]
                            except OSError:
                                return None
                        name = v("DisplayName")
                        if not isinstance(name, str) or not name.strip() or _APP_SKIP.search(name.strip()):
                            continue
                        if v("SystemComponent") == 1 or v("ParentKeyName") or \
                                v("ReleaseType") in ("Update", "Hotfix", "Security Update"):
                            continue
                        ver = str(v("DisplayVersion") or "")
                        if (name.strip().lower(), ver) in seen:
                            continue
                        seen.add((name.strip().lower(), ver))
                        unins, quiet = v("UninstallString"), v("QuietUninstallString")
                        out[f"{n}|{sub}"] = {"nama": name.strip(), "ver": ver, "pub": str(v("Publisher") or ""),
                                             "unins": unins.strip() if isinstance(unins, str) else "",
                                             "quiet": quiet.strip() if isinstance(quiet, str) else "",
                                             "loc": str(v("InstallLocation") or "").strip().strip('"'),
                                             "icon": str(v("DisplayIcon") or "").strip(),
                                             "store": False}
                except OSError:
                    continue
    return out


_PS_STORE = r"""
$o=@()
try{Get-AppxPackage -ErrorAction Stop | Where-Object {-not $_.IsFramework -and -not $_.NonRemovable -and $_.SignatureKind -eq 'Store'} | ForEach-Object {$o+=@{f=[string]$_.PackageFullName;n=[string]$_.Name;v=[string]$_.Version;p=[string]$_.Publisher}}}catch{}
ConvertTo-Json -InputObject @($o) -Compress
"""


def _store_apps():
    """Aplikasi Microsoft Store milik akun yang sedang login. Kunci: 'S|<PackageFullName>'."""
    if platform.system() != "Windows":
        return {}
    try:
        r = _ps(_PS_STORE, 45)
        data = json.loads((r.stdout or "").strip() or "[]")
    except Exception:
        return {}
    out = {}
    for x in data if isinstance(data, list) else []:
        full = str(x.get("f", "")).strip()
        if not full:
            continue
        m = re.search(r"CN=([^,]+)", str(x.get("p", "")))
        out["S|" + full] = {"nama": str(x.get("n", "")) or full, "ver": str(x.get("v", "")),
                            "pub": m.group(1) if m else "", "unins": "", "quiet": "", "loc": "",
                            "store": True, "full": full}
    return out


_apps_lock = threading.Lock()


def kirim_apps():
    """Kirim daftar semua software ke server (dipanggil saat guru membuka daftar aplikasi)."""
    if not _srv["ip"] or not _apps_lock.acquire(blocking=False):
        return
    try:
        apps = {**_reg_apps(), **_store_apps()}
        lst = sorted(({"id": k, "nama": a["nama"][:80], "ver": a["ver"][:24], "pub": a["pub"][:40],
                       "nu": 0 if (a.get("store") or a["unins"] or a["quiet"]) else 1,
                       "s": 1 if a.get("store") else 0}
                      for k, a in apps.items()), key=lambda x: x["nama"].lower())[:800]
        err = "" if platform.system() == "Windows" else "Agent berjalan di " + platform.system() + ", bukan Windows."
        req = urllib.request.Request(f"http://{_srv['ip']}:{HTTP_PORT}/apps",
                                     data=json.dumps({"apps": lst, "err": err}).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        urllib.request.urlopen(req, timeout=10).read()
        log(f"Daftar aplikasi dikirim ke server ({len(lst)} item).")
    except Exception as e:
        log(f"Gagal mengirim daftar aplikasi: {e}")
    finally:
        _apps_lock.release()


def _unins_cmd(a):
    """Susun perintah uninstall senyap dari data registry (bukan dari server)."""
    q = a.get("quiet", "")
    if q:
        return q
    u = a.get("unins", "")
    low = u.lower()
    g = re.search(r"\{[0-9A-Fa-f-]{36}\}", u)
    if "msiexec" in low and g:
        return f"msiexec.exe /x {g.group(0)} /qn /norestart"
    if re.search(r"[\\/]unins\d*\.exe", low):                      # Inno Setup
        return u + " /VERYSILENT /SUPPRESSMSGBOXES /NORESTART"
    if re.search(r"[\\/](uninstall|uninst)\.exe", low) and "/s" not in low.split():   # NSIS
        return u + " /S"
    return u


def _kill_in(loc):
    """Matikan proses yang exe-nya ada di folder instalasi aplikasi (supaya uninstall tidak tertahan)."""
    if not loc:
        return 0
    norm = lambda p: os.path.normcase(os.path.normpath(p))
    loc = norm(loc)
    jangan = {norm(p) for p in (os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)"),
                                os.environ.get("LOCALAPPDATA"), os.environ.get("APPDATA"),
                                os.environ.get("USERPROFILE"), os.environ.get("ProgramData"),
                                os.environ.get("SystemRoot"), os.environ.get("SystemDrive", "C:") + "\\",
                                base_dir()) if p}
    if loc in jangan or len([x for x in loc.split(os.sep) if x]) < 3 or \
            loc.startswith(norm(os.environ.get("SystemRoot", r"C:\Windows"))) or \
            norm(base_dir()).startswith(loc + os.sep):
        return 0
    n, me = 0, os.getpid()
    for p in psutil.process_iter(["pid", "exe"]):
        try:
            exe = p.info["exe"]
            if p.info["pid"] != me and exe and norm(exe).startswith(loc + os.sep):
                p.kill()
                n += 1
        except psutil.Error:
            continue
    return n


_LOC_BLOK = {"common files", "windowsapps", "windows defender", "windows nt", "windows mail",
             "windows media player", "windows photo viewer", "windows portable devices", "windowspowershell",
             "internet explorer", "reference assemblies", "msbuild", "modifiableswindowsapps", "microsoft",
             "microsoft shared", "microsoft edge", "packages", "temp", "programs", "uninstall information",
             "installshield installation information"}


def _safe_loc(path):
    """Folder instalasi yang aman dihapus (harus di dalam Program Files / AppData). Selain itu '' (jangan disentuh)."""
    if not path:
        return ""
    try:
        path = os.path.normpath(os.path.expandvars(str(path).strip().strip('"')))
    except Exception:
        return ""
    la = os.environ.get("LOCALAPPDATA")
    roots = [os.environ.get(k) for k in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432")] + \
            [os.path.join(la, "Programs") if la else None, la, os.environ.get("APPDATA")]
    for r in roots:
        if not r:
            continue
        try:
            rel = os.path.relpath(path, r)
        except ValueError:                       # beda drive
            continue
        if rel == "." or rel.startswith(".."):
            continue
        first = re.split(r"[\\/]+", rel)[0].lower()
        if first in _LOC_BLOK or first.startswith("windows"):
            return ""
        return path
    return ""


def _guess_loc(a):
    """Folder instalasi: dari InstallLocation, kalau kosong tebak dari DisplayIcon atau lokasi uninstaller."""
    cand = [a.get("loc", "")]
    ic = (a.get("icon") or "").split(",")[0].strip().strip('"')
    if ic:
        cand.append(os.path.dirname(ic) if os.path.splitext(ic)[1] else ic)
    m = re.match(r'\s*"?([^"]+?\.exe)', a.get("unins", "") or "", re.I)
    if m:
        cand.append(os.path.dirname(m.group(1)))
    for p in cand:
        s = _safe_loc(p)
        if s:
            return s
    return ""


def _unins_cmds(a):
    """Daftar perintah uninstall senyap yang dicoba berurutan sampai aplikasi benar-benar hilang."""
    p = _unins_cmd(a)
    u = a.get("unins", "")
    if not p:
        return []
    if p != u:                                    # MSI / Inno / NSIS / QuietUninstallString: sudah jelas
        return [p]
    low, out = u.lower(), []
    if "--uninstall" in low:                      # Chrome-style / Squirrel
        out = [u + " --force-uninstall", u + " -s"]
    else:
        out = [u + " /S", u + " /VERYSILENT /SUPPRESSMSGBOXES /NORESTART", u + " /silent", u + " /quiet /norestart"]
    return out + [u]


def _kill_tree(pid):
    try:
        p = psutil.Process(pid)
        for c in p.children(recursive=True):
            try:
                c.kill()
            except psutil.Error:
                pass
        p.kill()
    except psutil.Error:
        pass


def _run_tree(args, timeout, tick=None):
    """Jalankan tanpa jendela. Memanggil tick(detik_berjalan) tiap 2 detik. Mengembalikan (kode, pesan); kode None = timeout."""
    kw = {}
    if platform.system() == "Windows":
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0
        kw = {"startupinfo": si, "creationflags": 0x08000000}
    p = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         text=True, errors="replace", **kw)
    t0 = time.time()
    while True:
        try:
            out, err = p.communicate(timeout=2)
            return p.returncode, (err or out or "").strip()[:200]
        except subprocess.TimeoutExpired:
            el = time.time() - t0
            if tick:
                try:
                    tick(el)
                except Exception:
                    pass
            if el >= timeout:
                _kill_tree(p.pid)
                try:
                    p.communicate(timeout=5)
                except Exception:
                    pass
                return None, "uninstaller tidak selesai dalam batas waktu"


def _remove_dir(loc):
    """Hapus folder sisa instalasi. '' = tidak ada folder, 'hapus' = berhasil dihapus, 'terkunci' = masih ada."""
    if not loc or not os.path.isdir(loc):
        return ""
    me, l = os.path.normcase(base_dir()), os.path.normcase(loc)
    if me == l or me.startswith(l + os.sep):      # jangan hapus folder tempat agent sendiri berada
        return ""
    for _ in range(3):
        _kill_in(loc)
        shutil.rmtree(loc, ignore_errors=True)
        if not os.path.exists(loc):
            break
        time.sleep(2)
    if os.path.exists(loc):
        return "terkunci"
    p = os.path.dirname(loc)                      # rapikan folder vendor yang tinggal kosong
    while p and _safe_loc(p):
        try:
            if os.listdir(p):
                break
            os.rmdir(p)
        except OSError:
            break
        p = os.path.dirname(p)
    return "hapus"


_PS_LNK = r"""
$n='__N__'; $l='__L__'; $c=0
$roots=@($env:ProgramFiles,${env:ProgramFiles(x86)},$env:LOCALAPPDATA) | Where-Object {$_}
$sh=New-Object -ComObject WScript.Shell
$dirs=@(
 @([Environment]::GetFolderPath('Desktop'),1,0),
 @([Environment]::GetFolderPath('CommonDesktopDirectory'),1,0),
 @([Environment]::GetFolderPath('Programs'),0,1),
 @([Environment]::GetFolderPath('CommonPrograms'),0,1))
foreach($e in $dirs){
 $d=$e[0]; if(-not $d -or -not (Test-Path -LiteralPath $d)){continue}
 $files = if($e[2]){Get-ChildItem -LiteralPath $d -Filter *.lnk -Force -Recurse -ErrorAction SilentlyContinue}else{Get-ChildItem -LiteralPath $d -Filter *.lnk -Force -ErrorAction SilentlyContinue}
 foreach($f in $files){
  $t=''; try{$t=$sh.CreateShortcut($f.FullName).TargetPath}catch{}
  $inloc = $l.Length -ge 6 -and $t -and $t.StartsWith($l,[StringComparison]::OrdinalIgnoreCase)
  $gone = $t -and -not (Test-Path -LiteralPath $t) -and (@($roots | Where-Object {$t.StartsWith($_,[StringComparison]::OrdinalIgnoreCase)}).Count -gt 0)
  $byname = $e[1] -eq 1 -and $n.Length -ge 4 -and $f.BaseName.IndexOf($n,[StringComparison]::OrdinalIgnoreCase) -ge 0
  if($inloc -or $gone -or $byname){ try{Remove-Item -LiteralPath $f.FullName -Force -ErrorAction Stop;$c++}catch{} }
 }
 if($e[2]){ Get-ChildItem -LiteralPath $d -Directory -Recurse -Force -ErrorAction SilentlyContinue | Sort-Object { $_.FullName.Length } -Descending | ForEach-Object { if(-not (Get-ChildItem -LiteralPath $_.FullName -Force -ErrorAction SilentlyContinue)){ Remove-Item -LiteralPath $_.FullName -Force -ErrorAction SilentlyContinue } } }
}
Write-Output $c
"""


def _clean_shortcuts(name, loc):
    """Hapus ikon desktop dan shortcut menu Start milik aplikasi yang sudah dihapus. Mengembalikan jumlahnya."""
    q = lambda s: str(s).replace("'", "''")
    try:
        r = _ps(_PS_LNK.replace("__N__", q(name)).replace("__L__", q(loc)), 90)
        return int((r.stdout or "0").strip().splitlines()[-1])
    except Exception:
        return 0


def _clean_run(loc):
    """Hapus entri autostart (Run) yang menunjuk ke folder aplikasi yang sudah dihapus."""
    if not loc or platform.system() != "Windows":
        return 0
    import winreg
    n, ll = 0, loc.lower()
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for wow in (0x0100, 0x0200):
            try:
                k = winreg.OpenKey(hive, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Run", 0,
                                   winreg.KEY_READ | winreg.KEY_SET_VALUE | wow)
            except OSError:
                continue
            with k:
                names, i = [], 0
                while True:
                    try:
                        nm, val, _t = winreg.EnumValue(k, i)
                    except OSError:
                        break
                    i += 1
                    if isinstance(val, str) and ll in val.lower():
                        names.append(nm)
                for nm in names:
                    try:
                        winreg.DeleteValue(k, nm)
                        n += 1
                    except OSError:
                        pass
    return n


def _del_reg(app_id):
    """Hapus entri 'Programs and Features' yang tertinggal (hanya setelah file aplikasinya sudah tidak ada)."""
    try:
        import winreg
        n, sub = app_id.split("|", 1)
        hive, wow = _APP_VIEWS[int(n)]
        winreg.DeleteKeyEx(winreg.HKEY_LOCAL_MACHINE if hive == "HKLM" else winreg.HKEY_CURRENT_USER,
                           _APP_PATH + "\\" + sub, wow, 0)
        return True
    except Exception as e:
        log(f"Gagal menghapus entri registry aplikasi: {e}")
        return False


def _wait_gone(still, secs):
    end = time.time() + secs
    while True:
        try:
            if not still():
                return True
        except Exception:
            pass
        if time.time() >= end:
            return False
        time.sleep(2)


_unin_lock = threading.Lock()
FORCE_UNINSTALL = True            # uninstaller bawaan gagal -> hapus paksa folder + entri registry
SHOW_UNINSTALL_ON_PC = False      # True = progres uninstall juga tampil di kanan bawah layar PC siswa


def _upd(name, msg, pr):
    """Laporkan progres (persen) ke dashboard guru."""
    hasil("uninstall", "proses", msg, name, pr)
    if SHOW_UNINSTALL_ON_PC:
        _ov.show("Menghapus " + (name or "aplikasi"), msg, pr)


def _fin(name, st, msg):
    hasil("uninstall", st, msg, name, 100 if st == "ok" else None)
    if SHOW_UNINSTALL_ON_PC:
        _ov.show("Menghapus " + (name or "aplikasi"), msg, 100, "ok" if st == "ok" else "err")
        _ov.hide(6)


def uninstall_app(app_id):
    """Uninstall satu aplikasi tanpa jendela, bersihkan sisa-sisanya, laporkan progres (0-100%) ke dashboard."""
    if not _unin_lock.acquire(blocking=False):
        hasil("uninstall", "err", "Masih ada proses uninstall lain yang berjalan di PC ini.")
        return
    name = ""
    try:
        if platform.system() != "Windows":
            hasil("uninstall", "err", "Uninstall hanya didukung di Windows.")
            return
        store = app_id.startswith("S|")
        _upd("", "Memeriksa aplikasi...", 3)
        a = (_store_apps() if store else _reg_apps()).get(app_id)
        if not a:
            _fin("", "err", "Aplikasi tidak ditemukan di PC ini (mungkin sudah dihapus).")
            return
        name = a["nama"]
        loc = "" if store else _guess_loc(a)
        cmds = [] if store else _unins_cmds(a)
        if not store and not cmds:
            _fin(name, "err", "Aplikasi ini tidak punya perintah uninstall di Windows. Hapus manual.")
            return
        log(f"Perintah dari guru: uninstall '{name}' (folder: {loc or '?'}) -> {(cmds[0] if cmds else 'Remove-AppxPackage')[:200]}")
        still = lambda: app_id in (_store_apps() if store else _reg_apps())
        _upd(name, "Menutup program yang masih berjalan...", 8)
        _kill_in(loc or a["loc"])
        rc, err, gone = None, "", False
        if store:
            _upd(name, "Menghapus aplikasi Microsoft Store...", 30)
            pk = a["full"].replace("'", "''")
            try:
                r = _ps("Get-AppxPackage -PackageFullName '" + pk + "' | Remove-AppxPackage -ErrorAction Stop", 300)
                rc, err = r.returncode, (r.stderr or r.stdout or "").strip()[:200]
            except subprocess.TimeoutExpired:
                err = "uninstaller tidak selesai dalam batas waktu"
            except Exception as e:
                err = str(e)[:200]
            gone = _wait_gone(still, 6)
            if not gone and _is_admin():
                _upd(name, "Mencoba menghapus untuk semua akun...", 60)
                try:
                    _ps("Get-AppxPackage -AllUsers -PackageFullName '" + pk + "' | Remove-AppxPackage -AllUsers", 300)
                except Exception:
                    pass
                gone = _wait_gone(still, 6)
        else:
            n = len(cmds)
            for k, c in enumerate(cmds):
                lo, hi = 15 + 50 * k / n, 15 + 50 * (k + 1) / n
                label = "Menjalankan uninstaller" + (f" (percobaan {k + 1} dari {n})" if n > 1 else "") + "..."

                def tick(el, lo=lo, hi=hi, label=label):
                    _upd(name, label, int(lo + (hi - lo) * (1 - math.exp(-el / 40))))

                try:
                    rc, err = _run_tree(c, 600 if n == 1 else 60, tick)
                except Exception as e:
                    rc, err = None, str(e)[:200]
                _upd(name, "Memastikan aplikasi sudah terhapus...", int(hi))
                # kode 0 = beberapa uninstaller menyalin diri lalu selesai belakangan, beri waktu lebih
                gone = _wait_gone(still, 20 if rc == 0 else 4)
                if gone:
                    break
        rem, forced = "", ""
        if not gone and not store and FORCE_UNINSTALL and loc:
            _upd(name, "Uninstaller bawaan gagal. Menghapus paksa file aplikasi...", 74)
            rem = _remove_dir(loc)
            if rem != "terkunci" and _del_reg(app_id):
                gone, forced = True, " (dihapus paksa karena uninstaller bawaannya gagal)"
        if not gone:
            msg = (f"Uninstaller berjalan (kode {rc}) tetapi aplikasi masih terdaftar/ada. "
                   "Mungkin butuh konfirmasi manual atau agent perlu dijalankan sebagai Administrator.")
            if rem == "terkunci":
                msg += " Sebagian file terkunci."
            if err:
                msg += " " + err
            log(f"Uninstall '{name}' gagal: {msg}")
            _fin(name, "err", msg)
            return
        _upd(name, "Menghapus sisa file dan folder...", 80)
        rem = rem or (_remove_dir(loc) if loc else "")
        _upd(name, "Membersihkan ikon desktop dan menu Start...", 88)
        nl = _clean_shortcuts(name, loc)
        _clean_run(loc)
        _upd(name, "Memperbarui daftar aplikasi...", 95)
        kirim_apps()
        parts = (["folder sisa dihapus"] if rem == "hapus" else []) + ([f"{nl} ikon dibersihkan"] if nl else [])
        msg = f"{name} berhasil dihapus" + (", " + ", ".join(parts) if parts else "") + forced + "."
        if rem == "terkunci":
            msg += " Sebagian file masih terkunci, hilang setelah PC di-restart."
        if rc == 3010:
            msg += " (perlu restart PC)"
        log(msg)
        _fin(name, "ok", msg)
    except Exception as e:
        log(f"Uninstall gagal: {e}")
        _fin(name, "err", f"Error: {e}")
    finally:
        _unin_lock.release()


# ======================================================================
#  Internet mati: cek -> troubleshoot -> perbaiki otomatis
# ======================================================================
# ======================================================================
#  Jendela progres kecil di KANAN BAWAH layar PC siswa (tkinter, tidak mengambil fokus)
# ======================================================================
class _Overlay:
    W = 440

    def __init__(self):
        self.q, self.th, self.lock, self.dead = queue.Queue(), None, threading.Lock(), False

    def show(self, title, msg, pct=None, kind="info"):
        """kind: info (biru) | ok (hijau) | err (merah)."""
        if self.dead or platform.system() != "Windows":
            return
        with self.lock:
            if not (self.th and self.th.is_alive()):
                self.th = threading.Thread(target=self._run, daemon=True)
                self.th.start()
        self.q.put(("show", title, msg, pct, kind))

    def hide(self, delay=0):
        if self.th and self.th.is_alive():
            self.q.put(("hide", delay))

    def _run(self):
        try:
            import ctypes
            from ctypes import wintypes
            import tkinter as tk
            from tkinter import ttk
        except Exception as e:
            self.dead = True
            log(f"Jendela progres tidak tersedia (tkinter): {e}")
            return
        try:
            try:
                ctypes.windll.shcore.SetProcessDpiAwareness(2)
            except Exception:
                pass
            u32 = ctypes.WinDLL("user32")
            u32.GetParent.argtypes, u32.GetParent.restype = [wintypes.HWND], wintypes.HWND
            u32.GetWindowLongW.argtypes, u32.GetWindowLongW.restype = [wintypes.HWND, ctypes.c_int], ctypes.c_long
            u32.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_long]
            BG, FG, SUB, LINE, TROUGH = "#0f172a", "#f8fafc", "#cbd5e1", "#334155", "#1e293b"
            W = self.W
            root = tk.Tk()
            root.withdraw()
            win = tk.Toplevel(root)
            win.withdraw()
            win.overrideredirect(True)
            win.attributes("-topmost", True)
            try:
                win.attributes("-alpha", 0.97)
            except tk.TclError:
                pass
            sc = max(root.winfo_fpixels("1i") / 96.0, 1.0)
            box = tk.Frame(win, bg=BG, highlightthickness=1, highlightbackground=LINE)
            box.pack(fill="both", expand=True)
            head = tk.Frame(box, bg=BG)
            head.pack(fill="x", padx=14, pady=(12, 0))
            ttl = tk.Label(head, bg=BG, fg=FG, font=("Segoe UI", 10, "bold"), anchor="w", justify="left", wraplength=int((W - 28 - 50) * sc))
            ttl.pack(side="left")
            pc = tk.Label(head, bg=BG, fg=SUB, font=("Segoe UI", 9, "bold"))
            pc.pack(side="right")
            by = tk.Label(box, text="by Ahmad Sidik", bg=BG, fg="#64748b", font=("Segoe UI", 8), anchor="w")
            by.pack(fill="x", padx=14, pady=(0, 0))
            sub = tk.Label(box, bg=BG, fg=SUB, font=("Segoe UI", 9), anchor="w", justify="left",
                           wraplength=int((W - 28) * sc))
            sub.pack(fill="x", padx=14, pady=(4, 8))
            style = ttk.Style(win)
            style.theme_use("clam")
            bar = ttk.Progressbar(box, style="Ov.Horizontal.TProgressbar", maximum=100, mode="determinate",
                                  length=int((W - 28) * sc))
            bar.pack(padx=14, pady=(0, 14))

            def paint(c):
                style.configure("Ov.Horizontal.TProgressbar", troughcolor=TROUGH, background=c, bordercolor=BG,
                                lightcolor=c, darkcolor=c, thickness=int(8 * sc))

            def noact():      # TOOLWINDOW (tidak di taskbar) + NOACTIVATE (tidak merebut fokus)
                try:
                    h = u32.GetParent(win.winfo_id()) or win.winfo_id()
                    u32.SetWindowLongW(h, -20, u32.GetWindowLongW(h, -20) | 0x80 | 0x08000000)
                except Exception:
                    pass

            def place():
                win.update_idletasks()
                r = wintypes.RECT()
                u32.SystemParametersInfoW(0x30, 0, ctypes.byref(r), 0)       # SPI_GETWORKAREA (di atas taskbar)
                w, h = int(W * sc), win.winfo_reqheight()
                win.geometry(f"{w}x{h}+{r.right - w - int(16 * sc)}+{r.bottom - h - int(16 * sc)}")

            paint("#38bdf8")
            win.update_idletasks()
            noact()
            s = {"cur": 0.0, "tgt": 0.0, "tok": 0, "vis": False}

            def do_hide():
                win.withdraw()
                s.update(vis=False, cur=0.0, tgt=0.0)
                bar["value"] = 0

            def poll():
                try:
                    while True:
                        m = self.q.get_nowait()
                        if m[0] == "show":
                            _, t, msg, pct, kind = m
                            s["tok"] += 1
                            ttl.config(text=t)
                            sub.config(text=msg)
                            paint({"ok": "#22c55e", "err": "#ef4444"}.get(kind, "#38bdf8"))
                            if pct is not None:
                                s["tgt"] = float(max(0, min(100, pct)))
                            place()
                            if not s["vis"]:
                                s["cur"] = 0.0
                                win.deiconify()
                                s["vis"] = True
                            win.lift()
                            win.attributes("-topmost", True)
                        else:
                            tk_, delay = s["tok"], m[1]
                            if delay <= 0:
                                do_hide()
                            else:       # batal otomatis jika sempat ada tampilan baru
                                root.after(int(delay * 1000), lambda t0=tk_: s["tok"] == t0 and do_hide())
                except queue.Empty:
                    pass
                except Exception as e:
                    log(f"Jendela progres error: {e}")
                if s["cur"] != s["tgt"]:
                    d = s["tgt"] - s["cur"]
                    s["cur"] = s["tgt"] if abs(d) < 0.5 else s["cur"] + d * 0.15
                    bar["value"] = s["cur"]
                    pc.config(text=f"{int(round(s['cur']))}%")
                root.after(60, poll)

            poll()
            root.mainloop()
        except Exception as e:
            log(f"Jendela progres berhenti: {e}")


_ov = _Overlay()

_doc = {"st": "ok", "msg": "", "restart": False, "pr": 0}   # st: ok | memperbaiki | gagal | diblokir
_doc_flag = {"winsock": False}


def _tcp_ok(host, port, t=2.5):
    try:
        with socket.create_connection((host, port), timeout=t):
            return True
    except OSError:
        return False


def _net_state():
    """'ok', 'dns' (IP bisa, nama domain tidak), atau 'putus' (tidak ada internet)."""
    if not any(_tcp_ok(h, p) for h, p in (("1.1.1.1", 443), ("8.8.8.8", 53), ("9.9.9.9", 443))):
        return "putus"
    try:
        socket.getaddrinfo("www.google.com", 80, socket.AF_INET)
        return "ok"
    except OSError:
        return "dns"


def _sengaja_off():
    """True jika internet memang sedang dibatasi guru (blokir/kuota habis): jangan 'diperbaiki'."""
    kuota = int(_pol.get("kuota") or 0)
    return bool(_usage["blok"] or _pol.get("blokir") or (kuota > 0 and _usage["dipakai"] >= kuota))


def _is_admin():
    try:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _active_nic():
    ip = local_ip()
    try:
        for name, addrs in psutil.net_if_addrs().items():
            if any(a.family == socket.AF_INET and a.address == ip for a in addrs):
                return name
    except Exception:
        pass
    return None


def _has_link():
    ip = local_ip()
    return ip != "127.0.0.1" and not ip.startswith("169.254.")


_NICS = "Get-NetAdapter -Physical | Where-Object {$_.MediaType -in '802.3','Native 802.11'}"
_OV_JUDUL = "Protokol perbaikan internet aktif"


def _fix_steps(state):
    """Daftar (nama langkah, fungsi). Fungsi mengembalikan None jika langkah tidak perlu (dilewati)."""

    def cek():
        r = _ps(_NICS + " | ForEach-Object { $_.Name + ': ' + $_.Status }", 20)
        log("Status kartu jaringan: " + " | ".join((r.stdout or "").split("\n")[:4]).replace("\r", "").strip())
        return None

    def enable():        # kartu jaringan yang dimatikan (Disabled) dinyalakan lagi
        r = _ps("$ErrorActionPreference='SilentlyContinue'; $c=0\n"
                "foreach($x in @(" + _NICS + " | Where-Object {$_.Status -eq 'Disabled'})){ Enable-NetAdapter -Name $x.Name -Confirm:$false; $c++ }\n"
                "Write-Output $c", 60)
        try:
            if int((r.stdout or "0").strip().splitlines()[-1]) > 0:
                time.sleep(8)
                return True
        except (ValueError, IndexError):
            pass
        return None

    def rule():          # sisa aturan blokir dari agent yang tidak seharusnya aktif
        r = _ps("if(Get-NetFirewallRule -DisplayName MonitorLabBlokir -ErrorAction SilentlyContinue){'ADA'}", 20)
        return set_block(False) if "ADA" in (r.stdout or "") else None

    def dns():
        _hidden_run(["ipconfig", "/flushdns"], 20)
        _hidden_run(["ipconfig", "/registerdns"], 20)
        return True

    def ipauto():        # IP dan DNS dikembalikan ke otomatis (DHCP), IP/gateway manual dihapus
        r = _ps("$ErrorActionPreference='SilentlyContinue'; $c=0\n"
                "foreach($x in @(" + _NICS + " | Where-Object {$_.Status -eq 'Up'})){\n"
                " $i=$x.ifIndex\n"
                " Set-NetIPInterface -InterfaceIndex $i -AddressFamily IPv4 -Dhcp Enabled\n"
                " Get-NetIPAddress -InterfaceIndex $i -AddressFamily IPv4 | Where-Object {$_.PrefixOrigin -eq 'Manual'} | Remove-NetIPAddress -Confirm:$false\n"
                " Get-NetRoute -InterfaceIndex $i -AddressFamily IPv4 | Where-Object {$_.Protocol -eq 'NetMgmt' -and $_.DestinationPrefix -eq '0.0.0.0/0'} | Remove-NetRoute -Confirm:$false\n"
                " Set-DnsClientServerAddress -InterfaceIndex $i -ResetServerAddresses\n"
                " $c++\n}\nWrite-Output $c", 60)
        try:
            return True if int((r.stdout or "0").strip().splitlines()[-1]) > 0 else None
        except (ValueError, IndexError):
            return None

    def renew():
        _hidden_run(["ipconfig", "/release"], 30)
        _hidden_run(["ipconfig", "/renew"], 60)
        return True

    def adapter():
        nic = _active_nic()
        if nic:
            _ps("Restart-NetAdapter -Name '" + nic.replace("'", "''") + "' -Confirm:$false", 60)
        else:            # tidak ada kartu aktif: nyalakan yang dimatikan, restart sisanya
            _ps(_NICS + " | ForEach-Object { if($_.Status -eq 'Disabled'){Enable-NetAdapter -Name $_.Name -Confirm:$false}"
                " else {Restart-NetAdapter -Name $_.Name -Confirm:$false} }", 90)
        time.sleep(8)
        return True

    def dnspub():        # hanya jika IP bisa dihubungi tetapi nama domain tidak
        if state != "dns":
            return None
        _ps("$ErrorActionPreference='SilentlyContinue'; foreach($x in @(" + _NICS + " | Where-Object {$_.Status -eq 'Up'})){"
            "Set-DnsClientServerAddress -InterfaceIndex $x.ifIndex -ServerAddresses ('1.1.1.1','8.8.8.8')}", 30)
        return True

    def winsock():       # langkah terakhir, baru berlaku setelah PC di-restart
        if _doc_flag["winsock"]:
            return None
        _hidden_run(["netsh", "winsock", "reset"], 30)
        _hidden_run(["netsh", "int", "ip", "reset"], 30)
        _doc_flag["winsock"] = True
        _doc["restart"] = True
        return True

    return [("Memeriksa kartu jaringan", cek), ("Mengaktifkan kartu jaringan", enable), ("Menghapus aturan blokir sisa", rule),
            ("Membersihkan cache DNS", dns), ("Mengatur IP & DNS ke otomatis (DHCP)", ipauto),
            ("Memperbarui alamat IP", renew), ("Me-restart kartu jaringan", adapter),
            ("Memakai DNS publik sementara", dnspub), ("Mereset Winsock & TCP/IP", winsock)]


def _wait_net(secs=12):
    end = time.time() + secs
    while True:
        if _net_state() == "ok":
            return True
        if time.time() >= end:
            return False
        time.sleep(2)


def _doc_fix(state):
    """Perbaiki bertahap sambil menampilkan progres di kanan bawah layar.
    Mengembalikan nama langkah yang berhasil, None jika gagal, False jika dibatalkan."""
    admin = _is_admin()
    steps = _fix_steps(state)
    total = len(steps)
    _doc.update(st="memperbaiki", msg="Internet putus, mencoba memperbaiki otomatis...", pr=0)
    log(f"Internet bermasalah ({state}). Perbaikan otomatis dimulai"
        + ("" if admin else " (tanpa hak Administrator: sebagian langkah bisa gagal)") + ".")
    _ov.show(_OV_JUDUL, "Internet terputus. Memulai perbaikan otomatis..."
             + ("" if admin else "\nAgent belum berjalan sebagai Administrator, sebagian langkah mungkin gagal."), 2)
    time.sleep(1.5)
    for i, (nama, fn) in enumerate(steps):
        if _sengaja_off():
            _ov.hide()
            return False
        pct = int(100 * i / total)
        _doc.update(msg=f"Mencoba: {nama}", pr=pct)
        _ov.show(_OV_JUDUL, f"Langkah {i + 1} dari {total}: {nama}...", pct)
        time.sleep(0.8)
        try:
            r = fn()
        except Exception as e:
            log(f"Langkah '{nama}' error: {e}")
            continue
        if r is None:
            continue
        log(f"Langkah perbaikan: {nama}")
        _ov.show(_OV_JUDUL, f"Langkah {i + 1} dari {total}: {nama} selesai. Memeriksa koneksi...",
                 int(100 * (i + 0.7) / total))
        if _wait_net(12):
            log(f"Internet pulih setelah langkah: {nama}")
            _ov.show(_OV_JUDUL, f"Internet sudah pulih setelah: {nama}.", 100, "ok")
            _ov.hide(8)
            return nama
    return None


def _doc_worker():
    if platform.system() != "Windows" or not AUTO_FIX_INTERNET:
        log("Perbaikan internet otomatis tidak aktif (bukan Windows atau AUTO_FIX_INTERNET=False).")
        return
    log("Pemantau internet aktif (cek tiap ~5 detik, perbaikan dimulai setelah 2 kali gagal berturut-turut).")
    bad, next_try, last_skip = 0, 0.0, ""
    while True:
        time.sleep(5)
        try:
            if time.time() - psutil.boot_time() < 90:
                continue                                  # PC baru menyala, jaringan belum siap
            if _sengaja_off():
                bad = 0
                _doc.update(st="diblokir", msg="Internet sengaja dibatasi guru.")
                if last_skip != "blok":
                    log("Internet dibatasi guru (blokir/kuota habis): perbaikan otomatis tidak dijalankan.")
                    last_skip = "blok"
                continue
            last_skip = ""
            s = _net_state()
            if s == "ok":
                if bad:
                    _ov.hide()                            # gangguan sesaat, sudah normal lagi
                if _doc["st"] in ("memperbaiki", "gagal"):
                    log("Internet pulih.")
                    _doc["msg"] = "Internet pulih kembali."
                elif _doc["st"] == "diblokir":
                    _doc["msg"] = ""
                _doc["st"] = "ok"
                bad = 0
                continue
            bad += 1
            log(f"Internet terdeteksi bermasalah ({s}), pemeriksaan ke-{bad}.")
            if bad == 1:
                _ov.show(_OV_JUDUL, "Internet terputus. Memastikan sebelum diperbaiki...", 1)
            if bad < 2:
                continue
            if time.time() < next_try:
                log(f"Menunggu jeda {int(next_try - time.time())} detik sebelum mencoba memperbaiki lagi.")
                continue
            fixed = _doc_fix(s)
            if fixed:
                _doc.update(st="ok", msg=f"Internet pulih setelah: {fixed}.", pr=100)
                bad = 0
            elif fixed is None:
                msg = ("Kabel LAN/Wi-Fi tidak tersambung (tidak ada alamat IP). Periksa kabel, switch, atau router."
                       if not _has_link() else
                       "Gagal diperbaiki otomatis. Kemungkinan masalah di router/ISP atau kabel.")
                if _doc["restart"]:
                    msg += " Winsock sudah direset: restart PC ini."
                if not _is_admin():
                    msg += " Agent belum berjalan sebagai Administrator."
                _doc.update(st="gagal", msg=msg, pr=100)
                log(msg)
                _ov.show("Internet belum pulih", msg, 100, "err")
                _ov.hide(20)
                next_try = time.time() + 120
        except Exception as e:
            log(f"Pemeriksaan internet error: {e}")


# ======================================================================
#  Blokir situs game: browser otomatis ditutup
# ======================================================================
BLOCK_SITES_ENABLED = True
BLOCKED_SITES = [
    # --- umum / bawaan ---
    "game.co.id", "bloxd.io", "pointblank.id", "zepetto.id",
    # --- portal game online ---
    "poki.com", "crazygames.com", "miniclip.com", "y8.com", "friv.com", "kizi.com", "kiz10.com",
    "gamesgames.com", "addictinggames.com", "armorgames.com", "kongregate.com", "newgrounds.com",
    "coolmathgames.com", "silvergames.com", "agame.com", "gamezop.com",
    "gamepix.com", "gamedistribution.com", "gameflare.com", "pogo.com", "bigfishgames.com",
    "itch.io", "gamejolt.com", "now.gg",
    # --- game .io / browser ---
    "krunker.io", "agar.io", "slither.io", "surviv.io", "shellshock.io", "diep.io", "zombs.io",
    "skribbl.io", "paper-io.com", "hole-io.com", "mope.io", "evoworld.io", "taming.io", "deeeep.io",
    "starve.io", "wormate.io", "venge.io", "smashkarts.io", "1v1.lol", "kour.io", "narrow.one",
    "powerline.io", "arras.io", "florr.io", "gartic.io", "cardgames.io", "bonk.io", "moomoo.io",
    "territorial.io", "brutal.io", "tankionline.com",
    # --- platform & game populer ---
    "roblox.com", "steampowered.com", "steamcommunity.com", "epicgames.com", "fortnite.com",
    "minecraft.net", "garena.com", "garena.co.id", "freefiremobile.com", "mobilelegends.com",
    "moonton.com", "hoyoverse.com", "genshin.hoyoverse.com", "leagueoflegends.com", "playvalorant.com",
    "pubg.com", "pubgmobile.com", "supercell.com", "clashofclans.com", "callofduty.com",
    "blizzard.com", "battle.net", "riotgames.com", "ubisoft.com",
]  # daftar bawaan. Ditambah dari server (situs_blokir.txt di PC guru)
   # dan dari situs_blokir.txt di folder agent ini (opsional). Hapus baris di atas jika situs tertentu boleh dibuka.
# --- Daftar dari Supabase (disimpan ke file cache, jadi tetap jalan saat offline) ---
SUPABASE_URL = "http://192.168.19.111:8000"   # Supabase lokal di PC guru: "http://IP_PC_GURU:PORT" (bukan localhost!), mis. "http://192.168.19.10:54321"
                                    # Supabase cloud: "https://abcdxyz.supabase.co". Bisa juga diisi lewat supabase.json / variabel SUPABASE_URL
SUPABASE_KEY = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyAgCiAgICAicm9sZSI6ICJhbm9uIiwKICAgICJpc3MiOiAic3VwYWJhc2UtZGVtbyIsCiAgICAiaWF0IjogMTY0MTc2OTIwMCwKICAgICJleHAiOiAxNzk5NTM1NjAwCn0.dc_X5iR_VP_qT0zsiyj_I_OZ2T9FtRU2BBNWN8Bu4GE"   # kunci anon (JANGAN pakai service_role)
SUPABASE_TABLE = "blocked_items"
CLOUD_REFRESH_EVERY = 300           # detik: cek pembaruan daftar tiap 5 menit
CLOUD_CACHE_FILE = "daftar_blokir_cache.json"
BLOCKED_KEYWORDS = ["point blank", "pointblank"]   # kata di JUDUL tab yang memicu penutupan (cadangan jika address bar tidak terbaca)
BLOCK_DEBUG = False                 # True = catat di log apa yang dibaca agent dari browser (untuk mencari tahu kenapa tidak terdeteksi)
BLOCK_CLOSE_MODE = "browser"        # "browser" = semua proses browser itu dimatikan
                                    # "window"  = hanya jendela yang membuka situs itu yang ditutup
BLOCK_CHECK_EVERY = 1.5             # detik
BLOCKED_APPS = ["pointblank", "pblauncher"]   # game/aplikasi PC: proses yang nama/lokasi file-nya memuat teks ini langsung dimatikan
                                    # (tidak peduli huruf besar/kecil). Di situs_blokir.txt tulis dengan awalan  app:  mis.  app:pointblank
_BROWSERS = {"chrome.exe", "msedge.exe", "firefox.exe", "brave.exe", "opera.exe", "vivaldi.exe",
             "iexplore.exe", "chromium.exe", "yandex.exe"}
_site = {"server": [], "auto": None, "last_log": 0.0, "dbg": {}, "cloud": None}


def _host_of(text):
    """Ambil nama host dari isi address bar / URL. '' jika bukan URL (mis. teks pencarian)."""
    t = (text or "").strip().lower()
    if not t or " " in t:
        return ""
    t = re.sub(r"^[a-z][a-z0-9+.-]*://", "", t)
    t = re.split(r"[/?#]", t, maxsplit=1)[0]
    t = t.rsplit("@", 1)[-1].split(":")[0]
    return t.strip(".")


def _cloud_cfg():
    """(url, key) Supabase. Prioritas: isi di kode > supabase.json > variabel lingkungan."""
    url, key = SUPABASE_URL.strip(), SUPABASE_KEY.strip()
    try:
        with open(os.path.join(base_dir(), "supabase.json"), encoding="utf-8") as f:
            j = json.load(f)
        url = url or str(j.get("url") or "").strip()
        key = key or str(j.get("key") or "").strip()
    except (OSError, ValueError):
        pass
    url = url or os.environ.get("SUPABASE_URL", "").strip()
    key = key or os.environ.get("SUPABASE_KEY", "").strip()
    if "GANTI" in url.upper():          # contoh/placeholder belum diisi
        url = ""
    return url.rstrip("/"), key


def _cloud_cache_path():
    return os.path.join(base_dir(), CLOUD_CACHE_FILE)


def _cloud_load_cache():
    """Muat daftar terakhir yang pernah diunduh (dipakai saat offline / baru menyala)."""
    try:
        with open(_cloud_cache_path(), encoding="utf-8") as f:
            items = json.load(f).get("items")
        if isinstance(items, list) and items:
            _site["cloud"] = [str(x)[:120].strip().lower() for x in items if str(x).strip()][:5000]
            log(f"Daftar blokir dari cache Supabase dimuat ({len(_site['cloud'])} entri).")
    except (OSError, ValueError):
        pass


def _cloud_fetch():
    """Unduh daftar aktif dari Supabase. True jika daftar berubah."""
    url, key = _cloud_cfg()
    if not url or not key:
        return False
    q = f"{url}/rest/v1/{urllib.parse.quote(SUPABASE_TABLE)}?select=type,value&active=eq.true&limit=5000"
    hdr = {"apikey": key, "Accept": "application/json"}
    if key.startswith("eyJ"):                       # kunci lama (JWT) juga dikirim sebagai Bearer
        hdr["Authorization"] = "Bearer " + key
    with urllib.request.urlopen(urllib.request.Request(q, headers=hdr), timeout=10) as r:
        rows = json.loads(r.read().decode("utf-8"))
    if not isinstance(rows, list):
        raise ValueError("respons Supabase tidak berupa daftar")
    pref = {"site": "", "app": "app:", "keyword": "kw:"}
    items = []
    for row in rows:
        if isinstance(row, dict) and row.get("type") in pref and str(row.get("value") or "").strip():
            items.append(pref[row["type"]] + str(row["value"]).strip().lower()[:120])
    items = sorted(set(items))
    if not items:
        log("Supabase mengirim daftar kosong: diabaikan (daftar lama dipertahankan).")
        return False
    changed = items != _site["cloud"]
    _site["cloud"] = items
    tmp = _cloud_cache_path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"updated": time.strftime("%Y-%m-%d %H:%M:%S"), "items": items}, f, ensure_ascii=False)
    os.replace(tmp, _cloud_cache_path())
    if changed:
        log(f"Daftar blokir diperbarui dari Supabase ({len(items)} entri).")
    return changed


def _cloud_worker():
    url, key = _cloud_cfg()
    if not url or not key:
        log("Supabase belum diatur (SUPABASE_URL / SUPABASE_KEY): memakai daftar bawaan + cache.")
        return
    wait, fails = 5, 0
    while True:
        time.sleep(wait)
        try:
            _cloud_fetch()
            fails, wait = 0, CLOUD_REFRESH_EVERY
        except Exception as e:
            fails += 1
            wait = min(60 * fails, CLOUD_REFRESH_EVERY)          # coba lagi lebih cepat saat gagal
            if fails == 1 or fails % 20 == 0:
                log(f"Gagal mengambil daftar dari Supabase ({e}); memakai daftar tersimpan.")


def _all_entries():
    if _site["cloud"] is not None:               # daftar dari Supabase (atau cache-nya) menggantikan daftar bawaan
        items = list(_site["cloud"])
    else:                                        # belum pernah terhubung: pakai daftar bawaan di kode
        items = list(BLOCKED_SITES) + ["app:" + x for x in BLOCKED_APPS] + ["kw:" + x for x in BLOCKED_KEYWORDS]
    items += list(_site["server"])
    try:
        with open(os.path.join(base_dir(), "situs_blokir.txt"), encoding="utf-8") as f:
            items += [l.split("#")[0].strip() for l in f]
    except OSError:
        pass
    return [x.strip().lower() for x in items if x and x.strip()]


def _blocked_list():
    s = {_host_of(x) for x in _all_entries() if not x.startswith(("app:", "kw:"))}
    s.discard("")
    return s


def _blocked_keywords():
    return {x[3:].strip() for x in _all_entries() if x.startswith("kw:") and len(x[3:].strip()) >= 4}


def _blocked_apps():
    return {x[4:].strip() for x in _all_entries() if x.startswith("app:") and len(x[4:].strip()) >= 4}


def _app_check():
    """Matikan game/aplikasi PC yang namanya ada di daftar (mis. Point Blank). True jika ada yang dimatikan."""
    pats = _blocked_apps()
    if not pats:
        return False
    me, hit, shown = os.getpid(), False, None
    for p in psutil.process_iter(["pid", "name", "exe"]):
        try:
            if p.info["pid"] == me:
                continue
            nm = (p.info["name"] or "").lower()
            ex = (p.info["exe"] or "").lower()
            pat = next((x for x in pats if x in nm or x in ex), None)
            if not pat:
                continue
            for c in p.children(recursive=True):
                try:
                    c.kill()
                except psutil.Error:
                    pass
            p.kill()
            hit, shown = True, pat
            log(f"Aplikasi terlarang dijalankan ({nm}, cocok '{pat}'): proses dimatikan otomatis")
        except psutil.Error:
            continue
    if hit:
        _ov.show("Protokol pemblokiran aplikasi aktif", f"Aplikasi game ({shown}) termasuk daftar yang diblokir dan sudah ditutup otomatis.", 100, "err")
        _ov.hide(6)
    return hit


def _match_site(host, lst=None):
    """Domain terlarang yang cocok dengan host (termasuk subdomain), atau None."""
    for d in (lst if lst is not None else _blocked_list()):
        if host == d or host.endswith("." + d):
            return d
    return None


def _browser_windows():
    """Jendela browser yang terlihat: [(hwnd, pid, nama_exe, judul, sedang_aktif)]."""
    import ctypes
    from ctypes import wintypes
    u32 = ctypes.windll.user32
    u32.IsWindowVisible.argtypes = [wintypes.HWND]
    u32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    u32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    u32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    u32.GetForegroundWindow.restype = wintypes.HWND
    fg = u32.GetForegroundWindow()
    out = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
    def cb(hwnd, _):
        try:
            if not u32.IsWindowVisible(hwnd):
                return True
            n = u32.GetWindowTextLengthW(hwnd)
            if n == 0:
                return True
            pid = wintypes.DWORD()
            u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            name = psutil.Process(pid.value).name().lower()
            if name not in _BROWSERS:
                return True
            buf = ctypes.create_unicode_buffer(n + 1)
            u32.GetWindowTextW(hwnd, buf, n + 1)
            out.append((hwnd, pid.value, name, buf.value, hwnd == fg))
        except Exception:
            pass
        return True

    u32.EnumWindows(cb, 0)
    return out


def _address_bar(hwnd):
    """Isi address bar browser (butuh paket 'uiautomation'). '' jika tidak terbaca."""
    auto = _site["auto"]
    if not auto:
        return ""
    try:
        edit = auto.ControlFromHandle(hwnd).EditControl(searchDepth=20)
        if edit.Exists(0, 0):
            return edit.GetValuePattern().Value or ""
    except Exception:
        pass
    return ""


def _site_block(hwnd, name, domain):
    log(f"Situs terlarang dibuka ({domain}) di {name}: browser ditutup otomatis")
    if BLOCK_CLOSE_MODE == "window":
        _post_close(hwnd)
    else:
        for p in psutil.process_iter(["name"]):
            try:
                if (p.info["name"] or "").lower() == name:
                    p.kill()
            except psutil.Error:
                pass
    _ov.show("Protokol pemblokiran situs aktif", f"Situs {domain} termasuk daftar yang diblokir. Browser ditutup otomatis.", 100, "err")
    _ov.hide(6)


def _site_check():
    lst = _blocked_list()
    kws = _blocked_keywords()
    if not lst and not kws:
        return False
    for hwnd, pid, name, title, fg in _browser_windows():
        url = _address_bar(hwnd) if fg else ""
        host = _host_of(url)
        hit = _match_site(host, lst) if host else None
        tl = title.lower()
        if not hit:                              # cadangan 1: nama domain muncul di judul tab
            hit = next((d for d in lst if re.search(r"(?<![a-z0-9-])" + re.escape(d) + r"(?![a-z0-9-])", tl)), None)
        if not hit:                              # cadangan 2: kata kunci di judul tab
            hit = next((k for k in kws if k in tl), None)
        if BLOCK_DEBUG and _site["dbg"].get(hwnd) != (url, title):
            _site["dbg"][hwnd] = (url, title)
            log(f"[debug] {name} aktif={fg} address_bar={url!r} judul={title!r} -> {'BLOKIR ' + hit if hit else 'aman'}")
        if hit:
            _site_block(hwnd, name, hit)
            return True
    return False


def _site_worker():
    if platform.system() != "Windows" or not BLOCK_SITES_ENABLED:
        return
    try:
        import uiautomation as auto
        _site["auto"] = auto
        ctx = auto.UIAutomationInitializerInThread()
        log("uiautomation terpasang: address bar browser akan dibaca.")
    except Exception:
        ctx = contextlib.nullcontext()
        log("Paket 'uiautomation' belum terpasang: situs hanya dideteksi dari judul tab "
            "(kurang akurat). Pasang dengan: pip install uiautomation")
    with ctx:
        log(f"Protokol pemblokiran situs aktif ({len(_blocked_list())} domain, {len(_blocked_apps())} aplikasi).")
        while True:
            time.sleep(BLOCK_CHECK_EVERY)
            try:
                if _app_check() or _site_check():
                    time.sleep(3)
            except Exception as e:
                if time.time() - _site["last_log"] > 60:
                    _site["last_log"] = time.time()
                    log(f"Protokol pemblokiran situs error: {e}")


def main():
    psutil.cpu_percent(interval=None)
    threading.Thread(target=_net_worker, daemon=True).start()
    threading.Thread(target=_temp_worker, daemon=True).start()
    threading.Thread(target=_peri_worker, daemon=True).start()
    threading.Thread(target=_appnet_worker, daemon=True).start()
    threading.Thread(target=_doc_worker, daemon=True).start()
    threading.Thread(target=_log_worker, daemon=True).start()
    _cloud_load_cache()
    threading.Thread(target=_site_worker, daemon=True).start()
    threading.Thread(target=_cloud_worker, daemon=True).start()
    usage_load()
    fixed = manual_server()
    if fixed and not is_private(fixed):
        print("Hanya IP jaringan lokal yang diizinkan."); return
    server, fails = fixed, 0
    log(f"Agent aktif (versi kontrol daya) di {socket.gethostname()} ({local_ip()}, MAC {get_mac()}).")
    while True:
        usage_tick()
        threading.Thread(target=apply_limit, daemon=True).start()
        threading.Thread(target=apply_speed, daemon=True).start()
        try:
            if not server:
                print("Mencari server guru...")
                server = discover()
                if not server:
                    time.sleep(3); continue
                log(f"Server ditemukan: {server}")
            _srv["ip"] = server
            j = send(server, collect())
            cmd, ps, lim, files, kbase, kbatch = (j.get(k) for k in ("cmd", "ps", "limit", "files", "base", "batch"))
            fails = 0
            if isinstance(j.get("situs"), list):      # daftar situs terlarang dari guru
                _site["server"] = [str(x)[:100] for x in j["situs"]][:500]
            if isinstance(lim, dict):
                _pol.update(lim)
                _pol["ok"] = True
            if cmd in ("shutdown", "restart"):
                power(cmd)
            elif cmd == "powershell" and ps:
                threading.Thread(target=run_ps, args=(ps,), daemon=True).start()
            elif cmd == "closeapps":   # di thread terpisah agar laporan ke server tidak terhenti
                threading.Thread(target=close_apps, daemon=True).start()
            elif cmd == "kirim" and files and kbase and kbatch:
                threading.Thread(target=kirim_download, args=(kbase, kbatch, files), daemon=True).start()
            elif cmd == "uninstall" and j.get("app"):
                threading.Thread(target=uninstall_app, args=(str(j["app"]),), daemon=True).start()
            if j.get("apps"):      # guru membuka daftar aplikasi
                threading.Thread(target=kirim_apps, daemon=True).start()
        except Exception:
            fails += 1
            if fails >= 5 and not fixed:
                server, fails = None, 0   # cari ulang
        time.sleep(INTERVAL)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass

#!/usr/bin/env python3
"""
Server Monitor (jalankan di PC guru)
------------------------------------
- Menerima data dari agent_siswa di PC siswa
- Membalas pencarian otomatis dari agent (UDP 8766)
- Menyajikan dashboard di http://localhost:8000 (atau buka dashboard_monitor.html langsung)
- Menyimpan pengelompokan PC di groups.json (tetap ada setelah server dimatikan)
- Hanya menerima koneksi dari jaringan lokal (IP privat)
- Tombol Tutup semua aplikasi / Matikan / Restart / Hidupkan (Wake-on-LAN) per PC, dilindungi PIN (lihat pin.txt)
- Menyimpan log semua agent di folder log_agent (satu file per PC); agent sendiri tidak menulis file log
- Kirim file dari dashboard ke folder Downloads PC siswa (PIN yang sama; file disimpan di folder kirim_file)

Letakkan file ini satu folder dengan dashboard_monitor.html.
Tidak butuh paket tambahan:  python server_guru.py
"""
import ipaddress, json, os, re, secrets, shutil, socket, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

HTTP_PORT = 8000
UDP_PORT = 8766
ONLINE_DETIK = 6          # tidak ada kiriman selama ini = offline
BASE = os.path.dirname(os.path.abspath(__file__))
GROUPS_FILE = os.path.join(BASE, "groups.json")
KNOWN_FILE = os.path.join(BASE, "pcs_known.json")   # MAC & info PC yang pernah terhubung
PIN_FILE = os.path.join(BASE, "pin.txt")
LOG_DIR = os.path.join(BASE, "log_agent")           # log tiap agent (satu file per PC), ditulis oleh server
LOG_MAX = 500_000         # ukuran maks satu file log (byte); lebih dari ini diputar jadi .old
STORE_DIR = os.path.join(BASE, "kirim_file")        # file yang akan dikirim ke PC siswa
MAX_FILE_MB = 2048        # batas ukuran satu file (MB)
SIMPAN_JAM = 24           # file kiriman dihapus otomatis setelah sekian jam
BATCH_RE = re.compile(r"^[A-Za-z0-9]{16,48}$")
CMD_BERLAKU = 20          # perintah matikan/restart hangus jika agent tidak mengambilnya dalam detik ini

reports = {}              # ip -> {"d": data, "t": waktu terima}
groups = {"names": [], "assign": {}}   # assign: nama komputer -> nama grup
known = {}                # nama komputer -> {"mac","user","ip","os"}
pending = {}              # nama komputer -> {"cmd","t"} (menunggu diambil agent)
fails = {}                # ip -> [jumlah PIN salah, waktu terakhir]
transfers = {}            # id kiriman -> {"t","files","total","pcs":{nama komputer: status}}
host_last = {}            # nama komputer -> id kiriman terakhir
srv_addr = {}             # nama komputer -> alamat IP server yang terlihat oleh PC itu
apps_cache = {}           # nama komputer -> {"t","list"} daftar program terpasang (dikirim agent atas permintaan)
app_want = {}             # nama komputer -> waktu guru meminta daftar program
app_result = {}           # nama komputer -> hasil uninstall terakhir
lock = threading.Lock()
log_lock = threading.Lock()

HISTORY_FILE = os.path.join(BASE, "riwayat.json")   # riwayat pemakaian internet per hari per PC
HISTORY_HARI = 90                                    # riwayat lebih lama dari ini dihapus otomatis
history = {}              # "YYYY-MM-DD" -> {nama komputer: {"user","dl","ul"}}
hist_dirty = [False]
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def load_history():
    try:
        with open(HISTORY_FILE, encoding="utf-8") as f:
            for tgl, pcs in json.load(f).items():
                if DATE_RE.match(tgl) and isinstance(pcs, dict):
                    history[tgl] = {str(h)[:100]: {"user": str(v.get("user", ""))[:80], "dl": int(v.get("dl", 0)),
                                                   "ul": int(v.get("ul", 0))}
                                    for h, v in pcs.items() if isinstance(v, dict)}
    except (OSError, ValueError, AttributeError):
        pass


def record_usage(d):
    """Catat pemakaian harian dari laporan agent (panggil dengan lock). Tanggal memakai tanggal milik agent."""
    it = d.get("internet")
    if not isinstance(it, dict) or not DATE_RE.match(str(it.get("tgl", ""))):
        return
    try:
        dl, ul = int(it.get("dl", 0)), int(it.get("ul", 0))
    except (TypeError, ValueError):
        return
    host = str(d.get("host", ""))[:100]
    if not host or not (0 <= dl < 10**15) or not (0 <= ul < 10**15):
        return
    day = history.setdefault(str(it["tgl"]), {})
    cur = day.get(host)
    if not cur or dl + ul >= cur["dl"] + cur["ul"]:          # angka harian hanya naik
        day[host] = {"user": str(d.get("user", ""))[:80], "dl": dl, "ul": ul}
        hist_dirty[0] = True


def history_saver():
    while True:
        time.sleep(30)
        try:
            with lock:
                if not hist_dirty[0]:
                    continue
                for t in sorted(history)[:-HISTORY_HARI]:
                    history.pop(t, None)
                data = json.dumps(history, ensure_ascii=False)
                hist_dirty[0] = False
            tmp = HISTORY_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(data)
            os.replace(tmp, HISTORY_FILE)
        except OSError:
            hist_dirty[0] = True


def load_groups():
    try:
        with open(GROUPS_FILE, encoding="utf-8") as f:
            g = json.load(f)
        groups["names"] = [str(n) for n in g.get("names", [])]
        groups["assign"] = {str(k): str(v) for k, v in g.get("assign", {}).items()}
    except (OSError, ValueError):
        pass


def save_groups():
    tmp = GROUPS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(groups, f, ensure_ascii=False, indent=1)
    os.replace(tmp, GROUPS_FILE)


def group_op(b):
    """Ubah grup. Mengembalikan (berhasil, pesan_error)."""
    op = b.get("op")
    name = str(b.get("name", "")).strip()[:40]
    with lock:
        names, assign = groups["names"], groups["assign"]
        if op == "add":
            if not name:
                return False, "Nama grup tidak boleh kosong."
            if name in names:
                return False, "Grup itu sudah ada."
            names.append(name)
        elif op == "delete":
            if name not in names:
                return False, "Grup tidak ditemukan."
            names.remove(name)
            groups["assign"] = {h: g for h, g in assign.items() if g != name}
        elif op == "rename":
            new = str(b.get("new", "")).strip()[:40]
            if name not in names or not new:
                return False, "Nama grup tidak valid."
            if new != name and new in names:
                return False, "Nama itu sudah dipakai grup lain."
            names[names.index(name)] = new
            groups["assign"] = {h: (new if g == name else g) for h, g in assign.items()}
        elif op == "assign":
            host = str(b.get("host", "")).strip()[:100]
            grp = str(b.get("group", "")).strip()
            if not host or (grp and grp not in names):
                return False, "Data tidak valid."
            if grp:
                assign[host] = grp
            else:
                assign.pop(host, None)
        else:
            return False, "Perintah tidak dikenal."
        try:
            save_groups()
        except OSError:
            return False, "Gagal menyimpan groups.json."
    return True, ""


def load_pin():
    """PIN dari env MONITOR_PIN, atau pin.txt. Jika belum ada, dibuat acak 6 digit."""
    p = os.environ.get("MONITOR_PIN", "").strip()
    if p:
        return p
    try:
        with open(PIN_FILE, encoding="utf-8") as f:
            p = f.read().strip()
    except OSError:
        p = ""
    if not p:
        p = "".join(secrets.choice("0123456789") for _ in range(6))
        try:
            with open(PIN_FILE, "w", encoding="utf-8") as f:
                f.write(p)
        except OSError:
            pass
    return p


PIN = load_pin()


SITES_FILE = os.path.join(BASE, "situs_blokir.txt")   # daftar situs yang otomatis menutup browser siswa
_sites = {"m": -1.0, "list": []}


def get_sites():
    """Daftar domain terlarang (satu per baris di situs_blokir.txt). File dibaca ulang otomatis jika diubah."""
    try:
        if not os.path.exists(SITES_FILE):
            with open(SITES_FILE, "w", encoding="utf-8") as f:
                f.write("# Satu domain per baris. Baris diawali # = komentar.\n"
                        "# Browser siswa otomatis ditutup jika membuka domain/subdomain di bawah ini.\n"
                        "# Awalan app: = game/aplikasi PC (proses langsung dimatikan), tanpa awalan = situs web.\n"
                        "game.co.id\n"
                        "bloxd.io\n"
                        "app:pointblank\n")
        m = os.path.getmtime(SITES_FILE)
        if m != _sites["m"]:
            with open(SITES_FILE, encoding="utf-8") as f:
                _sites["list"] = [x for x in (l.split("#")[0].strip().lower() for l in f) if x][:500]
            _sites["m"] = m
    except OSError:
        pass
    return _sites["list"]


LIMITS_FILE = os.path.join(BASE, "limits.json")
limits = {}


def load_limits():
    try:
        with open(LIMITS_FILE, encoding="utf-8") as f:
            for h, v in json.load(f).items():
                if isinstance(v, dict):
                    limits[str(h)] = {"kuota": max(0, int(v.get("kuota", 0))),
                                      "blokir": bool(v.get("blokir")), "reset": int(v.get("reset", 0)),
                                      "kecepatan": max(0.0, float(v.get("kecepatan", 0)))}
    except (OSError, ValueError, AttributeError, TypeError):
        pass


def save_limits():
    tmp = LIMITS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(limits, f, ensure_ascii=False, indent=1)
    os.replace(tmp, LIMITS_FILE)


def pin_error(b, client_ip, now):
    f = fails.get(client_ip)
    if f and now - f[1] >= 60:
        fails.pop(client_ip, None)
        f = None
    if f and f[0] >= 5:
        return 429, "Terlalu banyak PIN salah. Coba lagi 1 menit lagi."
    if not secrets.compare_digest(str(b.get("pin", "")).encode(), PIN.encode()):
        f = fails.setdefault(client_ip, [0, now])
        f[0] += 1
        f[1] = now
        return 403, "PIN salah."
    fails.pop(client_ip, None)
    return None


def limit_op(b, client_ip):
    hosts = b.get("hosts")
    if not isinstance(hosts, list) or not hosts or len(hosts) > 500 or not all(isinstance(h, str) and h for h in hosts):
        return 400, "Daftar PC tidak valid."
    mb = b.get("kuota_mb")
    if mb is not None and (isinstance(mb, bool) or not isinstance(mb, (int, float)) or not 0 <= mb <= 10_000_000):
        return 400, "Kuota tidak valid."
    blokir = b.get("blokir")
    if blokir is not None and not isinstance(blokir, bool):
        return 400, "Data tidak valid."
    mbps = b.get("mbps")
    if mbps is not None and (isinstance(mbps, bool) or not isinstance(mbps, (int, float)) or not 0 <= mbps <= 10000):
        return 400, "Kecepatan tidak valid."
    reset = b.get("reset") is True
    with lock:
        e = pin_error(b, client_ip, time.time())
        if e:
            return e
        for h in hosts:
            l = limits.setdefault(h[:100], {"kuota": 0, "blokir": False, "reset": 0, "kecepatan": 0})
            if mb is not None:
                l["kuota"] = int(mb * 1048576)
            if blokir is not None:
                l["blokir"] = blokir
            if mbps is not None:
                l["kecepatan"] = float(mbps)
            if reset:
                l["reset"] += 1
        try:
            save_limits()
        except OSError:
            return 500, "Gagal menyimpan limits.json."
    return 200, ""


def norm_mac(m):
    h = str(m or "").replace(":", "").replace("-", "").lower()
    if len(h) != 12 or any(c not in "0123456789abcdef" for c in h) or h == "0" * 12:
        return ""
    return ":".join(h[i:i + 2] for i in range(0, 12, 2))


def load_known():
    try:
        with open(KNOWN_FILE, encoding="utf-8") as f:
            k = json.load(f)
        for h, v in k.items():
            if isinstance(v, dict):
                known[str(h)] = {x: str(v.get(x, "")) for x in ("mac", "user", "ip", "os")}
    except (OSError, ValueError, AttributeError):
        pass


def save_known():
    tmp = KNOWN_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(known, f, ensure_ascii=False, indent=1)
    os.replace(tmp, KNOWN_FILE)


def remember(d):
    """Catat MAC & info PC agar tombol Hidupkan tetap bisa dipakai saat PC offline. (panggil dengan lock)"""
    host = str(d.get("host", ""))[:100]
    if not host:
        return
    info = {"mac": norm_mac(d.get("mac")) or known.get(host, {}).get("mac", ""),
            "user": str(d.get("user", ""))[:100], "ip": str(d.get("ip", ""))[:45],
            "os": str(d.get("os", ""))[:60]}
    if known.get(host) != info:
        known[host] = info
        try:
            save_known()
        except OSError:
            pass


def send_magic(mac, host_ip=""):
    """Kirim paket Wake-on-LAN (magic packet). True jika minimal satu paket terkirim."""
    pkt = b"\xff" * 6 + bytes.fromhex(mac.replace(":", "")) * 16
    targets = {"255.255.255.255"}
    for ip in (local_ip(), host_ip):
        parts = str(ip).split(".")
        if len(parts) == 4 and all(p.isdigit() for p in parts):
            targets.add(".".join(parts[:3]) + ".255")
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    sent = False
    try:
        for t in targets:
            for port in (9, 7):
                try:
                    s.sendto(pkt, (t, port))
                    sent = True
                except OSError:
                    pass
    finally:
        s.close()
    return sent


def power_op(b, client_ip):
    """Proses tombol daya. Mengembalikan (kode_http, pesan_error)."""
    now = time.time()
    with lock:
        e = pin_error(b, client_ip, now)
        if e:
            return e

        action = b.get("action")
        host = str(b.get("host", "")).strip()[:100]
        script = str(b.get("script", "")).strip()[:4000]
        app = str(b.get("app", "")).strip()[:200]
        appname = str(b.get("appname", "")).strip()[:80]
        if action not in ("shutdown", "restart", "closeapps", "wake", "powershell", "uninstall") or not host \
                or (action == "powershell" and not script) \
                or (action == "uninstall" and not re.match(r"^[0-9S]\|.+$", app)):
            return 400, "Perintah tidak valid."
        r = next((x for x in reports.values() if x["d"].get("host") == host), None)
        online = bool(r and now - r["t"] < ONLINE_DETIK)
        info = known.get(host, {})
        if action == "wake":
            if online:
                return 400, "PC ini sudah menyala."
            mac, ip = info.get("mac", ""), info.get("ip", "")
            if not mac:
                return 400, "Alamat MAC PC ini belum diketahui. Nyalakan sekali dengan agent aktif."
        else:
            if not online:
                return 400, "PC sedang offline, perintah tidak bisa dikirim."
            pending[host] = {"cmd": action, "t": now, "ps": script, "app": app}
            if action == "uninstall":
                app_result[host] = {"op": "uninstall", "st": "antri", "msg": "Menunggu agent mengambil perintah...",
                                    "name": appname, "t": now, "pr": 0}
            return 200, ""
    if not send_magic(mac, ip):
        return 500, "Gagal mengirim paket Wake-on-LAN dari komputer guru."
    return 200, ""


def is_local(addr):
    try:
        ip = ipaddress.ip_address(addr)
        return ip.is_private or ip.is_loopback
    except ValueError:
        return False


def local_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def udp_listener():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("", UDP_PORT))
    while True:
        data, addr = s.recvfrom(256)
        if data == b"MONITOR_DISCOVER" and is_local(addr[0]):
            s.sendto(f"MONITOR_SERVER:{HTTP_PORT}".encode(), addr)


def pcs_snapshot():
    now = time.time()
    with lock:
        today = time.strftime("%Y-%m-%d")

        def fresh(d):      # angka internet dari hari sebelumnya dianggap 0 (PC yang offline sejak kemarin)
            it = d.get("internet")
            if isinstance(it, dict) and it.get("tgl") and it["tgl"] != today:
                d = dict(d)
                d["internet"] = {**it, "dipakai": 0, "dl": 0, "ul": 0}
            return d

        out = {ip: {"online": now - r["t"] < ONLINE_DETIK, "d": fresh(r["d"])}
               for ip, r in reports.items()}
        # PC yang pernah terhubung tapi belum lapor sejak server dinyalakan: tampil sebagai offline
        seen = {r["d"].get("host") for r in reports.values()}
        for host, k in known.items():
            if host not in seen:
                out["known:" + host] = {"online": False, "d": {
                    "host": host, "user": k["user"], "ip": k["ip"], "os": k["os"]}}
        return out


def safe_name(name):
    name = os.path.basename(str(name).replace("\\", "/")).strip().strip(".")
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name) or "file"
    stem, ext = os.path.splitext(name)
    return stem[:120] + ext[:20]


def tulis_log(host, lines):
    """Tambahkan baris log dari agent ke log_agent/<nama komputer>.txt (dibuat oleh server)."""
    name = safe_name(host) or "tanpa-nama"
    text = "".join(str(l).replace("\r", " ").replace("\n", " ")[:500] + "\n" for l in lines[:200])
    with log_lock:
        os.makedirs(LOG_DIR, exist_ok=True)
        path = os.path.join(LOG_DIR, name + ".txt")
        try:
            if os.path.exists(path) and os.path.getsize(path) > LOG_MAX:
                os.replace(path, path + ".old")
            with open(path, "a", encoding="utf-8") as f:
                f.write(text)
        except OSError:
            return False
    return True


def cleanup_store():
    """Hapus kiriman yang sudah lebih dari SIMPAN_JAM jam."""
    if not os.path.isdir(STORE_DIR):
        return
    batas = time.time() - SIMPAN_JAM * 3600
    for d in os.listdir(STORE_DIR):
        p = os.path.join(STORE_DIR, d)
        try:
            if os.path.isdir(p) and os.path.getmtime(p) < batas:
                shutil.rmtree(p, ignore_errors=True)
        except OSError:
            pass


RANK = {"antri": 0, "perintah": 1, "unduh": 3, "selesai": 4, "gagal": 4}


def kirim_event(batch, ip=None, host=None, st=None, add=0, msg=None):
    """Catat kemajuan kiriman dari satu PC. Aman dipanggil tanpa memegang lock."""
    with lock:
        if host is None:
            r = reports.get(ip)
            host = str(r["d"].get("host", "")) if r else ""
        tr = transfers.get(batch)
        e = tr["pcs"].get(host) if tr else None
        if not e:
            return
        if st and RANK[st] >= RANK[e["st"]] and e["st"] not in ("selesai", "gagal"):
            e["st"] = st
        if st in ("selesai", "gagal"):
            e["st"] = st
        if add:
            e["sent"] = min(tr["total"], e["sent"] + add)
        if msg is not None:
            e["msg"] = msg
        e["t"] = time.time()
        if st in ("selesai", "gagal"):
            print(f" Kirim file: {host} -> {st}" + (f" ({msg})" if msg else ""))


def kirim_snapshot(now):
    """Status kiriman terakhir tiap PC (dipanggil sambil memegang lock)."""
    out = {}
    for h, b in list(host_last.items()):
        tr = transfers.get(b)
        e = tr["pcs"].get(h) if tr else None
        if not e or now - tr["t"] > 900:
            continue
        st, msg, idle = e["st"], e["msg"], now - e["t"]
        if st == "antri" and idle > CMD_BERLAKU:
            st, msg = "gagal", f"Agent tidak mengambil perintah dalam {CMD_BERLAKU} detik. Pastikan PC online dan agent berjalan."
        elif st == "perintah" and idle > 30:
            st, msg = "macet", ("Perintah sudah sampai di agent, tetapi unduhan tidak dimulai. Kemungkinan: agent di PC itu "
                                f"versi lama (belum ada fitur kirim file) atau PC tidak bisa membuka http://{srv_addr.get(h, 'IP-guru')}:{HTTP_PORT}.")
        elif st == "unduh" and idle > 60:
            st, msg = "macet", "Unduhan berhenti di tengah jalan."
        tot = tr["total"] or 1
        out[h] = {"batch": b, "st": st, "pct": round(e["sent"] / tot * 100, 1), "sent": e["sent"], "total": tr["total"],
                  "files": [n for n, _ in tr["files"]], "msg": msg}
    return out


def kirim_op(b, client_ip):
    """Daftarkan kiriman file lalu suruh tiap PC online mengunduhnya. Mengembalikan (kode, error, data)."""
    now = time.time()
    batch, hosts = str(b.get("batch", "")), b.get("hosts")
    if not BATCH_RE.match(batch) or not isinstance(hosts, list) or not hosts or len(hosts) > 500:
        return 400, "Perintah tidak valid.", {}
    with lock:
        e = pin_error(b, client_ip, now)
        if e:
            return e[0], e[1], {}
        d = os.path.join(STORE_DIR, batch)
        try:
            names = sorted(n for n in os.listdir(d) if not n.endswith(".upload"))
        except OSError:
            names = []
        if not names:
            return 400, "File kiriman tidak ditemukan di server. Unggah ulang.", {}
        files = [(n, os.path.getsize(os.path.join(d, n))) for n in names]
        tr = {"t": now, "files": files, "total": sum(x for _, x in files), "pcs": {}}
        sent, skipped = 0, []
        for host in hosts:
            host = str(host).strip()[:100]
            r = next((x for x in reports.values() if x["d"].get("host") == host), None)
            if not (r and now - r["t"] < ONLINE_DETIK):
                skipped.append(host)
                continue
            addr = srv_addr.get(host) or local_ip()
            pending[host] = {"cmd": "kirim", "t": now, "batch": batch, "files": names,
                             "base": f"http://{addr}:{HTTP_PORT}"}
            tr["pcs"][host] = {"st": "antri", "t": now, "sent": 0, "msg": ""}
            host_last[host] = batch
            sent += 1
        if not sent:
            return 400, "Tidak ada PC online yang bisa menerima file.", {}
        transfers[batch] = tr
        for k in [k for k, v in transfers.items() if now - v["t"] > 3600]:
            transfers.pop(k, None)
    return 200, "", {"sent": sent, "skipped": skipped}


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="application/json"):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        # Izinkan dashboard dibuka dari file HTML (hanya IP lokal yang bisa sampai sini)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Pin")
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.end_headers()
        self.wfile.write(data)

    def do_OPTIONS(self):
        if not is_local(self.client_address[0]):
            return self._send(403, "{}")
        self._send(204, "")

    def do_GET(self):
        if not is_local(self.client_address[0]):
            return self._send(403, '{"error":"Hanya jaringan lokal"}')
        if self.path in ("/", "/index.html"):
            try:
                with open(os.path.join(BASE, "dashboard_monitor.html"), "rb") as f:
                    return self._send(200, f.read(), "text/html")
            except OSError:
                return self._send(404, "dashboard_monitor.html tidak ditemukan di folder server.", "text/plain")
        parts = [unquote(x) for x in urlparse(self.path).path.split("/") if x]
        ip = self.client_address[0]
        if len(parts) == 3 and parts[0] == "files" and BATCH_RE.match(parts[1]):  # unduh file
            fp = os.path.join(STORE_DIR, parts[1], safe_name(parts[2]))
            if not os.path.isfile(fp) or fp.endswith(".upload"):
                return self._send(404, '{"error":"File tidak ditemukan"}')
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(os.path.getsize(fp)))
            self.end_headers()
            kirim_event(parts[1], ip=ip, st="unduh")
            try:
                with open(fp, "rb") as f:
                    while True:
                        chunk = f.read(256 * 1024)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        kirim_event(parts[1], ip=ip, st="unduh", add=len(chunk))
            except OSError:
                pass
            return
        if len(parts) == 1 and parts[0] == "lapor":                                # laporan dari skrip di PC siswa
            q = parse_qs(urlparse(self.path).query)
            b, st, m = (q.get("b") or [""])[0], (q.get("s") or [""])[0], (q.get("m") or [""])[0][:300]
            if BATCH_RE.match(b):
                if st == "mulai":
                    kirim_event(b, ip=ip, msg="Folder tujuan: " + m)
                elif st == "ok":
                    kirim_event(b, ip=ip, st="selesai", msg="Tersimpan di: " + m)
                elif st == "err":
                    kirim_event(b, ip=ip, st="gagal", msg=m or "Gagal tanpa pesan.")
            return self._send(200, '{"ok":true}')
        if len(parts) == 1 and parts[0] == "hasil":                                # hasil uninstall dari agent
            q = parse_qs(urlparse(self.path).query)
            g = lambda k, n: (q.get(k) or [""])[0][:n]
            h, st = g("h", 100), g("s", 10)
            if h and g("o", 20) == "uninstall" and st in ("proses", "ok", "err"):
                p = g("p", 4)
                with lock:
                    app_result[h] = {"op": "uninstall", "st": st, "msg": g("m", 300), "name": g("n", 80), "t": time.time(),
                                     "pr": int(p) if p.isdigit() and int(p) <= 100 else None}
            return self._send(200, '{"ok":true}')
        if urlparse(self.path).path == "/api/riwayat":                             # riwayat pemakaian internet harian
            with lock:
                days = [{"tgl": t, "pcs": [{"host": h, "user": v["user"], "grup": groups["assign"].get(h, ""),
                                            "dl": v["dl"], "ul": v["ul"]} for h, v in history[t].items()]}
                        for t in sorted(history, reverse=True)[:60]]
            return self._send(200, json.dumps({"ok": True, "today": time.strftime("%Y-%m-%d"), "days": days}))
        if urlparse(self.path).path == "/api/apps":                                # daftar program terpasang
            h = (parse_qs(urlparse(self.path).query).get("host") or [""])[0]
            with lock:
                c = apps_cache.get(h)
            return self._send(200, json.dumps({"ok": bool(c), "t": c["t"] if c else 0, "err": c["err"] if c else "", "list": c["list"] if c else []}))
        if self.path.startswith("/api/state"):
            now = time.time()
            with lock:
                hasil = {}
                for h, v in app_result.items():
                    if now - v["t"] > 900:
                        continue
                    v = dict(v)
                    if v["st"] == "antri" and now - v["t"] > CMD_BERLAKU:
                        v["st"], v["msg"] = "err", "Agent tidak mengambil perintah. Pastikan PC online dan agent versi terbaru berjalan."
                    hasil[h] = v
                g = {"groups": list(groups["names"]), "assign": dict(groups["assign"]),
                     "wol": [h for h, k in known.items() if k["mac"]],
                     "limits": {h: dict(v) for h, v in limits.items()},
                     "kirim": kirim_snapshot(time.time()), "hasil": hasil}
            return self._send(200, json.dumps({"pcs": pcs_snapshot(), **g}))
        if self.path.startswith("/api/all"):
            return self._send(200, json.dumps(pcs_snapshot()))
        self._send(404, '{"error":"Tidak ditemukan"}')

    def do_POST(self):
        if not is_local(self.client_address[0]):
            return self._send(403, '{"error":"Hanya jaringan lokal"}')
        if urlparse(self.path).path == "/upload":
            return self.upload()
        try:
            n = int(self.headers.get("Content-Length", 0))
            if n <= 0 or n > 400_000:
                raise ValueError
            body = json.loads(self.rfile.read(n))
            if not isinstance(body, dict):
                raise ValueError
        except (ValueError, json.JSONDecodeError):
            return self._send(400, '{"ok":false,"error":"Data tidak valid"}')

        if self.path == "/report":
            if "host" not in body or "cpu" not in body:
                return self._send(400, '{"error":"Data tidak valid"}')
            with lock:
                reports[self.client_address[0]] = {"d": body, "t": time.time()}
                remember(body)
                record_usage(body)
                srv_addr[str(body.get("host", ""))] = self.connection.getsockname()[0]
                p = pending.pop(str(body.get("host", "")), None)
                aw = app_want.pop(str(body.get("host", "")), 0)
                lim = dict(limits.get(str(body.get("host", "")), {"kuota": 0, "blokir": False, "reset": 0, "kecepatan": 0}))
            cmd = p["cmd"] if p and time.time() - p["t"] <= CMD_BERLAKU else None
            out = {"ok": True, "cmd": cmd, "limit": lim, "situs": get_sites()}
            if aw and time.time() - aw < 60:
                out["apps"] = True
            if cmd == "powershell":
                out["ps"] = p["ps"]
            elif cmd == "uninstall":
                out["app"] = p["app"]
            elif cmd == "kirim":
                out["files"], out["base"], out["batch"] = p["files"], p["base"], p["batch"]
                kirim_event(p["batch"], host=str(body.get("host", "")), st="perintah")
            return self._send(200, json.dumps(out))
        if self.path == "/log":           # agent mengirim log, server yang menulis file
            lines = body.get("lines")
            host = str(body.get("h", "")).strip()[:100]
            ok = bool(host) and isinstance(lines, list) and tulis_log(host, lines)
            return self._send(200 if ok else 400, json.dumps({"ok": ok}))
        if self.path == "/apps":          # agent mengirim daftar program terpasang
            with lock:
                r = reports.get(self.client_address[0])
                host = str(r["d"].get("host", "")) if r else ""
                lst = body.get("apps")
                if not host or not isinstance(lst, list):
                    ok = False
                else:
                    apps_cache[host] = {"t": time.time(), "err": str(body.get("err", ""))[:200], "list": [
                        {"id": str(x.get("id", ""))[:200], "nama": str(x.get("nama", ""))[:80],
                         "ver": str(x.get("ver", ""))[:24], "pub": str(x.get("pub", ""))[:40],
                         "nu": 1 if x.get("nu") else 0, "s": 1 if x.get("s") else 0}
                        for x in lst[:800] if isinstance(x, dict) and x.get("id")]}
                    ok = True
            return self._send(200 if ok else 400, json.dumps({"ok": ok}))
        if self.path == "/api/apps":      # guru membuka daftar aplikasi sebuah PC
            host = str(body.get("host", "")).strip()[:100]
            now = time.time()
            with lock:
                r = next((x for x in reports.values() if x["d"].get("host") == host), None)
                online = bool(r and now - r["t"] < ONLINE_DETIK)
                if online:
                    app_want[host] = now
                    apps_cache.pop(host, None)
            return self._send(200 if online else 400, json.dumps(
                {"ok": online, "error": "" if online else "PC sedang offline."}))
        if self.path == "/api/power":
            code, err = power_op(body, self.client_address[0])
            return self._send(code, json.dumps({"ok": code == 200, "error": err}))
        if self.path == "/api/kirim":
            code, err, data = kirim_op(body, self.client_address[0])
            return self._send(code, json.dumps({"ok": code == 200, "error": err, **data}))
        if self.path == "/api/pin":       # cek PIN sebelum mengunggah file besar
            with lock:
                e = pin_error(body, self.client_address[0], time.time())
            return self._send(e[0] if e else 200, json.dumps({"ok": not e, "error": e[1] if e else ""}))
        if self.path == "/api/limit":
            code, err = limit_op(body, self.client_address[0])
            return self._send(code, json.dumps({"ok": code == 200, "error": err}))
        if self.path == "/api/group":
            ok, err = group_op(body)
            return self._send(200 if ok else 400, json.dumps({"ok": ok, "error": err}))
        self._send(404, '{"error":"Tidak ditemukan"}')

    def upload(self):
        """POST /upload?batch=<id>&name=<nama>  (isi file mentah, header X-Pin)."""
        q = parse_qs(urlparse(self.path).query)
        batch = (q.get("batch") or [""])[0]
        name = safe_name((q.get("name") or [""])[0])

        def tolak(code, msg):
            self.close_connection = True
            self._send(code, json.dumps({"ok": False, "error": msg}))

        with lock:
            e = pin_error({"pin": (self.headers.get("X-Pin") or "").strip()}, self.client_address[0], time.time())
        if e:
            return tolak(*e)
        if not BATCH_RE.match(batch):
            return tolak(400, "ID kiriman tidak valid.")
        try:
            size = int(self.headers.get("Content-Length", ""))
        except ValueError:
            return tolak(411, "Ukuran file tidak diketahui.")
        if size <= 0:
            return tolak(400, "File kosong.")
        if size > MAX_FILE_MB * 1048576:
            return tolak(413, f"File terlalu besar (maks {MAX_FILE_MB} MB).")

        cleanup_store()
        d = os.path.join(STORE_DIR, batch)
        os.makedirs(d, exist_ok=True)
        stem, ext = os.path.splitext(name)
        final, i = name, 1
        while os.path.exists(os.path.join(d, final)):     # nama kembar dalam satu kiriman: beri nomor
            final = f"{stem} ({i}){ext}"
            i += 1
        tmp = os.path.join(d, final + ".upload")
        try:
            sisa = size
            with open(tmp, "wb") as f:
                while sisa > 0:
                    chunk = self.rfile.read(min(256 * 1024, sisa))
                    if not chunk:
                        raise ConnectionError("koneksi terputus")
                    f.write(chunk)
                    sisa -= len(chunk)
            os.replace(tmp, os.path.join(d, final))
        except (ConnectionError, OSError) as ex:
            try:
                os.remove(tmp)
            except OSError:
                pass
            return tolak(500, f"Gagal menyimpan file: {ex}")
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
        if not host or host == "localhost" or host.startswith("127."):
            host = local_ip()
        self._send(200, json.dumps({"ok": True, "name": final, "host": host, "port": HTTP_PORT}))

    def log_message(self, *a):
        pass


def main():
    os.makedirs(STORE_DIR, exist_ok=True)
    cleanup_store()
    load_groups()
    load_known()
    load_limits()
    load_history()
    threading.Thread(target=history_saver, daemon=True).start()
    threading.Thread(target=udp_listener, daemon=True).start()
    srv = ThreadingHTTPServer(("0.0.0.0", HTTP_PORT), Handler)
    print("=" * 52)
    print(" Server Monitor PC - AKTIF")
    print(f" Dashboard : http://localhost:{HTTP_PORT}")
    print(f" Alamat LAN: http://{local_ip()}:{HTTP_PORT}")
    print(" Akses     : hanya jaringan lokal (IP privat)")
    print(f" PIN daya  : {PIN}   (tombol Matikan/Restart/Hidupkan; ubah di pin.txt)")
    print(" Ctrl+C untuk berhenti")
    print("=" * 52)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nServer dihentikan.")


if __name__ == "__main__":
    main()
